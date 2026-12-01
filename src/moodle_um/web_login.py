"""Web pages for signing in to ENT from Claude's "Connect" button.

Flow: Claude → /authorize (SDK) → provider.authorize() → GET /login?req=…
→ POST /login (username + password, server drives a headless browser)
→ optional MFA steps (/login/mfa, /login/status for push) → redirect back
to Claude with an authorization code.

The ENT password is only held in a local variable for the duration of
``attempt.start``; it is never stored, logged or echoed back.
"""

from __future__ import annotations

import asyncio
import html
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from .config import load_allowlist
from .ent_login import LoginBusy, PageInfo
from .oauth_store import Store

logger = logging.getLogger("moodle_um.web_login")

LOGIN_TTL = 300
RATE_LIMIT = 5
RATE_WINDOW = 15 * 60
COOKIE = "mu_login"

MSG_NOT_ALLOWED = "This account isn't enabled on this server. Ask the server owner to add you."
MSG_BAD_PASSWORD = "ENT rejected that username or password."
MSG_WEBAUTHN = "Security keys and passkeys can't be used here. Pick another method."
MSG_EXPIRED = (
    "This sign-in expired. Start again from Claude (Settings → Connectors → Connect)."
)
MSG_UNKNOWN = "Something unexpected happened on the ENT page. Try again in a minute."
MSG_PUSH = "Approve the sign-in on your phone. This page continues by itself."
MSG_RATE = "Too many attempts. Wait a few minutes and try again."
OTP_MANAGER_URL = "https://app.umontpellier.fr/otpum/protected/verifyView"
MSG_PASSKEY_ONLY = (
    "Your ENT account only has a passkey / security key for the second step, "
    "and passkeys only work in your own browser, not through this server. "
    "Enable mobile app notifications (Esup Auth) or an authenticator-app code "
    "in your university MFA settings, then click Connect in Claude again. "
    "Your passkey keeps working everywhere else."
)
MSG_BUSY = "The server is busy with other sign-ins. Wait a few seconds and try again."
SWEEP_INTERVAL = 30.0


@dataclass
class Entry:
    attempt: object
    expires_at: float
    req_id: str
    username: str
    last: PageInfo = field(default_factory=lambda: PageInfo("unknown"))
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


ATTEMPTS: dict[str, Entry] = {}
RATE: dict[str, list[float]] = {}


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    from .remote import _page as shell

    return HTMLResponse(
        shell(title, body), status_code=status, headers={"Cache-Control": "no-store"}
    )


def _esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def _text(value: object) -> str:
    return html.escape(str(value), quote=False)


def _note(message: str | None) -> str:
    return f'<p class="note">{_text(message)}</p>' if message else ""


def _password_form(req_id: str, client: tuple[str, str] | None, message: str | None = None,
                   status: int = 200) -> HTMLResponse:
    who = ""
    if client:
        who = (
            f"<p>Connecting <strong>{_esc(client[0])}</strong> → "
            f"<code>{_esc(client[1])}</code> to your Moodle account.</p>"
        )
    body = f"""
<h1>Sign in with your ENT account</h1>
{who}
{_note(message)}
<form method="post" action="/login">
  <input type="hidden" name="req" value="{_esc(req_id)}">
  <label for="username">ENT username</label>
  <input id="username" name="username" autocomplete="username" required>
  <label for="password">Password</label>
  <input id="password" name="password" type="password" autocomplete="current-password" required>
  <button type="submit">Sign in</button>
</form>
<p>Your password is sent to the university's login page and is never stored.
After sign-in you won't need to do this again unless the university ends
your session.</p>
"""
    return _page("Sign in to Moodle", body, status)


def _expired() -> HTMLResponse:
    return _page("Sign-in expired", f"<h1>Sign-in expired</h1><p>{_text(MSG_EXPIRED)}</p>")


def _choice_page(info: PageInfo, message: str | None = None) -> HTMLResponse:
    buttons = "".join(
        f'<button type="submit" name="method" value="{_esc(m["id"])}">{_esc(m["label"])}</button><br>'
        for m in info.methods
    )
    body = f"""<h1>Second step</h1>{_note(message)}
<p>Choose how to confirm it's you:</p>
<form method="post" action="/login/mfa">{buttons}</form>"""
    return _page("Confirm it's you", body)


def _code_page(message: str | None = None) -> HTMLResponse:
    body = f"""<h1>Enter your code</h1>{_note(message)}
<form method="post" action="/login/mfa">
  <label for="code">Verification code</label>
  <input id="code" name="code" inputmode="numeric" autocomplete="one-time-code" required>
  <button type="submit">Continue</button>
</form>"""
    return _page("Enter your code", body)


def _push_page() -> HTMLResponse:
    body = f"""<h1>Check your phone</h1><p>{_text(MSG_PUSH)}</p>
<p id="status"></p>
<script>
async function tick() {{
  try {{
    const r = await fetch('/login/status', {{credentials: 'same-origin'}});
    const s = await r.json();
    if (s.redirect) {{ window.location = s.redirect; return; }}
    if (s.state === 'expired' || s.state === 'unknown') {{
      document.getElementById('status').textContent = s.message || '';
      return;
    }}
  }} catch (e) {{}}
  setTimeout(tick, 2000);
}}
setTimeout(tick, 2000);
</script>"""
    return _page("Check your phone", body)


def _client_ip(request: Request) -> str:
    """Real client IP. Cloudflare's tunnel sets CF-Connecting-IP and overwrites
    any client-supplied value; X-Forwarded-For is client-controlled and ignored."""
    cf = request.headers.get("cf-connecting-ip")
    if cf:
        return cf.strip()
    return request.client.host if request.client else "?"


def _rate_limited(keys: list[str]) -> bool:
    """Record one attempt under every key; limited if any key is over."""
    now = time.time()
    for key in [k for k, v in RATE.items() if not v or now - v[-1] >= RATE_WINDOW]:
        del RATE[key]
    limited = False
    for key in keys:
        hits = [t for t in RATE.get(key, []) if now - t < RATE_WINDOW]
        hits.append(now)
        RATE[key] = hits
        limited = limited or len(hits) > RATE_LIMIT
    return limited


async def _drop(sid: str | None) -> None:
    entry = ATTEMPTS.pop(sid, None) if sid else None
    if entry is not None:
        try:
            await entry.attempt.close()
        except Exception:
            logger.exception("closing login attempt failed")


async def _sweep() -> None:
    now = time.time()
    for sid in [s for s, e in ATTEMPTS.items() if e.expires_at < now]:
        await _drop(sid)


_sweeper: asyncio.Task | None = None


def start_sweeper(interval: float = SWEEP_INTERVAL) -> asyncio.Task:
    """Close abandoned sign-ins even when nobody else visits the login page."""
    global _sweeper
    if _sweeper is None or _sweeper.done() or _sweeper.get_loop() is not asyncio.get_running_loop():

        async def loop() -> None:
            while True:
                await asyncio.sleep(interval)
                try:
                    await _sweep()
                except Exception:
                    logger.exception("login sweeper failed")

        _sweeper = asyncio.get_running_loop().create_task(loop())
    return _sweeper


class _Refused(Exception):
    """The chosen MFA method can't be relayed (passkey) or isn't on the page."""


async def _mfa_step(entry: Entry, form) -> PageInfo:
    if "method" in form:
        method = str(form["method"])
        chosen = next((m for m in entry.last.methods if m["id"] == method), None)
        if chosen is None or chosen["kind"] == "webauthn":
            raise _Refused()
        return await entry.attempt.choose(method)
    return await entry.attempt.submit_code(str(form.get("code", "")).strip())


def _secure_cookie() -> bool:
    from .remote import public_base_url

    return public_base_url().startswith("https://")


def login_routes(
    provider,
    store: Store,
    attempt_factory: Callable[[], object] | None = None,
) -> list[Route]:
    if attempt_factory is None:
        from .ent_login import LoginAttempt

        attempt_factory = LoginAttempt

    async def finalize(sid: str, entry: Entry) -> str | None:
        """Save the session, issue the OAuth code, return Claude's redirect URL.

        Returns "" if the pending request expired, None on any other failure.
        """
        try:
            if entry.username not in load_allowlist():
                return None
            user_id, name = await entry.attempt.finish()
            store.upsert_user(user_id, entry.username, name)
            return provider.issue_code(entry.req_id, user_id)
        except KeyError:
            return ""
        except Exception:
            logger.exception("finishing login failed for user=%s", entry.username)
            return None
        finally:
            await _drop(sid)

    async def render(sid: str, entry: Entry, info: PageInfo) -> Response:
        entry.last = info
        logger.info("login step user=%s state=%s", entry.username, info.state)
        if info.state == "logged_in":
            url = await finalize(sid, entry)
            if url:
                return RedirectResponse(url, status_code=302)
            if url == "":
                return _expired()
            return _password_form(
                entry.req_id, provider.pending_client_name(entry.req_id), MSG_UNKNOWN
            )
        if info.state in ("bad_credentials", "password"):
            await _drop(sid)
            return _password_form(
                entry.req_id, provider.pending_client_name(entry.req_id), MSG_BAD_PASSWORD
            )
        if info.state == "mfa_unsupported":
            await _drop(sid)
            body = (
                f"<h1>One more setup step</h1><p>{_text(MSG_PASSKEY_ONLY)}</p>"
                f'<p><a href="{_esc(OTP_MANAGER_URL)}" target="_blank" rel="noopener">'
                "Open the university MFA settings</a></p>"
            )
            return _page("Set up a second method", body)
        if info.state == "mfa_choice":
            return _choice_page(info)
        if info.state == "mfa_code":
            return _code_page()
        if info.state == "mfa_push":
            return _push_page()
        await _drop(sid)
        return _password_form(
            entry.req_id, provider.pending_client_name(entry.req_id), MSG_UNKNOWN
        )

    async def login_get(request: Request) -> Response:
        start_sweeper()
        await _sweep()
        req_id = request.query_params.get("req", "")
        client = provider.pending_client_name(req_id)
        if client is None:
            return _expired()
        return _password_form(req_id, client)

    async def login_post(request: Request) -> Response:
        start_sweeper()
        await _sweep()
        form = await request.form()
        req_id = str(form.get("req", ""))
        username = str(form.get("username", "")).strip().lower()
        if _rate_limited([f"ip:{_client_ip(request)}", f"user:{username}"]):
            return _page("Slow down", f"<h1>Slow down</h1><p>{_text(MSG_RATE)}</p>", 429)
        client = provider.pending_client_name(req_id)
        if client is None:
            return _expired()
        if not username or username not in load_allowlist():
            return _password_form(req_id, client, MSG_NOT_ALLOWED, status=403)

        await _drop(request.cookies.get(COOKIE))
        sid = secrets.token_urlsafe(24)
        entry = Entry(attempt_factory(), time.time() + LOGIN_TTL, req_id, username)
        ATTEMPTS[sid] = entry
        try:
            async with entry.lock:
                info = await entry.attempt.start(username, str(form.get("password", "")))
        except LoginBusy:
            await _drop(sid)
            return _page("Busy", f"<h1>Busy</h1><p>{_text(MSG_BUSY)}</p>", 503)
        except Exception:
            logger.exception("login start failed for user=%s", username)
            info = PageInfo("unknown")
        del form
        response = await render(sid, entry, info)
        if sid in ATTEMPTS:
            response.set_cookie(
                COOKIE,
                sid,
                max_age=LOGIN_TTL,
                path="/login",
                httponly=True,
                secure=_secure_cookie(),
                samesite="lax",
            )
        return response

    def current(request: Request) -> tuple[str | None, Entry | None]:
        sid = request.cookies.get(COOKIE)
        entry = ATTEMPTS.get(sid) if sid else None
        return sid, entry

    async def mfa_post(request: Request) -> Response:
        sid, entry = current(request)
        if entry is not None and entry.expires_at < time.time():
            await _drop(sid)
            entry = None
        await _sweep()
        if entry is None:
            return _expired()
        form = await request.form()
        if entry.lock.locked():
            return _page("One moment", "<h1>One moment</h1><p>Still working on your last step.</p>")
        try:
            async with entry.lock:
                info = await _mfa_step(entry, form)
        except _Refused:
            return _choice_page(entry.last, MSG_WEBAUTHN)
        except Exception:
            logger.exception("login mfa step failed for user=%s", entry.username)
            info = PageInfo("unknown")
        return await render(sid, entry, info)

    async def status_get(request: Request) -> Response:
        sid, entry = current(request)
        if entry is None or entry.expires_at < time.time():
            await _drop(sid)
            return JSONResponse({"state": "expired", "redirect": None, "message": MSG_EXPIRED})
        if entry.lock.locked():
            return JSONResponse({"state": entry.last.state, "redirect": None})
        try:
            async with entry.lock:
                info = await entry.attempt.poll()
        except Exception:
            logger.exception("login poll failed for user=%s", entry.username)
            info = PageInfo("unknown")
        entry.last = info
        if info.state == "logged_in":
            url = await finalize(sid, entry)
            if not url:
                return JSONResponse(
                    {"state": "expired", "redirect": None, "message": MSG_EXPIRED}
                )
            return JSONResponse({"state": "logged_in", "redirect": url})
        if info.state not in ("mfa_push", "mfa_code", "mfa_choice"):
            await _drop(sid)
            return JSONResponse({"state": "unknown", "redirect": None, "message": MSG_UNKNOWN})
        return JSONResponse({"state": info.state, "redirect": None})

    return [
        Route("/login", login_get, methods=["GET"]),
        Route("/login", login_post, methods=["POST"]),
        Route("/login/mfa", mfa_post, methods=["POST"]),
        Route("/login/status", status_get, methods=["GET"]),
    ]

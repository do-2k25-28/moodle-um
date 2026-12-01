"""Server-side ENT (CAS + esup-otp MFA) login, driven by a headless browser.

``classify`` turns whatever page the browser is on into a small state the web
login flow can render.  All CSS selectors live in ``SELECTORS`` so they can be
adjusted against real captures without touching the logic.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import shutil
import time
from dataclasses import dataclass, field
from html import escape as html_escape
from typing import Literal
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from .config import (
    USER_AGENT,
    Home,
    ensure_app_dir,
    get_site_url,
    load_config,
    moodle_user_home,
    save_config,
    users_dir,
)

logger = logging.getLogger("moodle_um.ent_login")

LoginState = Literal[
    "password",
    "mfa_unsupported",
    "bad_credentials",
    "mfa_choice",
    "mfa_code",
    "mfa_push",
    "logged_in",
    "unknown",
]

SELECTORS: dict[str, str] = {
    "username": "input[name=username]",
    "password": "input[name=password]",
    "submit": "button[name=submitBtn], button[type=submit], input[type=submit]",
    "remember": "input[name=rememberMe], input#rememberMe, input[name=publicWorkstation]",
    "error": "#loginErrorsPanel, .banner-danger, .alert-danger, #msg.errors, .errors",
    # Real esup-otp: <ul id="methodChoices"><li><a><span>label</span></a></li></ul>
    "method": "#methodChoices a, [data-method]",
    "code_input": (
        "input[name=token], input[autocomplete=one-time-code], input[name=otp], "
        "input[name=code]"
    ),
    "code_submit": "button[type=submit], input[type=submit]",
    "push_wait": "#push-wait, .push-wait, [data-state=push-wait]",
}

PUSH_TEXT = re.compile(
    r"(notification|push).{0,80}(t[ée]l[ée]phone|phone|application|app)", re.IGNORECASE | re.DOTALL
)
WEBAUTHN = re.compile(r"webauthn|passkey|u2f|cl[ée] de s[ée]curit[ée]|security key", re.IGNORECASE)


@dataclass
class PageInfo:
    state: LoginState
    methods: list[dict] = field(default_factory=list)
    message: str | None = None


def _method_kind(method_id: str, label: str) -> str:
    text = f"{method_id} {label}"
    if WEBAUTHN.search(text):
        return "webauthn"
    if re.search(r"push|esup.?auth|notification", text, re.IGNORECASE):
        return "push"
    return "code"


def _visible(el) -> bool:
    """Best-effort static visibility: no d-none/hidden class, hidden attr or
    display:none on the element or any ancestor."""
    node = el
    while node is not None and getattr(node, "name", None) not in (None, "[document]"):
        classes = node.get("class") or []
        style = (node.get("style") or "").replace(" ", "").lower()
        if (
            "d-none" in classes
            or "hidden" in classes
            or node.has_attr("hidden")
            or "display:none" in style
            or (node.name == "input" and node.get("type") == "hidden")
        ):
            return False
        node = node.parent
    return True


def method_id_of(data_method: str | None, label: str) -> str:
    return data_method or " ".join(label.split())


def classify(url: str, html: str, moodle_user_id: int) -> PageInfo:
    if moodle_user_id > 1:
        return PageInfo("logged_in")

    soup = BeautifulSoup(html or "", "lxml")
    if soup.select_one(SELECTORS["password"]):
        error = soup.select_one(SELECTORS["error"])
        if error and error.get_text(strip=True):
            return PageInfo("bad_credentials", message=error.get_text(" ", strip=True))
        return PageInfo("password")

    if any(_visible(el) for el in soup.select(SELECTORS["code_input"])):
        return PageInfo("mfa_code")

    if soup.select_one(SELECTORS["push_wait"]):
        return PageInfo("mfa_push")

    methods = []
    for el in soup.select(SELECTORS["method"]):
        label = el.get_text(" ", strip=True)
        method_id = method_id_of(el.get("data-method"), label)
        if method_id:
            methods.append(
                {"id": method_id, "label": label, "kind": _method_kind(method_id, label)}
            )
    if methods and all(m["kind"] == "webauthn" for m in methods):
        return PageInfo("mfa_unsupported", methods=methods)
    if methods:
        return PageInfo("mfa_choice", methods=methods)

    body = soup.get_text(" ", strip=True)
    if PUSH_TEXT.search(body):
        return PageInfo("mfa_push")
    return PageInfo("unknown")


# --------------------------------------------------------------------------
# Headless browser driver
# --------------------------------------------------------------------------

MAX_BROWSERS = 3
SLOT_WAIT = 20.0
_browser_slots: asyncio.Semaphore | None = None


class LoginBusy(RuntimeError):
    """Every login browser slot is in use."""


def _slots() -> asyncio.Semaphore:
    global _browser_slots
    if _browser_slots is None:
        _browser_slots = asyncio.Semaphore(MAX_BROWSERS)
    return _browser_slots


def sanitize_capture(html: str) -> str:
    """Strip everything a person typed (and one-time tokens) from a page."""
    soup = BeautifulSoup(html or "", "lxml")
    for el in soup.find_all("input"):
        if el.has_attr("value"):
            el["value"] = ""
    for el in soup.find_all("textarea"):
        el.string = ""
    return str(soup)


def _capture(url: str, title: str, html: str, state: str) -> None:
    """MOODLE_UM_LOGIN_CAPTURE=1: save each login page (values blanked) so
    the CAS / esup-otp selectors can be fitted to the real pages."""
    if os.environ.get("MOODLE_UM_LOGIN_CAPTURE") != "1":
        return
    from . import config

    out = config.APP_DIR / "login-captures"
    out.mkdir(parents=True, exist_ok=True)
    try:
        out.chmod(0o700)
    except OSError:
        pass
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = out / f"{stamp}-{secrets.token_hex(3)}-{state}.html"
    header = f"<!-- url: {html_escape(url)} | title: {html_escape(title)} | state: {state} -->\n"
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(header + sanitize_capture(html))


async def acquire_slot() -> None:
    try:
        await asyncio.wait_for(_slots().acquire(), timeout=SLOT_WAIT)
    except TimeoutError as exc:
        raise LoginBusy() from exc


def install_home(tmp: Home, final: Home) -> None:
    """Replace a person's session with a fresh login, keeping their files/."""
    kept = None
    old_files = final.path / "files"
    if old_files.exists():
        kept = tmp.path.parent / f".keep-{secrets.token_hex(6)}"
        shutil.move(str(old_files), str(kept))
    if final.path.exists():
        shutil.rmtree(final.path, ignore_errors=True)
    final.path.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(tmp.path), str(final.path))
    if kept is not None:
        shutil.move(str(kept), str(final.path / "files"))


class LoginAttempt:
    """One person's in-progress ENT sign-in in a private headless browser."""

    def __init__(self) -> None:
        self.tmp = Home(users_dir() / f".login-{secrets.token_hex(8)}")
        self._pw = None
        self._context = None
        self._page = None
        self._slot_held = False

    async def _settle(self) -> None:
        try:
            await self._page.wait_for_load_state("networkidle", timeout=10000)
        except Exception:
            pass

    async def _info(self) -> PageInfo:
        page = self._page
        uid = 0
        site_host = urlparse(get_site_url()).hostname or ""
        if (urlparse(page.url).hostname or "") == site_host:
            from .auth import _user_id

            uid = await _user_id(page)
        try:
            content = await page.content()
        except Exception:
            content = ""
        info = classify(page.url, content, uid)
        title = ""
        try:
            title = await page.title()
        except Exception:
            pass
        if info.state == "unknown":
            logger.warning("unrecognised ENT page url=%s title=%r", page.url, title)
        try:
            _capture(page.url, title, content, info.state)
        except Exception:
            logger.exception("saving login capture failed")
        return info

    async def start(self, username: str, password: str) -> PageInfo:
        from playwright.async_api import async_playwright

        from .auth import _launch_kwargs

        await acquire_slot()
        self._slot_held = True
        ensure_app_dir(self.tmp)
        self._pw = await async_playwright().start()
        self._context = await self._pw.chromium.launch_persistent_context(
            **_launch_kwargs(True, self.tmp)
        )
        self._page = (
            self._context.pages[0] if self._context.pages else await self._context.new_page()
        )
        await self._page.goto(
            f"{get_site_url()}/login/index.php?authCAS=CAS",
            wait_until="domcontentloaded",
            timeout=45000,
        )
        info = await self._info()
        if info.state != "password":
            return info
        await self._page.fill(SELECTORS["username"], username)
        await self._page.fill(SELECTORS["password"], password)
        remember = self._page.locator(SELECTORS["remember"])
        try:
            if await remember.count() and not await remember.first.is_checked():
                await remember.first.check()
        except Exception:
            pass
        await self._page.locator(SELECTORS["submit"]).first.click()
        await self._settle()
        return await self._info()

    async def choose(self, method_id: str) -> PageInfo:
        buttons = self._page.locator(SELECTORS["method"])
        for i in range(await buttons.count()):
            button = buttons.nth(i)
            found = method_id_of(
                await button.get_attribute("data-method"), await button.inner_text()
            )
            if found == method_id:
                await button.click()
                break
        await self._settle()
        return await self._info()

    async def submit_code(self, code: str) -> PageInfo:
        await self._page.fill(SELECTORS["code_input"], code)
        button = self._page.locator(SELECTORS["code_submit"])
        if await button.count():
            await button.first.click()
        else:
            await self._page.keyboard.press("Enter")
        await self._settle()
        return await self._info()

    async def poll(self) -> PageInfo:
        await self._settle()
        return await self._info()

    async def finish(self) -> tuple[int, str]:
        """Persist the signed-in session under the person's Moodle id."""
        from .auth import _user_id, save_storage_state

        page = self._page
        user_id = await _user_id(page)
        name = ""
        for selector, attr in (("span.userinitials", "title"), (".logininfo a", None)):
            try:
                loc = page.locator(selector).first
                name = (await loc.get_attribute(attr) if attr else await loc.inner_text()) or ""
                name = name.strip()
            except Exception:
                name = ""
            if name:
                break
        try:
            ua = await page.evaluate("() => navigator.userAgent")
        except Exception:
            ua = USER_AGENT
        state = await self._context.storage_state()
        await self.close(keep_files=True)

        final = moodle_user_home(user_id)
        install_home(self.tmp, final)
        save_storage_state(state, final)
        cfg = load_config(final)
        cfg.update(
            {
                "site_url": get_site_url(final),
                "user_id": user_id,
                "user_name": name,
                "user_agent": ua,
            }
        )
        save_config(cfg, final)
        return user_id, name

    async def close(self, keep_files: bool = False) -> None:
        try:
            if self._context is not None:
                await self._context.close()
        except Exception:
            pass
        try:
            if self._pw is not None:
                await self._pw.stop()
        except Exception:
            pass
        self._context = self._pw = self._page = None
        if self._slot_held:
            self._slot_held = False
            _slots().release()
        if not keep_files:
            shutil.rmtree(self.tmp.path, ignore_errors=True)

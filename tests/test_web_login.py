import asyncio
import logging
from typing import ClassVar
from urllib.parse import parse_qs, urlparse

import pytest
from mcp.server.auth.provider import AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull
from starlette.applications import Starlette
from starlette.testclient import TestClient

from moodle_um import config, web_login
from moodle_um.ent_login import PageInfo
from moodle_um.oauth import MoodleOAuthProvider
from moodle_um.oauth_store import Store

CALLBACK = "https://claude.ai/api/mcp/auth_callback"
PASSWORD = "hunter2-super-secret"


class FakeAttempt:
    instances: ClassVar[list["FakeAttempt"]] = []
    script: ClassVar[list[PageInfo]] = []

    def __init__(self):
        self.closed = False
        self.calls = []
        FakeAttempt.instances.append(self)

    def _next(self):
        return FakeAttempt.script.pop(0)

    async def start(self, username, password):
        self.calls.append(("start", username))
        return self._next()

    async def choose(self, method_id):
        self.calls.append(("choose", method_id))
        return self._next()

    async def submit_code(self, code):
        self.calls.append(("code", code))
        return self._next()

    async def poll(self):
        self.calls.append(("poll",))
        return self._next()

    async def finish(self):
        return 42, "Alice A"

    async def close(self):
        self.closed = True


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    config.save_allowlist({"alice"})
    FakeAttempt.instances = []
    FakeAttempt.script = []
    web_login.ATTEMPTS.clear()
    web_login.RATE.clear()
    store = Store(tmp_path / "oauth.sqlite3")
    provider = MoodleOAuthProvider(store, "http://testserver/login")
    app = Starlette(routes=web_login.login_routes(provider, store, attempt_factory=FakeAttempt))
    with TestClient(app, follow_redirects=False) as client:
        yield client, provider, store


def new_req(provider, state="st"):
    c = OAuthClientInformationFull(
        client_id="c1",
        client_name="Claude",
        redirect_uris=[CALLBACK],
        token_endpoint_auth_method="none",
    )
    asyncio.run(provider.register_client(c))
    url = asyncio.run(
        provider.authorize(
            c,
            AuthorizationParams(
                state=state,
                scopes=None,
                code_challenge="x" * 43,
                redirect_uri=CALLBACK,
                redirect_uri_provided_explicitly=True,
            ),
        )
    )
    return parse_qs(urlparse(url).query)["req"][0]


def post_password(client, req, username="alice", password=PASSWORD):
    return client.post("/login", data={"req": req, "username": username, "password": password})


def test_login_page_shows_client(env):
    client, provider, _ = env
    req = new_req(provider)
    resp = client.get(f"/login?req={req}")
    assert resp.status_code == 200
    assert "Claude" in resp.text and "claude.ai" in resp.text


def test_unknown_request_shows_restart(env):
    client, _, _ = env
    resp = client.get("/login?req=nope")
    assert web_login.MSG_EXPIRED in resp.text


def test_not_allowlisted_never_starts_browser(env):
    client, provider, _ = env
    req = new_req(provider)
    resp = post_password(client, req, username="mallory")
    assert resp.status_code == 403
    assert web_login.MSG_NOT_ALLOWED in resp.text
    assert FakeAttempt.instances == []


def test_password_to_code_to_redirect(env):
    client, provider, _store = env
    req = new_req(provider, state="keep-me")
    FakeAttempt.script = [PageInfo("mfa_code"), PageInfo("logged_in")]
    resp = post_password(client, req, username="Alice")
    assert resp.status_code == 200
    assert 'name="code"' in resp.text
    resp = client.post("/login/mfa", data={"code": "123456"})
    assert resp.status_code == 302
    loc = resp.headers["location"]
    assert loc.startswith(CALLBACK + "?")
    q = parse_qs(urlparse(loc).query)
    assert q["state"] == ["keep-me"] and q["code"]
    assert FakeAttempt.instances[0].calls == [("start", "alice"), ("code", "123456")]
    assert FakeAttempt.instances[0].closed


def test_choice_then_push_status_redirect(env):
    client, provider, _ = env
    req = new_req(provider)
    methods = [{"id": "push", "label": "Esup Auth", "kind": "push"}]
    FakeAttempt.script = [
        PageInfo("mfa_choice", methods=methods),
        PageInfo("mfa_push"),
        PageInfo("mfa_push"),
        PageInfo("logged_in"),
    ]
    resp = post_password(client, req)
    assert "Esup Auth" in resp.text
    resp = client.post("/login/mfa", data={"method": "push"})
    assert web_login.MSG_PUSH in resp.text
    assert client.get("/login/status").json() == {"state": "mfa_push", "redirect": None}
    body = client.get("/login/status").json()
    assert body["state"] == "logged_in"
    assert body["redirect"].startswith(CALLBACK)


def test_webauthn_choice_is_refused(env):
    client, provider, _ = env
    req = new_req(provider)
    methods = [
        {"id": "webauthn", "label": "Passkey", "kind": "webauthn"},
        {"id": "totp", "label": "TOTP", "kind": "code"},
    ]
    FakeAttempt.script = [PageInfo("mfa_choice", methods=methods)]
    post_password(client, req)
    resp = client.post("/login/mfa", data={"method": "webauthn"})
    assert web_login.MSG_WEBAUTHN in resp.text
    assert ("choose", "webauthn") not in FakeAttempt.instances[0].calls


def test_retry_after_bad_credentials_starts_fresh_attempt(env):
    client, provider, _ = env
    req = new_req(provider)
    FakeAttempt.script = [PageInfo("bad_credentials"), PageInfo("mfa_code")]
    resp = post_password(client, req)
    assert web_login.MSG_BAD_PASSWORD in resp.text
    assert FakeAttempt.instances[0].closed
    resp = post_password(client, req)
    assert 'name="code"' in resp.text
    assert len(FakeAttempt.instances) == 2


def test_expired_attempt_shows_restart_and_closes_browser(env):
    client, provider, _ = env
    req = new_req(provider)
    FakeAttempt.script = [PageInfo("mfa_code")]
    post_password(client, req)
    for entry in web_login.ATTEMPTS.values():
        entry.expires_at = 0
    resp = client.post("/login/mfa", data={"code": "1"})
    assert web_login.MSG_EXPIRED in resp.text
    assert FakeAttempt.instances[0].closed
    assert web_login.ATTEMPTS == {}


def test_unknown_page_closes_attempt(env):
    client, provider, _ = env
    req = new_req(provider)
    FakeAttempt.script = [PageInfo("unknown")]
    resp = post_password(client, req)
    assert web_login.MSG_UNKNOWN in resp.text
    assert FakeAttempt.instances[0].closed


def test_password_not_in_any_response_or_log(env, caplog):
    caplog.set_level(logging.DEBUG)
    client, provider, _store = env
    req = new_req(provider)
    FakeAttempt.script = [PageInfo("bad_credentials"), PageInfo("mfa_code"), PageInfo("logged_in")]
    bodies = [post_password(client, req).text, post_password(client, req).text]
    bodies.append(client.post("/login/mfa", data={"code": "1"}).headers["location"])
    assert all(PASSWORD not in b for b in bodies)
    assert PASSWORD not in caplog.text
    assert PASSWORD.encode() not in (config.APP_DIR / "oauth.sqlite3").read_bytes()


def test_rate_limit_sixth_attempt_429(env):
    client, provider, _ = env
    req = new_req(provider)
    FakeAttempt.script = [PageInfo("bad_credentials")] * 5
    for _ in range(5):
        assert post_password(client, req).status_code == 200
    resp = post_password(client, req)
    assert resp.status_code == 429
    assert len(FakeAttempt.instances) == 5


def test_finish_upserts_user_and_clears_needs_login(env):
    client, provider, store = env
    store.upsert_user(42, "alice", "old")
    store.set_needs_login(42, True)
    req = new_req(provider)
    FakeAttempt.script = [PageInfo("logged_in")]
    resp = post_password(client, req)
    assert resp.status_code == 302
    user = store.get_user(42)
    assert user["needs_login"] is False
    assert user["display_name"] == "Alice A"
    assert user["ent_username"] == "alice"


def test_login_cookie_flags(env):
    client, provider, _ = env
    req = new_req(provider)
    FakeAttempt.script = [PageInfo("mfa_code")]
    resp = post_password(client, req)
    cookie = resp.headers["set-cookie"].lower()
    assert "mu_login=" in cookie and "httponly" in cookie and "samesite=lax" in cookie
    assert "path=/login" in cookie


def test_passkey_only_account_gets_setup_instructions(env):
    client, provider, _ = env
    req = new_req(provider)
    methods = [{"id": "key", "label": "Authenticate by security key", "kind": "webauthn"}]
    FakeAttempt.script = [PageInfo("mfa_unsupported", methods=methods)]
    resp = post_password(client, req)
    assert web_login.MSG_PASSKEY_ONLY in resp.text
    assert "app.umontpellier.fr/otpum" in resp.text
    assert FakeAttempt.instances[0].closed

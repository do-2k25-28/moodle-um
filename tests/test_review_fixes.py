"""Regression tests for the final-review fix pass."""

import asyncio
import sys
import time
import types

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from moodle_um import auth, config, ent_login, keepalive, oauth_store, web_login
from moodle_um.ent_login import PageInfo
from moodle_um.oauth import MoodleOAuthProvider
from moodle_um.oauth_store import Store

from .test_web_login import FakeAttempt, new_req, post_password

# --- Important 1: transient failures must not log users out ---------------

def test_silent_refresh_launch_failure_is_transient(tmp_path, monkeypatch):
    home = config.Home(tmp_path)
    home.state_file.parent.mkdir(parents=True, exist_ok=True)
    home.state_file.write_text("{}")

    def boom():
        raise RuntimeError("chromium failed to launch")

    fake = types.ModuleType("playwright.async_api")
    fake.async_playwright = boom
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake)
    with pytest.raises(auth.TransientAuthError):
        asyncio.run(auth.silent_refresh(home=home))


def test_transient_error_is_not_auth_error():
    assert not issubclass(auth.TransientAuthError, auth.AuthError)


def test_keepalive_transient_error_keeps_tokens(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    monkeypatch.setattr(keepalive, "APP_DIR", tmp_path)
    monkeypatch.setattr(keepalive, "DEFAULT_HOME", config.Home(tmp_path))
    monkeypatch.setattr(oauth_store, "_store", None)
    store = oauth_store.get_store()
    store.upsert_user(5, "e", "E")
    store.save_token("t", "access", "c", 5, [], int(time.time()) + 60)
    home = config.moodle_user_home(5)
    home.path.mkdir(parents=True)
    home.state_file.write_text("{}")

    async def flaky(home=None):
        raise auth.TransientAuthError("moodle down")

    monkeypatch.setattr(keepalive, "connect", flaky)
    asyncio.run(keepalive.ping_all())
    assert store.get_user(5)["needs_login"] is False
    assert store.load_token("t", "access") is not None


# --- Important 3: abandoned attempts / busy browsers ----------------------

def test_sweeper_closes_abandoned_attempt():
    closed = []

    class A:
        async def close(self):
            closed.append(True)

    async def main():
        web_login.ATTEMPTS.clear()
        web_login.ATTEMPTS["x"] = web_login.Entry(A(), 0, "r", "u")
        task = web_login.start_sweeper(interval=0.01)
        await asyncio.sleep(0.05)
        task.cancel()

    asyncio.run(main())
    assert closed == [True]
    assert web_login.ATTEMPTS == {}


def test_browser_slot_wait_times_out(monkeypatch):
    monkeypatch.setattr(ent_login, "SLOT_WAIT", 0.01)

    async def main():
        ent_login._browser_slots = asyncio.Semaphore(0)
        with pytest.raises(ent_login.LoginBusy):
            await ent_login.acquire_slot()

    asyncio.run(main())
    ent_login._browser_slots = None


# --- web login fixtures -----------------------------------------------------

@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    config.save_allowlist({"alice", "bob"})
    FakeAttempt.instances = []
    FakeAttempt.script = []
    web_login.ATTEMPTS.clear()
    web_login.RATE.clear()
    store = Store(tmp_path / "oauth.sqlite3")
    provider = MoodleOAuthProvider(store, "http://testserver/login")
    app = Starlette(routes=web_login.login_routes(provider, store, attempt_factory=FakeAttempt))
    with TestClient(app, follow_redirects=False) as client:
        yield client, provider, store


def test_busy_shows_retry_page(env, monkeypatch):
    client, provider, _ = env
    req = new_req(provider)

    async def busy(self, username, password):
        raise ent_login.LoginBusy()

    monkeypatch.setattr(FakeAttempt, "start", busy)
    resp = post_password(client, req)
    assert resp.status_code == 503
    assert web_login.MSG_BUSY in resp.text


# --- Important 4: rate limit can't be bypassed ----------------------------

def test_rate_limit_ignores_spoofed_forwarded_for(env):
    client, provider, _ = env
    req = new_req(provider)
    FakeAttempt.script = [PageInfo("bad_credentials")] * 10
    codes = [
        client.post(
            "/login",
            data={"req": req, "username": "alice", "password": "x"},
            headers={"x-forwarded-for": f"10.0.0.{i}"},
        ).status_code
        for i in range(6)
    ]
    assert codes[-1] == 429


def test_rate_limit_per_username_across_ips(env):
    client, provider, _ = env
    req = new_req(provider)
    FakeAttempt.script = [PageInfo("bad_credentials")] * 10
    codes = [
        client.post(
            "/login",
            data={"req": req, "username": "alice", "password": "x"},
            headers={"cf-connecting-ip": f"203.0.113.{i}"},
        ).status_code
        for i in range(6)
    ]
    assert codes[-1] == 429


def test_rate_table_prunes_old_keys():
    web_login.RATE.clear()
    web_login.RATE["ip:old"] = [time.time() - web_login.RATE_WINDOW - 1]
    web_login._rate_limited(["ip:new"])
    assert "ip:old" not in web_login.RATE


# --- Minor promoted: double submit / finish failure ------------------------

def test_finish_failure_shows_message_not_500(env, monkeypatch):
    client, provider, _ = env
    req = new_req(provider)

    async def broken(self):
        raise RuntimeError("page closed")

    monkeypatch.setattr(FakeAttempt, "finish", broken)
    FakeAttempt.script = [PageInfo("logged_in")]
    resp = post_password(client, req)
    assert resp.status_code == 200
    assert web_login.MSG_UNKNOWN in resp.text


def test_status_while_step_running_does_not_drive_page(env):
    client, provider, _ = env
    req = new_req(provider)
    FakeAttempt.script = [PageInfo("mfa_push")]
    post_password(client, req)
    entry = next(iter(web_login.ATTEMPTS.values()))

    class Held:
        def locked(self):
            return True

    entry.lock = Held()
    body = client.get("/login/status").json()
    assert body == {"state": "mfa_push", "redirect": None}
    assert ("poll",) not in FakeAttempt.instances[0].calls


# --- Minor promoted: re-login keeps the user's files ------------------------

def test_install_home_keeps_existing_files(tmp_path):
    final = config.Home(tmp_path / "m1")
    (final.path / "files").mkdir(parents=True)
    (final.path / "files" / "notes.pdf").write_text("keep")
    (final.path / "storage_state.json").write_text("old")
    tmp = config.Home(tmp_path / ".login-x")
    tmp.path.mkdir()
    (tmp.path / "browser_profile").mkdir()
    ent_login.install_home(tmp, final)
    assert (final.path / "files" / "notes.pdf").read_text() == "keep"
    assert (final.path / "browser_profile").is_dir()
    assert not tmp.path.exists()


# --- Minor promoted: access tokens follow allowlist / needs_login ----------

def test_access_token_rejected_after_allowlist_edit(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    config.save_allowlist({"alice"})
    store = Store(tmp_path / "o.sqlite3")
    store.upsert_user(42, "alice", "A")
    store.save_token("tok", "access", "c", 42, [], int(time.time()) + 60)
    provider = MoodleOAuthProvider(store, "http://x/login")
    assert asyncio.run(provider.load_access_token("tok")) is not None
    config.save_allowlist(set())
    assert asyncio.run(provider.load_access_token("tok")) is None
    config.save_allowlist({"alice"})
    store.set_needs_login(42, True)
    assert asyncio.run(provider.load_access_token("tok")) is None

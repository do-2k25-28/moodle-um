import asyncio
import base64
import hashlib
import importlib
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from moodle_um import auth, config, oauth, oauth_store, web_login
from moodle_um.ent_login import PageInfo

CALLBACK = "https://claude.ai/api/mcp/auth_callback"
MCP_HEADERS = {"accept": "application/json, text/event-stream"}


class FakeAttempt:
    def __init__(self):
        self.user_id = FakeAttempt.next_user

    async def start(self, username, password):
        return PageInfo("logged_in")

    async def finish(self):
        return self.user_id, f"User {self.user_id}"

    async def close(self):
        pass


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    monkeypatch.setenv("MOODLE_UM_OAUTH", "1")
    monkeypatch.setenv("MOODLE_UM_PUBLIC_URL", "http://localhost")
    monkeypatch.setenv("MOODLE_UM_MCP_PATH", "/mcp")
    monkeypatch.setattr(oauth_store, "_store", None)
    monkeypatch.setattr(oauth, "_provider", None)
    config.save_allowlist({"alice", "bob"})
    web_login.ATTEMPTS.clear()
    web_login.RATE.clear()
    FakeAttempt.next_user = 42
    from moodle_um import mcp_server, remote

    mcp_server = importlib.reload(mcp_server)
    remote = importlib.reload(remote)
    app = remote.build_http_app(attempt_factory=FakeAttempt)
    yield app, mcp_server
    monkeypatch.delenv("MOODLE_UM_OAUTH")
    importlib.reload(mcp_server)
    importlib.reload(remote)


def run_with_client(app, fn):
    async def main():
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://localhost", follow_redirects=False
            ) as client:
                return await fn(client)

    return asyncio.run(main())


async def obtain_token(client, username="alice", user_id=42):
    FakeAttempt.next_user = user_id
    reg = await client.post(
        "/register",
        json={
            "redirect_uris": [CALLBACK],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "client_name": "Claude",
        },
    )
    assert reg.status_code == 201, reg.text
    client_id = reg.json()["client_id"]
    verifier = "v" * 64
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    resp = await client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": CALLBACK,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "s1",
        },
    )
    assert resp.status_code == 302, resp.text
    login_url = resp.headers["location"]
    req = parse_qs(urlparse(login_url).query)["req"][0]
    resp = await client.post(
        "/login", data={"req": req, "username": username, "password": "pw"}
    )
    assert resp.status_code == 302, resp.text
    code = parse_qs(urlparse(resp.headers["location"]).query)["code"][0]
    tok = await client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CALLBACK,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    assert tok.status_code == 200, tok.text
    return tok.json()["access_token"]


async def call_tool(client, token, name, arguments=None):
    return await client.post(
        "/mcp",
        headers={**MCP_HEADERS, "authorization": f"Bearer {token}"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        },
    )


def test_well_known_metadata_served(server):
    app, _ = server

    async def go(client):
        meta = await client.get("/.well-known/oauth-authorization-server")
        prm = await client.get("/.well-known/oauth-protected-resource/mcp")
        return meta, prm

    meta, prm = run_with_client(app, go)
    assert meta.status_code == 200
    assert meta.json()["registration_endpoint"].endswith("/register")
    assert prm.status_code == 200


def test_mcp_without_token_401_with_www_authenticate(server):
    app, _ = server

    async def go(client):
        return await client.post(
            "/mcp", headers=MCP_HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )

    resp = run_with_client(app, go)
    assert resp.status_code == 401
    assert "bearer" in resp.headers["www-authenticate"].lower()


def test_full_dcr_authorize_login_token_flow(server):
    app, _ = server

    async def go(client):
        token = await obtain_token(client)
        return await client.post(
            "/mcp",
            headers={**MCP_HEADERS, "authorization": f"Bearer {token}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )

    resp = run_with_client(app, go)
    assert resp.status_code == 200, resp.text
    names = [t["name"] for t in resp.json()["result"]["tools"]]
    assert "moodle_list_courses" in names


def test_two_tokens_resolve_to_two_homes_concurrently(server, monkeypatch):
    app, mcp_server = server
    seen = []

    async def fake_connect(home=None):
        here = config.current_home().path.name
        await asyncio.sleep(0.05)
        seen.append((here, config.current_home().path.name))
        raise auth.AuthError("stop")

    monkeypatch.setattr(mcp_server, "connect", fake_connect)

    async def go(client):
        ta = await obtain_token(client, "alice", 42)
        tb = await obtain_token(client, "bob", 43)
        await asyncio.gather(
            call_tool(client, ta, "moodle_status"), call_tool(client, tb, "moodle_status")
        )

    run_with_client(app, go)
    assert sorted(seen) == [("m42", "m42"), ("m43", "m43")]


def test_auth_error_revokes_and_next_request_401(server, monkeypatch):
    app, mcp_server = server

    async def fake_connect(home=None):
        raise auth.AuthError("expired")

    monkeypatch.setattr(mcp_server, "connect", fake_connect)

    async def go(client):
        token = await obtain_token(client)
        first = await call_tool(client, token, "moodle_list_courses")
        second = await call_tool(client, token, "moodle_list_courses")
        return first, second

    first, second = run_with_client(app, go)
    assert first.status_code == 200
    assert "Reconnect the Moodle connector" in first.text
    assert second.status_code == 401
    assert oauth_store.get_store().get_user(42)["needs_login"] is True


def test_login_tool_points_to_connect(server):
    app, _ = server

    async def go(client):
        token = await obtain_token(client)
        return await call_tool(client, token, "moodle_login")

    resp = run_with_client(app, go)
    assert "Reconnect the Moodle connector" in resp.text


def test_download_dest_outside_user_dir_refused(server):
    app, _ = server

    async def go(client):
        token = await obtain_token(client)
        return await call_tool(
            client,
            token,
            "moodle_download_file",
            {"url": "https://moodle.umontpellier.fr/pluginfile.php/1/x.pdf", "dest": "/etc/x"},
        )

    resp = run_with_client(app, go)
    assert "outside your files folder" in resp.text


def test_safe_user_path(tmp_path, monkeypatch):
    from moodle_um.mcp_server import _safe_user_path

    home = config.Home(tmp_path / "users" / "m1")
    token = config.set_current_home(home)
    try:
        assert _safe_user_path("a/b.pdf") == home.path / "files" / "a" / "b.pdf"
        with pytest.raises(ValueError):
            _safe_user_path("../m2/storage_state.json")
        with pytest.raises(ValueError):
            _safe_user_path("/etc/passwd")
    finally:
        config.reset_current_home(token)


class _DummyClient:
    async def close(self):
        pass


def test_auth_error_inside_tool_revokes(server, monkeypatch):
    app, mcp_server = server

    async def ok_connect(home=None):
        return _DummyClient()

    async def expired(client, query=None):
        raise auth.AuthError("expired mid-call")

    monkeypatch.setattr(mcp_server, "connect", ok_connect)
    monkeypatch.setattr(mcp_server.services, "list_courses", expired)

    async def go(client):
        token = await obtain_token(client)
        first = await call_tool(client, token, "moodle_list_courses")
        second = await call_tool(client, token, "moodle_list_courses")
        return first, second

    first, second = run_with_client(app, go)
    assert "Reconnect the Moodle connector" in first.text
    assert second.status_code == 401


def test_browser_tool_auth_error_revokes(server, monkeypatch):
    app, mcp_server = server

    async def expired(url, actions, screenshot=False):
        raise auth.AuthError("redirected to CAS")

    monkeypatch.setattr(mcp_server.browser, "run_actions", expired)

    async def go(client):
        token = await obtain_token(client)
        first = await call_tool(client, token, "moodle_browser", {"url": "/my/"})
        second = await call_tool(client, token, "moodle_browser", {"url": "/my/"})
        return first, second

    first, second = run_with_client(app, go)
    assert "Reconnect the Moodle connector" in first.text
    assert second.status_code == 401


def test_transient_error_does_not_revoke(server, monkeypatch):
    app, mcp_server = server

    async def flaky(home=None):
        raise auth.TransientAuthError("moodle down")

    monkeypatch.setattr(mcp_server, "connect", flaky)

    async def go(client):
        token = await obtain_token(client)
        first = await call_tool(client, token, "moodle_list_courses")
        second = await call_tool(client, token, "moodle_list_courses")
        return first, second

    first, second = run_with_client(app, go)
    assert "temporarily unreachable" in first.text
    assert second.status_code == 200

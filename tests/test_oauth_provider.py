import asyncio
from urllib.parse import parse_qs, urlparse

import pytest
from mcp.server.auth.provider import AuthorizationParams, RegistrationError, TokenError
from mcp.shared.auth import OAuthClientInformationFull

from moodle_um import config
from moodle_um.oauth import (
    MoodleOAuthProvider,
    allowed_redirect_hosts,
    build_auth_settings,
)
from moodle_um.oauth_store import Store

CALLBACK = "https://claude.ai/api/mcp/auth_callback"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    monkeypatch.delenv("MOODLE_UM_OAUTH_REDIRECT_HOSTS", raising=False)
    config.save_allowlist({"alice"})
    store = Store(tmp_path / "oauth.sqlite3")
    store.upsert_user(42, "alice", "Alice")
    provider = MoodleOAuthProvider(store, "https://srv.example/login")
    return store, provider


def client(redirect=CALLBACK):
    return OAuthClientInformationFull(
        client_id="c1",
        client_name="Claude",
        redirect_uris=[redirect],
        grant_types=["authorization_code", "refresh_token"],
        token_endpoint_auth_method="none",
    )


def params(state="st"):
    return AuthorizationParams(
        state=state,
        scopes=None,
        code_challenge="x" * 43,
        redirect_uri=CALLBACK,
        redirect_uri_provided_explicitly=True,
    )


def run(coro):
    return asyncio.run(coro)


def login(provider, store):
    """Register, authorize, and complete a login for user 42; return tokens."""
    c = client()
    run(provider.register_client(c))
    url = run(provider.authorize(c, params()))
    req = parse_qs(urlparse(url).query)["req"][0]
    redirect = provider.issue_code(req, 42)
    code = parse_qs(urlparse(redirect).query)["code"][0]
    loaded = run(provider.load_authorization_code(c, code))
    return c, run(provider.exchange_authorization_code(c, loaded))


def test_register_rejects_foreign_redirect(env):
    _, provider = env
    with pytest.raises(RegistrationError) as exc:
        run(provider.register_client(client("https://evil.example/cb")))
    assert exc.value.error == "invalid_redirect_uri"


def test_register_rejects_lookalike_host(env):
    _, provider = env
    with pytest.raises(RegistrationError):
        run(provider.register_client(client("https://evilclaude.ai/cb")))


def test_register_accepts_claude_ai_callback(env):
    _store, provider = env
    run(provider.register_client(client()))
    assert run(provider.get_client("c1")).client_name == "Claude"


def test_redirect_hosts_env_override(monkeypatch):
    monkeypatch.setenv("MOODLE_UM_OAUTH_REDIRECT_HOSTS", "a.test, b.test")
    assert allowed_redirect_hosts() == ["a.test", "b.test"]


def test_authorize_redirects_to_login_with_req(env):
    _store, provider = env
    c = client()
    run(provider.register_client(c))
    url = run(provider.authorize(c, params()))
    assert url.startswith("https://srv.example/login?req=")
    req = parse_qs(urlparse(url).query)["req"][0]
    assert provider.pending_client_name(req) == ("Claude", "claude.ai")


def test_issue_code_then_exchange_yields_tokens_with_subject(env):
    store, provider = env
    _, token = login(provider, store)
    assert token.refresh_token
    assert token.expires_in == 3600
    access = run(provider.load_access_token(token.access_token))
    assert access.subject == "42"


def test_issue_code_keeps_state(env):
    _store, provider = env
    c = client()
    run(provider.register_client(c))
    url = run(provider.authorize(c, params("my-state")))
    req = parse_qs(urlparse(url).query)["req"][0]
    redirect = provider.issue_code(req, 42)
    assert redirect.startswith(CALLBACK + "?")
    assert parse_qs(urlparse(redirect).query)["state"] == ["my-state"]


def test_issue_code_unknown_request_raises(env):
    _, provider = env
    with pytest.raises(KeyError):
        provider.issue_code("nope", 42)


def test_code_is_single_use(env):
    _store, provider = env
    c = client()
    run(provider.register_client(c))
    url = run(provider.authorize(c, params()))
    req = parse_qs(urlparse(url).query)["req"][0]
    code = parse_qs(urlparse(provider.issue_code(req, 42)).query)["code"][0]
    loaded = run(provider.load_authorization_code(c, code))
    run(provider.exchange_authorization_code(c, loaded))
    assert run(provider.load_authorization_code(c, code)) is None


def test_refresh_rotates_old_refresh_invalid(env):
    store, provider = env
    c, token = login(provider, store)
    rt = run(provider.load_refresh_token(c, token.refresh_token))
    new = run(provider.exchange_refresh_token(c, rt, []))
    assert new.refresh_token != token.refresh_token
    assert run(provider.load_refresh_token(c, token.refresh_token)) is None
    assert run(provider.load_access_token(new.access_token)).subject == "42"


def test_refresh_denied_after_allowlist_removal(env):
    store, provider = env
    c, token = login(provider, store)
    config.save_allowlist(set())
    rt = run(provider.load_refresh_token(c, token.refresh_token))
    with pytest.raises(TokenError):
        run(provider.exchange_refresh_token(c, rt, []))
    assert store.load_token(token.access_token, "access") is None


def test_refresh_denied_when_needs_login(env):
    store, provider = env
    c, token = login(provider, store)
    store.set_needs_login(42, True)
    rt = run(provider.load_refresh_token(c, token.refresh_token))
    with pytest.raises(TokenError):
        run(provider.exchange_refresh_token(c, rt, []))


def test_revoke_access_token(env):
    store, provider = env
    _, token = login(provider, store)
    access = run(provider.load_access_token(token.access_token))
    run(provider.revoke_token(access))
    assert run(provider.load_access_token(token.access_token)) is None


def test_build_auth_settings():
    s = build_auth_settings("https://h.example")
    assert str(s.issuer_url).rstrip("/") == "https://h.example"
    assert s.client_registration_options.enabled
    assert s.revocation_options.enabled
    assert str(s.resource_server_url) == "https://h.example/mcp"

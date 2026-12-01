"""OAuth 2.1 authorization server for the remote MCP endpoint.

The MCP SDK serves the OAuth endpoints (metadata, /register, /authorize,
/token, /revoke) and calls this provider.  ``authorize`` does not issue a code
itself: it parks the request and sends the browser to our ENT login page,
which calls :meth:`MoodleOAuthProvider.issue_code` once the person has signed
in to Moodle.
"""

from __future__ import annotations

import os
import secrets
import time
from contextvars import ContextVar
from urllib.parse import urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from .config import load_allowlist
from .oauth_store import Store, get_store

CODE_TTL = 300
ACCESS_TTL = 3600
REFRESH_TTL = 90 * 24 * 3600
PENDING_TTL = 300
DEFAULT_REDIRECT_HOSTS = ["claude.ai", "claude.com"]

_current_user: ContextVar[int | None] = ContextVar("moodle_oauth_user", default=None)


def current_user_id() -> int | None:
    """Moodle user id of the person making the current MCP request."""
    return _current_user.get()


def allowed_redirect_hosts() -> list[str]:
    env = os.environ.get("MOODLE_UM_OAUTH_REDIRECT_HOSTS")
    if env:
        return [h.strip().lower() for h in env.split(",") if h.strip()]
    return list(DEFAULT_REDIRECT_HOSTS)


def _host_allowed(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host:
        return False
    return any(host == h or host.endswith("." + h) for h in allowed_redirect_hosts())


def build_auth_settings(public_url: str) -> AuthSettings:
    base = public_url.rstrip("/")
    return AuthSettings(
        issuer_url=base,
        resource_server_url=base + "/mcp",
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True),
        # One resource server per issuer: every token we issue is for /mcp.
        validate_token_resource=False,
    )


class MoodleOAuthProvider:
    def __init__(self, store: Store, login_url: str) -> None:
        self.store = store
        self.login_url = login_url

    # clients -------------------------------------------------------------
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        data = self.store.get_client(client_id)
        return OAuthClientInformationFull.model_validate(data) if data else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in (client_info.redirect_uris or [])]
        if not uris or not all(_host_allowed(u) for u in uris):
            raise RegistrationError(
                "invalid_redirect_uri",
                "This server only accepts Claude connector callbacks.",
            )
        self.store.save_client(
            client_info.client_id, client_info.model_dump(mode="json", exclude_none=True)
        )

    # authorization -------------------------------------------------------
    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        req_id = secrets.token_urlsafe(24)
        self.store.save_pending(
            req_id,
            client.client_id,
            params.model_dump(mode="json"),
            time.time() + PENDING_TTL,
        )
        return f"{self.login_url}?req={req_id}"

    def pending_client_name(self, req_id: str) -> tuple[str, str] | None:
        found = self.store.peek_pending(req_id)
        if not found:
            return None
        client_id, params = found
        data = self.store.get_client(client_id) or {}
        host = urlparse(params["redirect_uri"]).hostname or ""
        return data.get("client_name") or client_id, host

    def issue_code(self, req_id: str, user_id: int) -> str:
        found = self.store.pop_pending(req_id)
        if not found:
            raise KeyError(req_id)
        client_id, params = found
        code = secrets.token_urlsafe(32)
        self.store.save_code(
            code,
            {
                "client_id": client_id,
                "user_id": user_id,
                "scopes": params.get("scopes") or [],
                "code_challenge": params["code_challenge"],
                "redirect_uri": params["redirect_uri"],
                "redirect_uri_provided_explicitly": params["redirect_uri_provided_explicitly"],
                "resource": params.get("resource"),
            },
            time.time() + CODE_TTL,
        )
        return construct_redirect_uri(params["redirect_uri"], code=code, state=params.get("state"))

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        data = self.store.load_code(authorization_code)
        if not data or data["client_id"] != client.client_id:
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=data["scopes"],
            expires_at=time.time() + CODE_TTL,
            client_id=data["client_id"],
            code_challenge=data["code_challenge"],
            redirect_uri=data["redirect_uri"],
            redirect_uri_provided_explicitly=data["redirect_uri_provided_explicitly"],
            resource=data.get("resource"),
            subject=str(data["user_id"]),
        )

    def _issue_tokens(
        self, client_id: str, user_id: int, scopes: list[str], resource: str | None
    ) -> OAuthToken:
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        now = int(time.time())
        self.store.save_token(access, "access", client_id, user_id, scopes, now + ACCESS_TTL)
        self.store.save_token(refresh, "refresh", client_id, user_id, scopes, now + REFRESH_TTL)
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=ACCESS_TTL,
            refresh_token=refresh,
            scope=" ".join(scopes) or None,
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        if self.store.load_code(authorization_code.code) is None:
            raise TokenError("invalid_grant", "Authorization code already used or expired.")
        self.store.delete_code(authorization_code.code)
        return self._issue_tokens(
            client.client_id,
            int(authorization_code.subject),
            authorization_code.scopes,
            authorization_code.resource,
        )

    # refresh -------------------------------------------------------------
    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        data = self.store.load_token(refresh_token, "refresh")
        if not data or data["client_id"] != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=data["client_id"],
            scopes=data["scopes"],
            expires_at=data["expires_at"],
            subject=str(data["user_id"]),
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        user_id = int(refresh_token.subject)
        user = self.store.get_user(user_id)
        if (
            user is None
            or user["needs_login"]
            or user["ent_username"] not in load_allowlist()
        ):
            self.store.revoke_user(user_id)
            raise TokenError("invalid_grant", "Sign in to Moodle again.")
        self.store.delete_token(refresh_token.token)
        return self._issue_tokens(
            client.client_id, user_id, scopes or refresh_token.scopes, refresh_token.resource
        )

    # access --------------------------------------------------------------
    async def load_access_token(self, token: str) -> AccessToken | None:
        data = self.store.load_token(token, "access")
        if not data:
            return None
        user = self.store.get_user(data["user_id"])
        if user is None or user["needs_login"] or user["ent_username"] not in load_allowlist():
            return None
        return AccessToken(
            token=token,
            client_id=data["client_id"],
            scopes=data["scopes"],
            expires_at=data["expires_at"],
            subject=str(data["user_id"]),
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self.store.delete_token(token.token)


_provider: MoodleOAuthProvider | None = None


def get_provider(login_url: str | None = None) -> MoodleOAuthProvider:
    global _provider
    if _provider is None:
        from .remote import public_base_url

        _provider = MoodleOAuthProvider(get_store(), login_url or public_base_url() + "/login")
    return _provider


class OAuthHomeMiddleware:
    """Bind each MCP request to the caller's own Moodle session directory.

    Runs outside the SDK's auth middleware, so it validates the bearer token
    itself.  Without a valid token the request gets a home that does not
    exist (never the server owner's default session); the SDK then answers
    401 before any tool runs.
    """

    def __init__(self, app, provider: MoodleOAuthProvider, protected_path: str = "/mcp") -> None:
        self.app = app
        self.provider = provider
        self.protected_path = protected_path

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not scope.get("path", "").startswith(
            self.protected_path
        ):
            await self.app(scope, receive, send)
            return
        from .config import (
            Home,
            moodle_user_home,
            reset_current_home,
            set_current_home,
            users_dir,
        )

        token = ""
        for key, value in scope.get("headers", []):
            if key.lower() == b"authorization":
                text = value.decode("latin-1")
                if text.lower().startswith("bearer "):
                    token = text[7:].strip()
        access = await self.provider.load_access_token(token) if token else None
        if access is not None and access.subject:
            user_id = int(access.subject)
            home = moodle_user_home(user_id)
        else:
            user_id = None
            home = Home(users_dir() / ".unauthenticated")
        home_reset = set_current_home(home)
        user_reset = _current_user.set(user_id)
        try:
            await self.app(scope, receive, send)
        finally:
            _current_user.reset(user_reset)
            reset_current_home(home_reset)


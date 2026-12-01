# OAuth "Sign in once" Connector Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let several people connect the Moodle MCP from the claude.ai web connector by clicking Connect and signing in with ENT + MFA on a page this server hosts. After that, tokens and the Moodle session renew themselves.

**Architecture:** The MCP Python SDK's built-in OAuth authorization server (`FastMCP(auth=…, auth_server_provider=…)`) is backed by a small SQLite store. Its `authorize()` redirects to our own `/login` pages. Those pages drive a headless Playwright Chromium through CAS and esup-otp, then save a per-user session under `users/m<moodle_id>/` and issue the auth code. An ASGI middleware maps each validated access token to that user's `Home` through the existing `set_current_home` ContextVar.

**Tech Stack:** Python 3.12+, `mcp` SDK (`mcp.server.auth`), Starlette/uvicorn, Playwright, sqlite3 (stdlib), pytest (tests use `asyncio.run`, no pytest-asyncio).

**Spec:** `docs/superpowers/specs/2026-12-01-oauth-ent-login-design.md`

## Global Constraints

- OAuth mode is enabled by `MOODLE_UM_OAUTH=1` (HTTP transport only). The stdio mode and the single-user CLI behave exactly as today.
- ENT passwords never reach disk, logs, exceptions, the SQLite store or any HTML response. Log URLs and page titles only.
- Lifetimes: auth code 300 s, single use. Access token 3600 s. Refresh token 90 days, rotated on every use. Login attempt (in-memory) 300 s.
- Tokens, codes and refresh tokens are stored only as SHA-256 hashes.
- Redirect URIs are allowed only on hosts `claude.ai` and `claude.com` (exact host or subdomain). `MOODLE_UM_OAUTH_REDIRECT_HOSTS` (comma-separated) replaces that list.
- Allowlist file: `APP_DIR/allowed_users.txt`, one ENT username per line, lower-cased, `#` comments. Missing or empty file means nobody can sign in.
- Rate limits: 5 password submissions per client IP per 15 min. At most 3 concurrent headless login browsers.
- New per-user homes live at `users/m<moodle_user_id>/`. Legacy `users/<token_hash>/` directories are ignored by all new code.
- Legacy `/connect` + static bearer stays available only when `MOODLE_UM_LEGACY_CONNECT=1`, and never together with `MOODLE_UM_OAUTH=1`.
- Session cookie for the login flow: `mu_login`, HttpOnly, Secure, SameSite=Lax, path `/login`.

## Review Focus

1. **An access token for user A while user B's request is in flight:** each request must resolve to its own home. Test: concurrent requests with two tokens in Task 5.
2. **A user removed from the allowlist who still holds a refresh token:** the refresh must fail and the tokens must be revoked. Test in Task 2 (`test_refresh_denied_after_allowlist_removal`).
3. **A wrong password, then a correct one, in the same browser tab:** the second attempt must work and must not reuse a dead Playwright context. Test in Task 4 (`test_retry_after_bad_credentials_starts_fresh_attempt`).
4. **A user whose Moodle session cannot be renewed:** the next MCP request must get 401, not a 500 or a tool error loop. Test in Task 5 (`test_auth_error_revokes_and_next_request_401`).
5. **A login page left open longer than 5 minutes:** the user gets "This sign-in expired, start again from Claude", the browser context is closed and nothing leaks. Test in Task 4 (`test_expired_attempt_shows_restart_and_closes_browser`).

---

### Task 1: OAuth/user store

**Files:**
- Create: `src/moodle_um/oauth_store.py`
- Modify: `src/moodle_um/config.py` (add `moodle_user_home`, `allowlist_file`)
- Test: `tests/test_oauth_store.py`

**Interfaces:**
- Produces (`config.py`): `moodle_user_home(moodle_user_id: int) -> Home` (returns `Home(users_dir() / f"m{id}")`), `allowlist_file() -> Path`, `load_allowlist() -> set[str]`, `save_allowlist(names: set[str]) -> None`.
- Produces (`oauth_store.py`), class `Store(path: Path)` backed by sqlite3, with tables `clients`, `pending`, `codes`, `tokens`, `users`. Methods:
  - `save_client(client_id: str, data: dict) -> None`, `get_client(client_id: str) -> dict | None`
  - `save_pending(req_id: str, client_id: str, params: dict, expires_at: float) -> None`, `pop_pending(req_id: str) -> tuple[str, dict] | None` (None if expired)
  - `save_code(code: str, data: dict, expires_at: float) -> None`, `load_code(code: str) -> dict | None`, `delete_code(code: str) -> None`
  - `save_token(token: str, kind: Literal["access","refresh"], client_id: str, user_id: int, scopes: list[str], expires_at: int) -> None`, `load_token(token: str, kind) -> dict | None` (None if expired), `delete_token(token: str) -> None`, `revoke_user(user_id: int) -> int` (count removed)
  - `upsert_user(user_id: int, ent_username: str, display_name: str) -> None`, `get_user(user_id: int) -> dict | None`, `user_by_ent(ent_username: str) -> dict | None`, `set_needs_login(user_id: int, value: bool) -> None`, `list_users() -> list[dict]`
  - Module function `hash_secret(value: str) -> str` (sha256 hex). All token, code and refresh lookups hash first.
- The store file is `APP_DIR/oauth.sqlite3`, mode 0600. Default instance comes from `get_store() -> Store` (lazy singleton).

- [ ] **Step 1: Write failing tests**: `test_token_stored_hashed` (raw token string not present in the db file bytes; `load_token` returns `user_id`), `test_expired_token_returns_none`, `test_pending_is_single_use` (second `pop_pending` → None), `test_revoke_user_removes_access_and_refresh` (returns 2), `test_db_file_mode_0600`, `test_allowlist_lowercases_and_ignores_comments` (file `"Alice\n# x\n\n bob \n"` → `{"alice","bob"}`), `test_missing_allowlist_is_empty`.
- [ ] **Step 2: Run** `uv run pytest tests/test_oauth_store.py -v`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement** the store and config helpers. Open a new `sqlite3.connect` per call; this is low volume, so there's no shared-connection threading risk.
- [ ] **Step 4: Run** the same command. Expected: PASS. Then `uv run pytest -q`: all pass.
- [ ] **Step 5: Commit** `feat: sqlite store for oauth clients, tokens and users`.

### Task 2: OAuth authorization server provider

**Files:**
- Create: `src/moodle_um/oauth.py`
- Test: `tests/test_oauth_provider.py`

**Interfaces:**
- Consumes: `Store`, `hash_secret`, `load_allowlist` (Task 1).
- Produces: `class MoodleOAuthProvider(store: Store, login_url: str)` implementing `mcp.server.auth.provider.OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]`.
  - `register_client`: raise `RegistrationError("invalid_redirect_uri", …)` unless every redirect URI host is in `allowed_redirect_hosts()`.
  - `authorize(client, params) -> str`: save pending (300 s), return `f"{login_url}?req={req_id}"`.
  - `exchange_authorization_code`: issue access + refresh tokens with `subject=str(user_id)`, delete the code.
  - `exchange_refresh_token`: reject (raise `TokenError("invalid_grant")`) if the user is not in the allowlist or `needs_login`. In that case also `revoke_user`. Otherwise rotate.
  - `load_access_token`: return an `AccessToken` with `subject=str(user_id)`, or None.
  - `issue_code(req_id: str, user_id: int) -> str`: called by the login flow. Pops the pending request and returns the full redirect URL (`construct_redirect_uri(redirect_uri, code=…, state=…)`). Raises `KeyError` if the request is unknown or expired.
  - `pending_client_name(req_id: str) -> tuple[str, str] | None`: (client_name, redirect host) for the consent line on the login page, without consuming the request.
- Produces: `allowed_redirect_hosts() -> list[str]`, `build_auth_settings(public_url: str) -> AuthSettings` (issuer = public URL, DCR enabled, revocation enabled, `resource_server_url = public_url + "/mcp"`).

- [ ] **Step 1: Write failing tests** (drive with `asyncio.run`): `test_register_rejects_foreign_redirect` (`https://evil.example/cb` → RegistrationError), `test_register_accepts_claude_ai_callback` (`https://claude.ai/api/mcp/auth_callback`), `test_authorize_redirects_to_login_with_req`, `test_issue_code_then_exchange_yields_tokens_with_subject`, `test_code_is_single_use`, `test_refresh_rotates_old_refresh_invalid`, `test_refresh_denied_after_allowlist_removal` (expects TokenError and `store.load_token(access)` is None), `test_refresh_denied_when_needs_login`.
- [ ] **Step 2: Run** `uv run pytest tests/test_oauth_provider.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `oauth.py`. Generate secrets with `secrets.token_urlsafe(32)`.
- [ ] **Step 4: Run** it. Expected: PASS.
- [ ] **Step 5: Commit** `feat: oauth authorization server provider`.

### Task 3: CAS / esup-otp page classifier

**Files:**
- Create: `src/moodle_um/ent_login.py` (classifier part)
- Create: `tests/fixtures/cas/password.html` (the real page: `curl -sSL -c jar -b jar 'https://moodle.umontpellier.fr/login/index.php?authCAS=CAS'`), and synthetic `bad_credentials.html`, `otp_choice.html`, `otp_code.html`, `otp_push.html`
- Test: `tests/test_ent_login_classify.py`

**Interfaces:**
- Produces: `LoginState = Literal["password","bad_credentials","mfa_choice","mfa_code","mfa_push","logged_in","unknown"]`; `@dataclass class PageInfo: state: LoginState; methods: list[dict]  # {"id": str, "label": str, "kind": "code"|"push"|"webauthn"}; message: str | None`; `classify(url: str, html: str, moodle_user_id: int) -> PageInfo`.
- Rules: `moodle_user_id > 1` → `logged_in`. CAS URL with `input[name=password]` plus an error block (`.alert-danger`, `#msg.errors`, `.error`) → `bad_credentials`. Same without an error → `password`. An esup-otp method list → `mfa_choice`. A visible OTP text input (`input[name=token]` or `autocomplete=one-time-code`) → `mfa_code`. Push wait text or element → `mfa_push`. Anything else → `unknown`. Selectors live in one module-level dict `SELECTORS` so they can be fixed after the real capture in Task 7.

- [ ] **Step 1: Write failing tests**: one test per fixture asserting `state`, plus `test_choice_lists_methods_with_kinds` (synthetic page with push, totp and webauthn → three methods, webauthn kind `"webauthn"`), plus `test_logged_in_wins_over_html`.
- [ ] **Step 2: Run** `uv run pytest tests/test_ent_login_classify.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** `classify` with BeautifulSoup (already a dependency).
- [ ] **Step 4: Run** it. Expected: PASS.
- [ ] **Step 5: Commit** `feat: classify CAS and esup-otp login pages`.

### Task 4: Headless login driver + web login routes

**Files:**
- Modify: `src/moodle_um/ent_login.py` (driver)
- Create: `src/moodle_um/web_login.py` (Starlette routes + HTML)
- Test: `tests/test_web_login.py`

**Interfaces:**
- Consumes: `classify`, `PageInfo` (Task 3); `MoodleOAuthProvider.issue_code`, `pending_client_name` (Task 2); `Store.upsert_user`, `set_needs_login`, `load_allowlist`, `moodle_user_home` (Task 1); `auth.save_storage_state`, `config.save_config`.
- Produces (`ent_login.py`): `class LoginAttempt` with `async start(username: str, password: str) -> PageInfo`, `async choose(method_id: str) -> PageInfo`, `async submit_code(code: str) -> PageInfo`, `async poll() -> PageInfo`, `async finish() -> tuple[int, str]` (moodle_user_id, display name; moves the temp profile to `moodle_user_home(id)`, writes `storage_state.json` 0600 and config), `async close() -> None`. Temp profile dir `users/.login-<random>`. `start` ticks a CAS "remember me" checkbox if present (`SELECTORS["remember"]`). It also has a factory hook `browser_factory` so tests can inject a fake.
- Produces (`web_login.py`): `login_routes(provider, store) -> list[Route]`: `GET /login?req=` (form showing "Connecting <client> → <host>"), `POST /login` (allowlist check → `LoginAttempt.start`), `POST /login/mfa` (fields `method` or `code`), `GET /login/status` (JSON `{"state": …, "redirect": url|None}` for push polling), and `ATTEMPTS: dict[str, tuple[LoginAttempt, float, str]]` keyed by the `mu_login` cookie, holding (attempt, expires_at, req_id). Every page is rendered with the existing `remote._page` style.
- User-facing copy (exact):
  - not allowlisted: "This account isn't enabled on this server. Ask the server owner to add you."
  - bad password: "ENT rejected that username or password."
  - webauthn picked: "Security keys and passkeys can't be used here. Pick another method."
  - expired: "This sign-in expired. Start again from Claude (Settings → Connectors → Connect)."
  - unknown: "Something unexpected happened on the ENT page. Try again in a minute."

- [ ] **Step 1: Write failing tests** with a fake `LoginAttempt` (scripted `PageInfo` sequence) and Starlette `TestClient`: `test_not_allowlisted_never_starts_browser`, `test_password_to_code_to_redirect` (final 302 `Location` starts with the client redirect URI and contains `code=` and the original `state`), `test_push_status_returns_redirect_when_logged_in`, `test_retry_after_bad_credentials_starts_fresh_attempt` (first attempt closed; second is a new instance), `test_expired_attempt_shows_restart_and_closes_browser`, `test_password_not_in_any_response_or_log` (caplog + all response bodies don't contain the password), `test_rate_limit_sixth_attempt_429`, `test_finish_upserts_user_and_clears_needs_login`.
- [ ] **Step 2: Run** `uv run pytest tests/test_web_login.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** the driver (Playwright `launch_persistent_context` with `auth._launch_kwargs(headless=True, …)` and an `asyncio.Semaphore(3)`) and the routes. A background sweep, run on each request, closes expired attempts.
- [ ] **Step 4: Run** it. Expected: PASS. Then `uv run pytest -q`: all pass.
- [ ] **Step 5: Commit** `feat: web ENT login flow with MFA steps`.

### Task 5: Wire OAuth into the HTTP server

**Files:**
- Modify: `src/moodle_um/mcp_server.py:22-50` (conditional auth), `_with_client` / tool error paths, `moodle_login`, download destination
- Modify: `src/moodle_um/remote.py` (`run_http`: mount login routes, add `OAuthHomeMiddleware`, keep legacy behind `MOODLE_UM_LEGACY_CONNECT`)
- Test: `tests/test_oauth_http.py`

**Interfaces:**
- Consumes: Tasks 1, 2 and 4.
- Produces: `OAuth = os.environ.get("MOODLE_UM_OAUTH") == "1"`. When it is set, `FastMCP(..., auth=build_auth_settings(public_base_url()), auth_server_provider=get_provider())`, and the MCP path is `/mcp`. `class OAuthHomeMiddleware` (pure ASGI). For the MCP path it reads `scope["user"].access_token.subject`, then `set_current_home(moodle_user_home(int(subject)))`. If there's no subject, it returns 401 (fail closed, never `DEFAULT_HOME`).
- Session death: in OAuth mode, when a tool's `connect()` raises `auth.AuthError`, call `store.set_needs_login(uid, True)` and `store.revoke_user(uid)`. The tool returns `{"authenticated": False, "error": "Your Moodle session expired. Reconnect the Moodle connector in Claude (Settings → Connectors)."}`.
- `moodle_login` in OAuth mode returns the same reconnect message without opening a browser. Downloads go to `moodle_user_home(uid).path / "downloads"`.

- [ ] **Step 1: Write failing tests** with `TestClient(app)` built from the real `mcp.streamable_http_app()` in OAuth mode (env set via monkeypatch, then `importlib.reload`): `test_well_known_metadata_served` (`/.well-known/oauth-authorization-server` has `registration_endpoint`; `/.well-known/oauth-protected-resource/mcp` is present), `test_mcp_without_token_401_with_www_authenticate`, `test_two_tokens_resolve_to_two_homes_concurrently` (a patched tool records `current_home()` per call), `test_auth_error_revokes_and_next_request_401`, `test_full_dcr_authorize_login_token_flow` (register → authorize → fake login → token → `tools/list` 200).
- [ ] **Step 2: Run** `uv run pytest tests/test_oauth_http.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** the wiring.
- [ ] **Step 4: Run** it. Expected: PASS. Then `uv run pytest -q`: all pass, including the existing `test_remote.py` with legacy mode on.
- [ ] **Step 5: Commit** `feat: oauth-protected multi-user MCP endpoint`.

### Task 6: Admin CLI and keepalive for the new layout

**Files:**
- Modify: `src/moodle_um/cli.py` (new `users` sub-app), `src/moodle_um/keepalive.py:58-68` (`session_homes`)
- Test: `tests/test_users_cli.py`

**Interfaces:**
- Produces: `moodle-um users add <ent>` and `remove <ent>`. `remove` also calls `store.revoke_user` and deletes `moodle_user_home(id)` if the user is known. `moodle-um users list` prints ENT username, display name, allowlisted yes/no, `needs_login`, and whether a session exists.
- `session_homes()` returns `DEFAULT_HOME` (if it exists), plus `users/m*` homes whose user is not `needs_login`. Legacy hash directories are skipped. A keepalive ping that fails with `AuthError` sets `needs_login` and revokes, the same as Task 5.

- [ ] **Step 1: Write failing tests** (Typer `CliRunner`): `test_users_add_then_list`, `test_users_remove_revokes_and_deletes_home`, `test_session_homes_skips_legacy_and_needs_login`.
- [ ] **Step 2: Run** `uv run pytest tests/test_users_cli.py -v`. Expected: FAIL.
- [ ] **Step 3: Implement** it.
- [ ] **Step 4: Run** it. Expected: PASS.
- [ ] **Step 5: Commit** `feat: users admin commands; keepalive per-user layout`.

### Task 7: Deployment, docs, real-world check

**Files:**
- Modify: `systemd/moodle-um-mcp-http.service` (set `MOODLE_UM_OAUTH=1`, `--path /mcp`, drop secret path), `README.md` ("Claude.ai / cloud clients" section rewritten for users and the admin), `CHANGELOG.md`, `ROADMAP.md`
- Possibly modify: `ent_login.SELECTORS` and `tests/fixtures/cas/*` after the capture

- [ ] **Step 1: Rewrite the README user section** to three steps: add a custom connector with URL `https://<host>/mcp` → click Connect → sign in with ENT + MFA. Admin section: allowlist commands, env vars, Funnel (`tailscale funnel --bg 8765`), keepalive timer, and that sign-in lasts "as long as ENT allows; you may occasionally be asked to reconnect".
- [ ] **Step 2: Lint** with `uv run ruff check . && uv run pytest -q`. Expected: clean, all pass.
- [ ] **Step 3: Commit** `docs: oauth connector setup`.
- [ ] **Step 4 (manual, with the owner):** on the homelab, fix the current 502 (service running on 8765, Funnel pointing at it), deploy, `moodle-um users add <owner ent>`. Then connect from claude.ai and complete one real login with MFA. Save the real MFA pages (title, URL and HTML with inputs blanked) into `tests/fixtures/cas/` to replace the synthetic ones, adjust `SELECTORS` until `uv run pytest tests/test_ent_login_classify.py` passes on them, and commit `test: real esup-otp fixtures`.

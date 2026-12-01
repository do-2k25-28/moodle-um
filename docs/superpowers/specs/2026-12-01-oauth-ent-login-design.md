# Design: "Sign in once" OAuth connector with server-side ENT login

Date: 2026-12-01 · Status: draft for approval

## Intent

The Moodle UM MCP server runs on the homelab (`moodle-mcp` tailnet node,
exposed publicly with Tailscale Funnel because claude.ai connects from
Anthropic's cloud, not from the user's devices). It should be usable by several
people, each on their own Moodle account, from the **claude.ai web connector**,
and be friendly for non-technical users:

- Add the connector URL in Claude, click **Connect**, sign in with ENT
  username + password + MFA on a page served by this server. Done.
- No Python/uv/Chromium on the user's machine, no files to upload, no tokens to
  paste.
- After that, it keeps working by itself: Claude refreshes its OAuth tokens
  automatically, and the server keeps the Moodle session alive.

## Goals

- OAuth 2.1 authorization server built into the HTTP MCP app, compatible with
  claude.ai custom connectors (metadata discovery, dynamic client registration,
  PKCE, refresh tokens).
- A web login page that drives ENT/CAS login with a headless Chromium on the
  server, including the esup-otp MFA step (push approval and code entry).
- One persistent server-side Moodle session + browser profile per person, so the
  existing silent CAS renewal (`auth.py`) and keepalive work for every user.
- When a Moodle session is unrecoverable, Claude is prompted to reconnect
  (the MCP endpoint answers 401) instead of tools failing with obscure errors.

## Non-goals

- Storing ENT passwords, or bypassing/automating MFA. Silent renewal relies only
  on the CAS cookie in the saved browser profile; once CAS itself expires, the
  user signs in again.
- Passkey/WebAuthn MFA through the relay (bound to the CAS origin; impossible).
  The page tells the user to pick another method.
- Teacher/admin features, a user-management web UI.

## Anti-goals (fails even if it "works")

- An ENT password ever written to disk, logs, tracebacks or the OAuth store.
- Any person with a UM account being able to use the homelab just by finding the
  URL (see Access control).
- One user's requests reaching another user's Moodle session.

## Constraints

- Python 3.12+, existing deps (`mcp` SDK with `mcp.server.auth`, Playwright,
  Starlette/uvicorn). Chromium available on the homelab.
- Single process, single host; low user count (tens at most). File/SQLite
  storage is fine.
- CAS flow: `moodle.umontpellier.fr/login/index.php?authCAS=CAS` →
  `cas.umontpellier.fr/pre-otp/login` (form fields `username`, `password`,
  `execution`, `_eventId`, plus `deviceFingerprint`/`geolocation`) → esup-otp
  method choice / code / push → back to Moodle.
- Public exposure only through Funnel (HTTPS terminated by Tailscale).

## Approaches considered

- **A. Own login form + server-driven headless browser (chosen).** Cleanest
  UX; password only transits server memory. Coupled to CAS/esup-otp page
  structure; MFA methods need explicit handling.
- **B. Streamed remote browser view.** Handles any MFA generically, but clunky
  (especially on phones) and more work. Rejected.
- **C. Keep `storage_state.json` upload, wrapped in OAuth.** Least work but
  still needs a local install; fails the friendliness goal. Rejected as the main
  path; the existing upload/bearer flow may stay as an admin fallback.

## Design

### Components

1. **OAuth provider** (`src/moodle_um/oauth.py`): implements the SDK's
   `OAuthAuthorizationServerProvider` and is passed to `FastMCP(auth=...,
   auth_server_provider=...)` so the SDK mounts `/.well-known/*`,
   `/register`, `/authorize`, `/token`, `/revoke` and bearer checking on the MCP
   endpoint.
   - Clients (DCR), authorization codes (single use, 5 min), access tokens
     (1 h), refresh tokens (90 days, rotated on use) stored in SQLite under the
     app dir, tokens stored **hashed**.
   - Each token maps to a `moodle_user_id`.
   - `authorize()` does not issue a code; it stores the pending request and
     redirects to `/login?req=<id>`.
2. **Login flow** (`src/moodle_um/web_login.py`): Starlette routes
   `GET/POST /login`, `/login/mfa`, `/login/status` (polled for push).
   - In-memory `LoginSession` keyed by random id (cookie, HttpOnly, Secure,
     SameSite=Lax), TTL 5 min, holds the Playwright context for that attempt.
   - Step 1: username + password → headless Chromium (temporary profile dir)
     opens the CAS URL, fills the form, submits. Password variable dropped
     right after `fill`.
   - The page then classifies the resulting browser state:
     `bad_credentials` | `mfa_choice` (list methods found on the page) |
     `mfa_code` | `mfa_push_wait` | `logged_in` | `unknown`.
     Each maps to a simple HTML step. `unknown` shows a generic error and logs
     the URL + page title (never form values) for debugging.
   - Push: page shows "Approve on your phone" and polls `/login/status`.
   - On `logged_in`: read `M.cfg.userId` and user name, save storage state,
     move the temp profile to `users/<moodle_user_id>/` (replacing any old
     one), issue the OAuth auth code, redirect to Claude's `redirect_uri`.
   - Rate limit: 5 password attempts per IP per 15 min; concurrent headless
     logins capped (e.g. 3).
3. **User storage**: per-user `Home` keyed by Moodle user id instead of token
   hash, so re-signing-in replaces the session for the same person rather than
   creating a new directory. The request middleware sets
   `set_current_home(...)` from the validated access token (reuse of the
   existing ContextVar mechanism in `config.py`).
4. **Session health → reconnect**: if a tool hits `AuthError` after silent
   renewal fails, revoke that user's OAuth tokens and mark the user
   `needs_login`. The next MCP request gets 401, so Claude shows "reconnect".
   The tool result itself says: "Your Moodle session expired — reconnect the
   Moodle connector in Claude settings."
5. **Keepalive**: existing `keepalive --all` timer, updated to iterate the new
   per-user layout. Users marked `needs_login` are skipped.
6. **Access control**: allowlist of ENT usernames in
   `~/.config/moodle-um/allowed_users.txt`, checked **before** launching the
   browser; CLI `moodle-um users add|remove|list` manages it. Empty/missing
   allowlist = nobody can sign up (fail closed).
7. **Tools in multi-user mode**: `moodle_login` returns "use Connect in Claude"
   instead of opening a window; downloads go to a per-user directory.

### Deployment

- MCP at `https://moodle-mcp.<tailnet>.ts.net/mcp`; OAuth metadata at the
  host root. The secret-path scheme is no longer needed (OAuth protects the
  endpoint).
- `MOODLE_UM_PUBLIC_URL` gives the issuer URL. systemd unit updated.
- README: user section reduced to "add this URL as a custom connector, click
  Connect, sign in".
- First, fix the current outage: Funnel answers 502, so the service behind it
  on the homelab is not running or listening on another port.

### Testing

- Unit tests for the OAuth provider (code exchange, PKCE, refresh rotation,
  revocation, 401 after revocation).
- Login-state classifier tested against saved HTML fixtures of each CAS /
  esup-otp page (password page, wrong password, method choice, code, push).
- Middleware test: token A can never resolve to user B's home.
- One manual end-to-end run from claude.ai with a real account.

## Decisions from the builder check (author's calls)

- **Allowed OAuth clients:** `register_client` accepts only redirect URIs on
  `claude.ai` / `claude.com` (env `MOODLE_UM_OAUTH_REDIRECT_HOSTS` can extend
  it). This stops a malicious client from registering its own callback and
  phishing an allowlisted student through our real login page. The login page
  also shows "Connecting <client name> → <redirect host>".
- **Identity and allowlist:** store the ENT username (lower-cased, as typed and
  accepted by CAS) next to `moodle_user_id`. `moodle-um users remove <ent>`
  revokes that user's tokens and deletes their session. The allowlist is also
  checked on every token refresh.
- **Remember-me:** if the CAS form has a "remember me" / long-term option, the
  login ticks it, so silent renewal lasts as long as CAS allows. "Keeps working
  by itself" is best effort and is documented that way. Refresh tokens stay at
  90 days.
- **Existing users:** they reconnect through the new flow. Legacy
  `users/<token_hash>/` directories are left in place but ignored by the new
  code, and the keepalive iterates only the new layout. The legacy `/connect`
  route is off by default.

## Left to the builder

- Exact SQLite schema, HTML styling (reuse `_page()` style from `remote.py`).
- CSS selectors for esup-otp pages (capture fixtures from a real login first).
- Whether to keep the old `/connect` upload + static bearer as an admin-only
  fallback (default: keep, behind `MOODLE_UM_LEGACY_CONNECT=1`).

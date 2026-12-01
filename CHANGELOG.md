# Changelog

## Unreleased

- **Sign in once from Claude:** `MOODLE_UM_OAUTH=1` turns the HTTP server into
  an OAuth 2.1 authorization server. Users add the connector URL, click
  Connect, and sign in with ENT + MFA on a server-hosted page (headless
  Chromium drives CAS and esup-otp). No local install, no files, no tokens to
  paste. Refresh tokens rotate; Moodle sessions are kept alive per user.
- Allowlist of ENT usernames: `moodle-um users add|remove|list`. Removing a
  user revokes their tokens and deletes their session.
- Dead Moodle sessions revoke the user's tokens so Claude asks them to
  reconnect.
- In multi-user mode, file paths in tools are confined to the user's own
  folder (previously any server path was accepted).
- The upload + static-token flow is now opt-in (`MOODLE_UM_LEGACY_CONNECT=1`).

## 0.5.1 — 2026-11-10

- Fix the systemd keepalive unit: `--all` must be paired with `--once` so the
  oneshot service exits after pinging every user session.

## 0.5.0 — 2026-11-10

- **Multi-user remote MCP:** per-user session directories and personal bearer
  tokens, selected by `Authorization: Bearer <token>` or `X-Moodle-Token`.
- `/connect` onboarding page: upload a `storage_state.json`, validate it
  against Moodle, get a token.
- `keepalive --all` refreshes every uploaded user session.
- Per-user homes via `Home` and request-scoped context; the single-user CLI and
  stdio MCP are unchanged.
- Remote onboarding deliberately does not use OAuth: Claude's OAuth cannot read
  a user's Moodle domain-scoped cookies.

## 0.4.0 — 2026-11-10

- **Remote MCP mode:** Streamable HTTP transport (`moodle-um mcp --http`),
  suitable for claude.ai custom connectors behind HTTPS.
- `systemd/moodle-um-mcp-http.service` unit and Tailscale Funnel instructions.
- `MOODLE_UM_MCP_TRANSPORT`, `MOODLE_UM_MCP_HOST`, `MOODLE_UM_MCP_PORT`,
  `MOODLE_UM_MCP_PATH` settings.

## 0.3.0 — 2026-11-10

- **Quiz solve/submit:** `moodle_quiz_solve` maps answers by question number,
  choice label/value or raw input name, saves a page; `moodle_quiz_submit`
  finishes with explicit confirmation.
- CLI `quiz-solve` / `quiz-submit`.
- Save/submit tested against Moodle-shaped forms and a mocked
  `processattempt.php`; 17 offline tests.
- README documents the read → solve → submit workflow and limits.

## 0.2.0 — 2026-11-10

- **Quiz attempt reader:** start/resume an attempt and return structured
  questions, choices, select options, text fields and input names.
- Parse finished attempt review pages, including correct-answer markers.
- MCP tools `moodle_quiz_start` / `moodle_quiz_attempt`; CLI `quiz-start` /
  `quiz-attempt`.
- Offline quiz fixtures and a mocked start-attempt integration test.
- README now puts the one-time ENT sign-in at the top.

## 0.1.0 — 2026-11-10

Initial public release.

- ENT/CAS login through Playwright, saved session, silent renewal attempt.
- Courses, sections, activities, resources and file downloads.
- Assignments: list, detail, file/online-text submission, removal.
- Grades, calendar/upcoming, generic page reading.
- Generic headless-browser action tool (`click`, `fill`, `select`, `check`,
  `set_file`, `goto`, …).
- CLI and stdio MCP server.
- Session keepalive command + systemd timer.
- DeepSeek Harness bundle.
- Offline unit tests and CI.

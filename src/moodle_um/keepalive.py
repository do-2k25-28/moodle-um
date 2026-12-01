"""Keep the Moodle session alive with a lightweight periodic ping.

Moodle's session timeout is two hours of inactivity. A request every few
minutes slides the expiry forward, so the saved session does not die
overnight. If the session has already expired, the normal bootstrap path
still tries a silent CAS renewal; if that fails, the user has to log in again.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime

from .client import connect
from .config import APP_DIR, DEFAULT_HOME, Home, ensure_app_dir

logger = logging.getLogger("moodle_um.keepalive")


def _log(message: str) -> None:
    ensure_app_dir()
    stamp = datetime.now().astimezone().isoformat(timespec="seconds")
    line = f"{stamp} {message}"
    print(line, flush=True)
    log_path = APP_DIR / "keepalive.log"
    try:
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        log_path.chmod(0o600)
    except OSError:
        pass


async def ping_once(home: Home | None = None) -> dict:
    """Perform one authenticated request so Moodle refreshes the session."""
    try:
        client = await connect(home=home)
        try:
            result = {
                "ok": True,
                "user_id": client.user_id,
                "user_name": client.user_name,
                "site": client.site,
            }
        finally:
            await client.close()
        _log(f"ok user={result['user_id']} ({result.get('user_name') or 'unknown'})")
        return result
    except Exception as exc:
        _log(f"ERROR {type(exc).__name__}: {exc}")
        raise


def _oauth_user_id(home: Home) -> int | None:
    name = home.path.name
    if home.path.parent.name == "users" and name.startswith("m") and name[1:].isdigit():
        return int(name[1:])
    return None


def session_homes() -> list[Home]:
    """Default local session plus every signed-in OAuth user's session.

    Legacy token-hash directories are ignored, as are users whose session is
    known to be dead (they must reconnect from Claude).
    """
    from .oauth_store import get_store

    homes = [DEFAULT_HOME] if DEFAULT_HOME.state_file.exists() else []
    base = APP_DIR / "users"
    if base.exists():
        store = get_store()
        for child in sorted(base.iterdir()):
            home = Home(child)
            user_id = _oauth_user_id(home)
            if user_id is None or not home.state_file.exists():
                continue
            user = store.get_user(user_id)
            if user is not None and user["needs_login"]:
                continue
            homes.append(home)
    return homes


async def ping_all() -> list[dict]:
    from .auth import AuthError
    from .oauth_store import get_store

    results = []
    for home in session_homes():
        try:
            results.append(await ping_once(home))
        except AuthError:
            user_id = _oauth_user_id(home)
            if user_id is not None:
                store = get_store()
                store.set_needs_login(user_id, True)
                store.revoke_user(user_id)
            results.append({"ok": False, "home": str(home.path)})
        except Exception:
            results.append({"ok": False, "home": str(home.path)})
    return results


async def run_forever(interval: int = 600, all_users: bool = False) -> None:
    """Ping forever; intended for a foreground service or a terminal."""
    _log(f"keepalive started (interval={interval}s, all_users={all_users})")
    while True:
        try:
            if all_users:
                await ping_all()
            else:
                await ping_once()
        except Exception:
            # ping_once already logged the failure; keep the loop alive.
            pass
        try:
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            _log("keepalive stopped")
            raise

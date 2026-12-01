"""SQLite storage for the OAuth server: clients, pending requests, codes,
tokens and the people who signed in.

Every secret (token, refresh token, authorization code) is stored only as a
SHA-256 hash, so a copy of the database does not grant access.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Literal

TokenKind = Literal["access", "refresh"]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (
    client_id TEXT PRIMARY KEY,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pending (
    req_id TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    params TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS codes (
    code_hash TEXT PRIMARY KEY,
    data TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tokens (
    token_hash TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    client_id TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    scopes TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS tokens_user ON tokens(user_id);
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    ent_username TEXT NOT NULL,
    display_name TEXT,
    needs_login INTEGER NOT NULL DEFAULT 0
);
"""


def hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


class Store:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
            os.close(fd)
        try:
            self.path.chmod(0o600)
        except OSError:
            pass
        with closing(self._conn()) as conn, conn:
            conn.executescript(_SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def _exec(self, sql: str, args: tuple = ()) -> _Result:
        with closing(self._conn()) as conn, conn:
            cur = conn.execute(sql, args)
            rows = cur.fetchall()
            count = cur.rowcount
        return _Result(rows, count)

    # clients -------------------------------------------------------------
    def save_client(self, client_id: str, data: dict) -> None:
        self._exec(
            "INSERT OR REPLACE INTO clients VALUES (?, ?)",
            (client_id, json.dumps(data)),
        )

    def get_client(self, client_id: str) -> dict | None:
        rows = self._exec("SELECT data FROM clients WHERE client_id=?", (client_id,)).rows
        return json.loads(rows[0]["data"]) if rows else None

    # pending authorization requests --------------------------------------
    def save_pending(self, req_id: str, client_id: str, params: dict, expires_at: float) -> None:
        self._exec(
            "INSERT OR REPLACE INTO pending VALUES (?, ?, ?, ?)",
            (req_id, client_id, json.dumps(params), expires_at),
        )

    def peek_pending(self, req_id: str) -> tuple[str, dict] | None:
        rows = self._exec(
            "SELECT client_id, params, expires_at FROM pending WHERE req_id=?", (req_id,)
        ).rows
        if not rows or rows[0]["expires_at"] < time.time():
            return None
        return rows[0]["client_id"], json.loads(rows[0]["params"])

    def pop_pending(self, req_id: str) -> tuple[str, dict] | None:
        found = self.peek_pending(req_id)
        self._exec("DELETE FROM pending WHERE req_id=?", (req_id,))
        return found

    # authorization codes -------------------------------------------------
    def save_code(self, code: str, data: dict, expires_at: float) -> None:
        self._exec(
            "INSERT OR REPLACE INTO codes VALUES (?, ?, ?)",
            (hash_secret(code), json.dumps(data), expires_at),
        )

    def load_code(self, code: str) -> dict | None:
        rows = self._exec(
            "SELECT data, expires_at FROM codes WHERE code_hash=?", (hash_secret(code),)
        ).rows
        if not rows or rows[0]["expires_at"] < time.time():
            return None
        return json.loads(rows[0]["data"])

    def delete_code(self, code: str) -> None:
        self._exec("DELETE FROM codes WHERE code_hash=?", (hash_secret(code),))

    # tokens --------------------------------------------------------------
    def save_token(
        self,
        token: str,
        kind: TokenKind,
        client_id: str,
        user_id: int,
        scopes: list[str],
        expires_at: int,
    ) -> None:
        self._exec(
            "INSERT OR REPLACE INTO tokens VALUES (?, ?, ?, ?, ?, ?)",
            (hash_secret(token), kind, client_id, user_id, json.dumps(scopes), expires_at),
        )

    def load_token(self, token: str, kind: TokenKind) -> dict | None:
        rows = self._exec(
            "SELECT * FROM tokens WHERE token_hash=? AND kind=?", (hash_secret(token), kind)
        ).rows
        if not rows or rows[0]["expires_at"] < time.time():
            return None
        row = rows[0]
        return {
            "client_id": row["client_id"],
            "user_id": row["user_id"],
            "scopes": json.loads(row["scopes"]),
            "expires_at": row["expires_at"],
        }

    def delete_token(self, token: str) -> None:
        self._exec("DELETE FROM tokens WHERE token_hash=?", (hash_secret(token),))

    def revoke_user(self, user_id: int) -> int:
        return self._exec("DELETE FROM tokens WHERE user_id=?", (user_id,)).count

    # users ---------------------------------------------------------------
    def upsert_user(self, user_id: int, ent_username: str, display_name: str) -> None:
        self._exec(
            "INSERT INTO users (user_id, ent_username, display_name, needs_login) "
            "VALUES (?, ?, ?, 0) ON CONFLICT(user_id) DO UPDATE SET "
            "ent_username=excluded.ent_username, display_name=excluded.display_name, "
            "needs_login=0",
            (user_id, ent_username.strip().lower(), display_name),
        )

    @staticmethod
    def _user(row) -> dict:
        return {
            "user_id": row["user_id"],
            "ent_username": row["ent_username"],
            "display_name": row["display_name"],
            "needs_login": bool(row["needs_login"]),
        }

    def get_user(self, user_id: int) -> dict | None:
        rows = self._exec("SELECT * FROM users WHERE user_id=?", (user_id,)).rows
        return self._user(rows[0]) if rows else None

    def user_by_ent(self, ent_username: str) -> dict | None:
        rows = self._exec(
            "SELECT * FROM users WHERE ent_username=?", (ent_username.strip().lower(),)
        ).rows
        return self._user(rows[0]) if rows else None

    def set_needs_login(self, user_id: int, value: bool) -> None:
        self._exec("UPDATE users SET needs_login=? WHERE user_id=?", (int(value), user_id))

    def list_users(self) -> list[dict]:
        return [self._user(r) for r in self._exec("SELECT * FROM users ORDER BY user_id").rows]

    def delete_user(self, user_id: int) -> None:
        self._exec("DELETE FROM users WHERE user_id=?", (user_id,))


class _Result:
    def __init__(self, rows, count) -> None:
        self.rows = rows
        self.count = count


_store: Store | None = None


def get_store() -> Store:
    global _store
    if _store is None:
        from . import config

        _store = Store(config.APP_DIR / "oauth.sqlite3")
    return _store

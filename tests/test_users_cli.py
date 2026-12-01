import asyncio
import time

import pytest
from typer.testing import CliRunner

from moodle_um import auth, config, keepalive, oauth_store
from moodle_um.cli import app

runner = CliRunner()


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    monkeypatch.setattr(keepalive, "APP_DIR", tmp_path)
    monkeypatch.setattr(keepalive, "DEFAULT_HOME", config.Home(tmp_path))
    monkeypatch.setattr(oauth_store, "_store", None)
    return oauth_store.get_store()


def make_home(user_id):
    home = config.moodle_user_home(user_id)
    home.path.mkdir(parents=True)
    home.state_file.write_text("{}")
    return home


def test_users_add_then_list(env):
    assert runner.invoke(app, ["users", "add", "Alice"]).exit_code == 0
    env.upsert_user(42, "alice", "Alice A")
    make_home(42)
    result = runner.invoke(app, ["users", "list"])
    assert result.exit_code == 0
    assert "alice" in result.output and "Alice A" in result.output
    assert config.load_allowlist() == {"alice"}


def test_users_list_shows_allowlisted_without_signin(env):
    runner.invoke(app, ["users", "add", "bob"])
    result = runner.invoke(app, ["users", "list"])
    assert "bob" in result.output


def test_users_remove_revokes_and_deletes_home(env):
    runner.invoke(app, ["users", "add", "alice"])
    env.upsert_user(42, "alice", "Alice A")
    env.save_token("t", "refresh", "c", 42, [], int(time.time()) + 60)
    home = make_home(42)
    result = runner.invoke(app, ["users", "remove", "ALICE"])
    assert result.exit_code == 0
    assert config.load_allowlist() == set()
    assert env.load_token("t", "refresh") is None
    assert not home.path.exists()
    assert env.get_user(42) is None


def test_session_homes_skips_legacy_and_needs_login(env, tmp_path):
    legacy = config.user_home("a" * 64)
    legacy.path.mkdir(parents=True)
    legacy.state_file.write_text("{}")
    env.upsert_user(1, "a", "A")
    env.upsert_user(2, "b", "B")
    make_home(1)
    make_home(2)
    env.set_needs_login(2, True)
    homes = [h.path.name for h in keepalive.session_homes()]
    assert homes == ["m1"]


def test_keepalive_auth_error_marks_needs_login(env, monkeypatch):
    env.upsert_user(5, "e", "E")
    env.save_token("t", "access", "c", 5, [], int(time.time()) + 60)
    make_home(5)

    async def fail(home=None):
        raise auth.AuthError("expired")

    monkeypatch.setattr(keepalive, "connect", fail)
    results = asyncio.run(keepalive.ping_all())
    assert results == [{"ok": False, "home": str(config.moodle_user_home(5).path)}]
    assert env.get_user(5)["needs_login"] is True
    assert env.load_token("t", "access") is None

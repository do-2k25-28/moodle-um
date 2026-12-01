import stat
import time

from moodle_um import config
from moodle_um.oauth_store import Store, hash_secret


def make_store(tmp_path):
    return Store(tmp_path / "oauth.sqlite3")


def test_token_stored_hashed(tmp_path):
    store = make_store(tmp_path)
    store.save_token("raw-secret-token", "access", "client1", 42, ["moodle"], int(time.time()) + 60)
    raw = (tmp_path / "oauth.sqlite3").read_bytes()
    assert b"raw-secret-token" not in raw
    assert hash_secret("raw-secret-token").encode() in raw
    row = store.load_token("raw-secret-token", "access")
    assert row["user_id"] == 42
    assert row["client_id"] == "client1"
    assert row["scopes"] == ["moodle"]
    assert store.load_token("raw-secret-token", "refresh") is None


def test_expired_token_returns_none(tmp_path):
    store = make_store(tmp_path)
    store.save_token("t", "access", "c", 1, [], int(time.time()) - 1)
    assert store.load_token("t", "access") is None


def test_pending_is_single_use(tmp_path):
    store = make_store(tmp_path)
    store.save_pending("req1", "c", {"state": "s"}, time.time() + 60)
    assert store.peek_pending("req1") == ("c", {"state": "s"})
    assert store.pop_pending("req1") == ("c", {"state": "s"})
    assert store.pop_pending("req1") is None


def test_expired_pending_returns_none(tmp_path):
    store = make_store(tmp_path)
    store.save_pending("req1", "c", {}, time.time() - 1)
    assert store.pop_pending("req1") is None


def test_code_roundtrip_and_delete(tmp_path):
    store = make_store(tmp_path)
    store.save_code("code1", {"user_id": 3}, time.time() + 60)
    assert store.load_code("code1") == {"user_id": 3}
    store.delete_code("code1")
    assert store.load_code("code1") is None


def test_revoke_user_removes_access_and_refresh(tmp_path):
    store = make_store(tmp_path)
    exp = int(time.time()) + 60
    store.save_token("a", "access", "c", 7, [], exp)
    store.save_token("r", "refresh", "c", 7, [], exp)
    store.save_token("other", "access", "c", 8, [], exp)
    assert store.revoke_user(7) == 2
    assert store.load_token("a", "access") is None
    assert store.load_token("other", "access") is not None


def test_users_crud(tmp_path):
    store = make_store(tmp_path)
    store.upsert_user(5, "Alice", "Alice A")
    assert store.get_user(5)["ent_username"] == "alice"
    assert store.user_by_ent("ALICE")["user_id"] == 5
    assert store.get_user(5)["needs_login"] is False
    store.set_needs_login(5, True)
    assert store.get_user(5)["needs_login"] is True
    store.upsert_user(5, "alice", "Alice A")
    assert store.get_user(5)["needs_login"] is False
    assert [u["user_id"] for u in store.list_users()] == [5]


def test_db_file_mode_0600(tmp_path):
    make_store(tmp_path).save_client("c", {"x": 1})
    mode = stat.S_IMODE((tmp_path / "oauth.sqlite3").stat().st_mode)
    assert mode == 0o600


def test_client_roundtrip(tmp_path):
    store = make_store(tmp_path)
    store.save_client("c", {"client_id": "c", "redirect_uris": ["https://claude.ai/cb"]})
    assert store.get_client("c")["redirect_uris"] == ["https://claude.ai/cb"]
    assert store.get_client("missing") is None


def test_allowlist_lowercases_and_ignores_comments(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    config.allowlist_file().write_text("Alice\n# x\n\n bob \n")
    assert config.load_allowlist() == {"alice", "bob"}
    config.save_allowlist({"carol"})
    assert config.load_allowlist() == {"carol"}


def test_missing_allowlist_is_empty(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    assert config.load_allowlist() == set()


def test_moodle_user_home_layout(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    assert config.moodle_user_home(42).path == tmp_path / "users" / "m42"

import asyncio
import stat

from moodle_um import config, ent_login


class FakePage:
    url = "https://cas.umontpellier.fr/cas/login?service=x"

    async def content(self):
        return (
            '<html><body><form><input name="username" value="ghadi">'
            '<input type="password" name="password" value="s3cret">'
            '<input type="hidden" name="execution" value="EXEC-TOKEN">'
            '<textarea name="t">typed</textarea>'
            '<button data-method="webauthn">Passkey</button></form></body></html>'
        )

    async def title(self):
        return "Authentification"


def test_sanitize_capture_strips_typed_values():
    out = ent_login.sanitize_capture(asyncio.run(FakePage().content()))
    assert "s3cret" not in out and "EXEC-TOKEN" not in out and "typed" not in out
    assert 'value="ghadi"' not in out
    assert 'data-method="webauthn"' in out


def test_info_writes_capture_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    monkeypatch.setenv("MOODLE_UM_LOGIN_CAPTURE", "1")
    attempt = ent_login.LoginAttempt()
    attempt._page = FakePage()
    asyncio.run(attempt._info())
    files = list((tmp_path / "login-captures").glob("*.html"))
    assert len(files) == 1
    text = files[0].read_text()
    assert "s3cret" not in text
    assert "cas.umontpellier.fr/cas/login" in text
    assert stat.S_IMODE(files[0].stat().st_mode) == 0o600


def test_no_capture_by_default(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "APP_DIR", tmp_path)
    monkeypatch.delenv("MOODLE_UM_LOGIN_CAPTURE", raising=False)
    attempt = ent_login.LoginAttempt()
    attempt._page = FakePage()
    asyncio.run(attempt._info())
    assert not (tmp_path / "login-captures").exists()

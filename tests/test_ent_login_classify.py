from pathlib import Path

from moodle_um.ent_login import classify

FIX = Path(__file__).parent / "fixtures" / "cas"
CAS = "https://cas.umontpellier.fr/pre-otp/login?service=x"


def page(name):
    return (FIX / name).read_text(encoding="utf-8")


def test_real_password_page():
    assert classify(CAS, page("password.html"), 0).state == "password"


def test_bad_credentials():
    info = classify(CAS, page("bad_credentials.html"), 0)
    assert info.state == "bad_credentials"


def test_mfa_choice():
    assert classify(CAS, page("otp_choice.html"), 0).state == "mfa_choice"


def test_choice_lists_methods_with_kinds():
    methods = classify(CAS, page("otp_choice.html"), 0).methods
    assert [(m["id"], m["kind"]) for m in methods] == [
        ("push", "push"),
        ("totp", "code"),
        ("webauthn", "webauthn"),
    ]
    assert "Esup Auth" in methods[0]["label"]


def test_mfa_code():
    assert classify(CAS, page("otp_code.html"), 0).state == "mfa_code"


def test_mfa_push():
    assert classify(CAS, page("otp_push.html"), 0).state == "mfa_push"


def test_unknown_page():
    assert classify(CAS, "<html><body>Maintenance</body></html>", 0).state == "unknown"


def test_logged_in_wins_over_html():
    info = classify("https://moodle.umontpellier.fr/my/", page("password.html"), 1234)
    assert info.state == "logged_in"


def test_guest_user_id_is_not_logged_in():
    assert classify(CAS, page("password.html"), 1).state == "password"


REAL_OTP = "https://cas.umontpellier.fr/cas/login-HASH?service=x"


def test_real_passkey_only_page_is_unsupported():
    info = classify(REAL_OTP, page("real_otp_webauthn_default.html"), 0)
    assert info.state == "mfa_unsupported"
    assert [m["kind"] for m in info.methods] == ["webauthn"]


def test_hidden_code_input_is_not_a_code_page():
    html = (
        '<ul id="methodChoices"><li><a><span>Authenticate by security key</span></a></li>'
        '<li><a><span>Push notification on the Esup Auth app</span></a></li></ul>'
        '<div class="d-none"><input name="token" autocomplete="one-time-code"></div>'
    )
    info = classify(REAL_OTP, html, 0)
    assert info.state == "mfa_choice"
    assert [m["kind"] for m in info.methods] == ["webauthn", "push"]
    assert info.methods[1]["id"] == "Push notification on the Esup Auth app"


def test_visible_code_input_still_code_page():
    html = '<ul id="methodChoices"></ul><input name="token" autocomplete="one-time-code">'
    assert classify(REAL_OTP, html, 0).state == "mfa_code"

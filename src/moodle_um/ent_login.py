"""Server-side ENT (CAS + esup-otp MFA) login, driven by a headless browser.

``classify`` turns whatever page the browser is on into a small state the web
login flow can render.  All CSS selectors live in ``SELECTORS`` so they can be
adjusted against real captures without touching the logic.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from bs4 import BeautifulSoup

LoginState = Literal[
    "password",
    "bad_credentials",
    "mfa_choice",
    "mfa_code",
    "mfa_push",
    "logged_in",
    "unknown",
]

SELECTORS: dict[str, str] = {
    "username": "input[name=username]",
    "password": "input[name=password]",
    "submit": "button[name=submitBtn], button[type=submit], input[type=submit]",
    "remember": "input[name=rememberMe], input#rememberMe, input[name=publicWorkstation]",
    "error": "#loginErrorsPanel, .banner-danger, .alert-danger, #msg.errors, .errors",
    "method": "[data-method]",
    "code_input": (
        "input[name=token], input[autocomplete=one-time-code], input[name=otp], "
        "input[name=code]"
    ),
    "code_submit": "button[type=submit], input[type=submit]",
    "push_wait": "#push-wait, .push-wait, [data-state=push-wait]",
}

PUSH_TEXT = re.compile(
    r"(notification|push).{0,80}(t[ée]l[ée]phone|phone|application|app)", re.IGNORECASE | re.DOTALL
)
WEBAUTHN = re.compile(r"webauthn|passkey|u2f|cl[ée] de s[ée]curit[ée]|security key", re.IGNORECASE)


@dataclass
class PageInfo:
    state: LoginState
    methods: list[dict] = field(default_factory=list)
    message: str | None = None


def _method_kind(method_id: str, label: str) -> str:
    text = f"{method_id} {label}"
    if WEBAUTHN.search(text):
        return "webauthn"
    if re.search(r"push|esup.?auth|notification", text, re.IGNORECASE):
        return "push"
    return "code"


def classify(url: str, html: str, moodle_user_id: int) -> PageInfo:
    if moodle_user_id > 1:
        return PageInfo("logged_in")

    soup = BeautifulSoup(html or "", "lxml")
    if soup.select_one(SELECTORS["password"]):
        error = soup.select_one(SELECTORS["error"])
        if error and error.get_text(strip=True):
            return PageInfo("bad_credentials", message=error.get_text(" ", strip=True))
        return PageInfo("password")

    if soup.select_one(SELECTORS["code_input"]):
        return PageInfo("mfa_code")

    if soup.select_one(SELECTORS["push_wait"]):
        return PageInfo("mfa_push")

    methods = []
    for el in soup.select(SELECTORS["method"]):
        method_id = el.get("data-method") or el.get("id") or ""
        label = el.get_text(" ", strip=True)
        if method_id:
            methods.append(
                {"id": method_id, "label": label, "kind": _method_kind(method_id, label)}
            )
    if methods:
        return PageInfo("mfa_choice", methods=methods)

    body = soup.get_text(" ", strip=True)
    if PUSH_TEXT.search(body):
        return PageInfo("mfa_push")
    return PageInfo("unknown")

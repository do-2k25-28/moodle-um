"""Quiz attempt reading: start/resume an attempt and expose its questions.

The parser works on the same HTML the Moodle web UI renders. It targets the
stable pieces of that markup (``div.que``, ``.qtext``, ``input``/``select``
names, ``data-region="answer-label"``) rather than a specific theme.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from httpx import Response

from .client import MoodleClient, MoodleError
from .parsers import clean_text, html_to_text, soup_of, soup_text

QUESTION_TYPES = {
    "multichoice",
    "truefalse",
    "shortanswer",
    "numerical",
    "match",
    "essay",
    "gapselect",
    "dragdrop",
    "ddwtos",
    "calculated",
    "calculatedsimple",
    "calculatedmulti",
    "ordering",
    "randomsamatch",
    "description",
}


def _question_type(question) -> str:
    classes = set(question.get("class", []))
    for name in QUESTION_TYPES:
        if name in classes:
            return name
    return "unknown"


def _question_slot(question) -> int | None:
    match = re.search(r"question-\d+-(\d+)", question.get("id", ""))
    if match:
        return int(match.group(1))
    number = question.select_one(".info .qno")
    if number:
        digits = re.sub(r"\D", "", number.get_text(" ", strip=True))
        if digits:
            return int(digits)
    return None


def _choice_label(soup: BeautifulSoup, control) -> str:
    labelledby = control.get("aria-labelledby")
    if labelledby:
        node = soup.find(id=labelledby)
        if node is not None:
            return clean_text(node.get_text(" ", strip=True))
    control_id = control.get("id")
    if control_id:
        label = soup.find("label", attrs={"for": control_id})
        if label is not None:
            return clean_text(label.get_text(" ", strip=True))
    parent = control.find_parent(class_=re.compile(r"(^|\s)r\d+(\s|$)"))
    if parent is not None:
        # Drop the input itself from the label text.
        clone = BeautifulSoup(str(parent), "lxml")
        for inp in clone.select("input"):
            inp.decompose()
        return clean_text(clone.get_text(" ", strip=True))
    return ""


def _is_correct(control) -> bool:
    parent = control.find_parent(class_=re.compile(r"(^|\s)r\d+(\s|$)"))
    return parent is not None and "correct" in (parent.get("class") or [])


def _parse_question(soup: BeautifulSoup, question) -> dict[str, Any]:
    slot = _question_slot(question)
    qtype = _question_type(question)
    display_number = soup_text(question.select_one(".info .qno"))
    number: str | int | None = display_number or slot
    if re.fullmatch(r"0|[1-9][0-9]*", display_number):
        number = int(display_number)
    qtext_node = question.select_one(".qtext") or question.select_one(
        ".formulation"
    )
    text = html_to_text(str(qtext_node), "") if qtext_node else ""
    if not text:
        text = soup_text(qtext_node)

    state = soup_text(question.select_one(".info .state"))
    grade = soup_text(question.select_one(".info .grade"))

    choices = []
    for control in question.select("input[type=radio], input[type=checkbox]"):
        name = control.get("name") or ""
        if not name or "flagged" in name:
            continue
        choices.append(
            {
                "name": name,
                "value": control.get("value") or "",
                "label": _choice_label(soup, control),
                "selected": control.has_attr("checked"),
                "correct": _is_correct(control),
                "kind": "choice",
            }
        )

    text_inputs = []
    for control in question.select("input[type=text], input[type=number], textarea"):
        name = control.get("name") or ""
        if not name or "flagged" in name:
            continue
        text_inputs.append(
            {
                "name": name,
                "kind": "text" if control.name == "input" else "textarea",
                "value": control.get("value") or control.get_text() or "",
                "label": _choice_label(soup, control),
            }
        )

    selects = []
    for select in question.select("select"):
        name = select.get("name") or ""
        if not name or "flagged" in name:
            continue
        options = []
        for option in select.select("option"):
            options.append(
                {
                    "value": option.get("value") or "",
                    "label": clean_text(option.get_text(" ", strip=True)),
                    "selected": option.has_attr("selected"),
                }
            )
        selects.append({"name": name, "kind": "select", "options": options})

    return {
        "slot": slot,
        "number": number,
        "type": qtype,
        "text": text,
        "state": state,
        "grade": grade,
        "choices": choices,
        "text_inputs": text_inputs,
        "selects": selects,
        "raw_answer_names": sorted(
            {c["name"] for c in choices}
            | {c["name"] for c in text_inputs}
            | {c["name"] for c in selects}
        ),
    }


def quiz_view_navigation(soup: BeautifulSoup) -> str:
    """Read an explicit navigation setting from the quiz view, if exposed."""
    modes = {body.get("data-navmethod") for body in soup.select("body[data-navmethod]")}
    modes.update(
        setting.get("value")
        for setting in soup.select(
            'form[action*="/course/modedit.php"] select[name="navmethod"] option[selected]'
        )
    )
    if modes == {"free"}:
        return "free"
    if modes == {"sequential"}:
        return "sequential"
    return "unknown"


def _attempt_navigation(soup: BeautifulSoup) -> str:
    if soup.select_one("#mod_quiz_navblock .qnbutton.sequential"):
        return "sequential"
    if soup.select_one("#mod_quiz_navblock .qnbutton.free, #mod_quiz-prev-nav"):
        return "free"
    return quiz_view_navigation(soup)


def parse_attempt_page(
    html: str, base_url: str = "", attemptid: int | None = None
) -> dict[str, Any]:
    """Parse a Moodle quiz attempt/review page into questions and controls."""
    soup = soup_of(html)
    questions = [_parse_question(soup, q) for q in soup.select("div.que")]

    if attemptid is None:
        hidden = soup.select_one("input[name='attempt']")
        if hidden and (hidden.get("value") or "").isdigit():
            attemptid = int(hidden["value"])
    thispage = soup.select_one("input[name='thispage']")
    page = int(thispage["value"]) if thispage and thispage.get("value", "").isdigit() else 0

    nextpage = soup.select_one("input[name='nextpage']")
    next_value = nextpage.get("value", "") if nextpage else ""

    timeleft = soup_text(
        soup.select_one("#quiz-timer, .quiz-timer, [data-region='quiz-timer']")
    )
    if not timeleft:
        timer = soup.select_one(".timeleft")
        timeleft = soup_text(timer)

    return {
        "attemptid": attemptid,
        "page": page,
        "navigation": _attempt_navigation(soup),
        "next_page": int(next_value) if next_value.isdecimal() else None,
        "last_page": next_value == "-1",
        "timeleft": timeleft,
        "question_count": len(questions),
        "questions": questions,
        "text": html_to_text(html, base_url)[:8000],
    }


def _form_fields(form) -> dict[str, str]:
    fields: dict[str, str] = {}
    for control in form.select("input[name]"):
        name = control.get("name")
        if not name:
            continue
        if (control.get("type") or "").lower() in ("submit", "button", "reset"):
            continue
        fields[name] = control.get("value") or ""
    return fields


def _started_attempt(html: str, url: str, navigation: str) -> dict[str, Any]:
    result = parse_attempt_page(html, url)
    if result["navigation"] == "unknown":
        result["navigation"] = navigation
    return {"started": True, **result}


async def start_quiz(
    client: MoodleClient, cmid: int, *, require_free_navigation: bool = False
) -> dict[str, Any]:
    """Start or resume a quiz attempt, then return its questions."""
    html, final = await client.get_text(f"/mod/quiz/view.php?id={cmid}")
    soup = soup_of(html)

    navigation = quiz_view_navigation(soup)
    if require_free_navigation and navigation != "free":
        return {
            "started": False,
            "navigation": navigation,
            "reason": "Free navigation could not be verified from the quiz view.",
        }

    # An attempt is already in progress: follow the "Continue" link.
    existing = soup.select_one('a[href*="attempt.php?attempt="]')
    if existing is not None:
        url = urljoin(final, existing["href"])
        attempt_html, attempt_url = await client.get_text(url)
        return _started_attempt(attempt_html, attempt_url, navigation)

    form = None
    for candidate in soup.select("form"):
        if "startattempt.php" in (candidate.get("action") or ""):
            form = candidate
            break

    if form is None:
        link = soup.select_one('a[href*="startattempt.php"]')
        if link is not None:
            url = urljoin(final, link["href"])
            attempt_html, attempt_url = await client.get_text(url)
            if "/mod/quiz/attempt.php" in attempt_url:
                return _started_attempt(attempt_html, attempt_url, navigation)
            return {
                "started": False,
                "preflight": True,
                "navigation": navigation,
                "url": attempt_url,
                "text": html_to_text(attempt_html, attempt_url),
            }
        raise MoodleError(
            "Moodle did not offer a start-attempt form. The quiz may be closed, "
            "already finished, or restricted (password/SEB)."
        )

    action = urljoin(final, form["action"])
    fields = _form_fields(form)
    response_html, response_url = await client.post_form(action, fields)
    if "/mod/quiz/attempt.php" in response_url or soup_of(response_html).select(
        "div.que"
    ):
        return _started_attempt(response_html, response_url, navigation)

    # A preflight form (password, honour statement, SEB check, …).
    return {
        "started": False,
        "preflight": True,
        "navigation": navigation,
        "url": response_url,
        "text": html_to_text(response_html, response_url),
        "forms": [
            {
                "action": urljoin(response_url, f.get("action") or ""),
                "fields": _form_fields(f),
            }
            for f in soup_of(response_html).select("form")
        ],
    }


def _attempt_result(html: str, url: str, attemptid: int) -> dict[str, Any]:
    result = parse_attempt_page(html, url, attemptid)
    if "/mod/quiz/review.php" in url:
        result.update({"finished": True, "review_url": url})
        result.pop("text", None)
    else:
        result["finished"] = False
        if "/mod/quiz/summary.php" in url:
            result["summary_url"] = url
    return result


def _attempt_path(attemptid: int, page: int | None) -> str:
    url = f"/mod/quiz/attempt.php?attempt={attemptid}"
    return url if page is None else f"{url}&page={page}"


def _completed_attempt(response: Response, attemptid: int) -> dict[str, Any] | None:
    for hop in [response, *response.history]:
        url = hop.url
        if (
            url.path.endswith("/mod/quiz/review.php")
            and url.params.get("attempt") == str(attemptid)
        ):
            if hop is response:
                return _attempt_result(response.text, str(url), attemptid)
            return {"attemptid": attemptid, "finished": True, "review_url": str(url)}
    return None


async def _read_attempt(
    client: MoodleClient, attemptid: int, page: int | None
) -> tuple[str, str, dict[str, Any]]:
    # GET attempt.php can itself advance a sequential attempt. Inspect the
    # summary's Return to attempt form before opening any question page.
    summary = await client.get_text_response(f"/mod/quiz/summary.php?attempt={attemptid}")
    completed = _completed_attempt(summary, attemptid)
    if completed is not None:
        if not page or summary.url.path.endswith("/mod/quiz/view.php"):
            return summary.text, str(summary.url), completed
        html, final = await client.get_text(_attempt_path(attemptid, page))
        return html, final, _attempt_result(html, final, attemptid)

    soup = soup_of(summary.text)
    current_page = None
    for form in soup.select("form[action]"):
        if not urlsplit(form["action"]).path.endswith("/mod/quiz/attempt.php"):
            continue
        fields = _form_fields(form)
        if fields.get("attempt") == str(attemptid) and fields.get("page", "0").isdecimal():
            current_page = int(fields.get("page", "0"))
            break
    if current_page is None:
        if soup.select_one("form#frm-finishattempt"):
            final = str(summary.url)
            return summary.text, final, _attempt_result(summary.text, final, attemptid)
        raise MoodleError("Moodle did not show the current page for this attempt.")

    navigation = _attempt_navigation(soup)
    if page is not None and page != current_page and navigation != "free":
        raise MoodleError(
            f"Moodle is on page {current_page}. Save that page with advance=true "
            "before opening a later page."
        )
    selected_page = current_page if page is None else page
    html, final = await client.get_text(_attempt_path(attemptid, selected_page))
    result = _attempt_result(html, final, attemptid)
    if result["navigation"] == "unknown":
        result["navigation"] = navigation
    return html, final, result


async def get_attempt(
    client: MoodleClient, attemptid: int, page: int | None = None
) -> dict[str, Any]:
    """Read the current page, or a specific page if navigation allows."""
    _, _, result = await _read_attempt(client, attemptid, page)
    return result


def _attempt_form(soup: BeautifulSoup):
    form = soup.select_one("form#responseform")
    if form is not None:
        return form
    for candidate in soup.select("form"):
        if candidate.select_one("input[name='attempt']"):
            return candidate
    return None


def _attempt_fields(form) -> dict[str, str]:
    """Current values of a quiz response form, suitable for re-posting."""
    fields: dict[str, str] = {}
    for control in form.select("input[name]"):
        name = control.get("name")
        if not name:
            continue
        kind = (control.get("type") or "text").lower()
        if kind in ("submit", "button", "reset", "file"):
            continue
        if kind in ("radio", "checkbox"):
            if control.has_attr("checked"):
                fields[name] = control.get("value") or "1"
            continue
        fields[name] = control.get("value") or ""
    for area in form.select("textarea[name]"):
        fields[area["name"]] = area.get_text()
    for select in form.select("select[name]"):
        chosen = select.select_one("option[selected]")
        if chosen is not None:
            fields[select["name"]] = chosen.get("value") or ""
    return fields


def _strip_option_prefix(label: str) -> str:
    return re.sub(r"^\s*[a-z][.)]\s*", "", label, flags=re.IGNORECASE).strip()


def _match_choice(choices: list[dict], value: Any) -> dict | None:
    needle = str(value).strip().lower()
    for choice in choices:
        if str(choice.get("value", "")).strip().lower() == needle:
            return choice
    for choice in choices:
        label = str(choice.get("label", ""))
        prefix = re.match(r"^\s*([a-z])[.)]", label, re.IGNORECASE)
        if prefix and prefix.group(1).lower() == needle:
            return choice
    partial = []
    for choice in choices:
        full_label = str(choice.get("label", "")).strip().lower()
        label = _strip_option_prefix(full_label)
        if needle in (full_label, label):
            return choice
        if needle and needle in label:
            partial.append(choice)
    return partial[0] if len(partial) == 1 else None


def resolve_answers(parsed: dict, answers: dict[str, Any]) -> dict[str, str]:
    """Map ``{"1": "b"}`` style answers to raw Moodle input names.

    Keys may also be raw input names (``q42:1_answer``). Values may be a choice
    label, a choice value, a text answer, or a list of labels for
    multiple-response questions.
    """
    questions = parsed.get("questions", [])
    raw_names = {name for q in questions for name in q.get("raw_answer_names", [])}
    resolved: dict[str, str] = {}

    for key, value in answers.items():
        key = str(key)
        if key in raw_names:
            resolved[key] = "" if value is None or value is False else str(value)
            continue

        matching = [
            q for q in questions
            if q.get("type") != "description" and str(q.get("number", q.get("slot"))) == key
        ]
        if not matching:
            raise MoodleError(f"Unknown question or input: {key}")
        if len(matching) > 1:
            raise MoodleError(f"Ambiguous question number {key}. Use the raw Moodle input name.")
        question = matching[0]

        choices = question.get("choices") or []
        if choices:
            names = {choice["name"] for choice in choices}
            if len(names) == 1:
                # Radio / true-false: one value under one input name.
                choice = _match_choice(choices, value)
                if choice is None:
                    raise MoodleError(
                        f"No choice matching {value!r} for question {key}"
                    )
                resolved[choice["name"]] = choice["value"]
            else:
                # Multiple response: each selected name is 1, the rest omitted.
                wanted = value if isinstance(value, (list, tuple, set)) else [value]
                matched = []
                for item in wanted:
                    choice = _match_choice(choices, item)
                    if choice is None:
                        raise MoodleError(
                            f"No choice matching {item!r} for question {key}"
                        )
                    matched.append(choice)
                for choice in choices:
                    resolved[choice["name"]] = (
                        "1" if choice in matched else ""
                    )
            continue

        text_inputs = question.get("text_inputs") or []
        if text_inputs:
            resolved[text_inputs[0]["name"]] = str(value)
            continue

        selects = question.get("selects") or []
        if selects:
            select = selects[0]
            needle = str(value).strip().lower()
            option = next(
                (
                    opt
                    for opt in select.get("options", [])
                    if str(opt.get("value", "")).lower() == needle
                    or str(opt.get("label", "")).strip().lower() == needle
                ),
                None,
            )
            if option is None:
                raise MoodleError(
                    f"No option matching {value!r} for question {key}"
                )
            resolved[select["name"]] = option["value"]
            continue

        raise MoodleError(f"Question {key} has no answer field")

    return resolved


async def solve_attempt(
    client: MoodleClient,
    attemptid: int,
    answers: dict[str, Any],
    page: int | None = None,
    *,
    advance: bool = False,
) -> dict[str, Any]:
    """Save answers against the exact page used to resolve them."""
    html, final, parsed = await _read_attempt(client, attemptid, page)
    if parsed["finished"] or "summary_url" in parsed:
        return parsed
    if page is not None and parsed["page"] != page:
        raise MoodleError(
            f"Moodle opened page {parsed['page']} instead of page {page}. "
            "Read the current page before saving answers."
        )

    form = _attempt_form(soup_of(html))
    if form is None:
        raise MoodleError(
            "No response form found. The attempt may be closed or already submitted."
        )

    fields = _attempt_fields(form)
    for name, value in resolve_answers(parsed, answers).items():
        if value == "":
            fields.pop(name, None)
        else:
            fields[name] = value

    fields["timeup"] = "0"
    if advance:
        if not (parsed["last_page"] or parsed["next_page"] is not None):
            raise MoodleError("Moodle did not specify the next page.")
        fields["next"] = "1"

    action = urljoin(final, form.get("action") or final)
    response_html, response_url = await client.post_form(action, fields)
    result = _attempt_result(response_html, response_url, attemptid)
    if not (result["questions"] or result["finished"] or "summary_url" in result):
        raise MoodleError(
            "Moodle did not return an attempt page after saving. Check the attempt before retrying."
        )
    return result


async def submit_attempt(client: MoodleClient, attemptid: int) -> dict[str, Any]:
    """Finish the attempt using Moodle's summary form."""
    summary = await client.get_text_response(f"/mod/quiz/summary.php?attempt={attemptid}")
    completed = _completed_attempt(summary, attemptid)
    if completed is not None:
        return completed

    form = soup_of(summary.text).select_one("form#frm-finishattempt")
    if form is None:
        raise MoodleError("Moodle did not offer a finish form for this attempt.")

    fields = _form_fields(form)
    if fields.get("attempt") != str(attemptid) or fields.get("finishattempt") != "1":
        raise MoodleError("Moodle returned an unexpected finish form.")

    action = urljoin(str(summary.url), form.get("action") or "")
    response = await client.post_form_response(action, fields)
    completed = _completed_attempt(response, attemptid)
    if completed is None:
        raise MoodleError("Moodle did not confirm submission. Check the attempt before retrying.")
    return completed

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest

from moodle_um.client import MoodleClient, MoodleError
from moodle_um.quiz import (
    get_attempt,
    parse_attempt_page,
    resolve_answers,
    solve_attempt,
    start_quiz,
    submit_attempt,
)
from moodle_um.services import get_quiz

FIXTURES = Path(__file__).parent / "fixtures" / "quiz"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_parse_multichoice_question_and_choices():
    result = parse_attempt_page(
        fixture("multichoice.html"), "https://moodle.example/mod/quiz/attempt.php"
    )
    assert result["attemptid"] == 42
    assert result["timeleft"] == "00:10:00"
    assert result["question_count"] == 1

    question = result["questions"][0]
    assert question["slot"] == 1
    assert question["type"] == "multichoice"
    assert "2 + 2" in question["text"]
    assert len(question["choices"]) == 3
    assert question["choices"][0]["value"] == "0"
    assert "3" in question["choices"][0]["label"]
    assert question["choices"][1]["correct"] is True
    assert question["raw_answer_names"] == ["q100:1_answer"]


def test_parse_mixed_question_types():
    result = parse_attempt_page(fixture("mixed.html"), "https://moodle.example/")
    by_type = {q["type"]: q for q in result["questions"]}

    assert set(by_type) == {
        "truefalse",
        "shortanswer",
        "match",
        "essay",
        "gapselect",
    }
    assert [c["label"] for c in by_type["truefalse"]["choices"]] == ["True", "False"]
    assert by_type["shortanswer"]["text_inputs"][0]["name"] == "q100:3_answer"
    assert len(by_type["match"]["selects"]) == 2
    assert by_type["essay"]["text_inputs"][0]["kind"] == "textarea"
    assert [s["name"] for s in by_type["gapselect"]["selects"]] == [
        "q100:6_answer1",
        "q100:6_answer2",
    ]


def _summary_html(page=0, navigation="sequential"):
    return f"""
        <div id="mod_quiz_navblock"><span class="qnbutton {navigation}">1</span></div>
        <form action="/mod/quiz/attempt.php" method="post">
            <input type="hidden" name="attempt" value="42">
            <input type="hidden" name="page" value="{page}">
        </form>
    """


def test_start_quiz_posts_form_and_parses_attempt():
    async def run() -> dict:
        view_html = fixture("view_start.html")
        attempt_html = fixture("multichoice.html")

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/mod/quiz/view.php":
                return httpx.Response(200, text=view_html)
            if request.url.path == "/mod/quiz/startattempt.php":
                return httpx.Response(
                    303,
                    headers={"Location": "/mod/quiz/attempt.php?attempt=42&cmid=1"},
                )
            if request.url.path == "/mod/quiz/attempt.php":
                return httpx.Response(200, text=attempt_html)
            return httpx.Response(404)

        client = MoodleClient()
        client.site = "http://moodle.test"
        client.sesskey = "test-sesskey"
        client._bootstrapped = True
        client.http = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=True
        )
        try:
            return await start_quiz(client, 1)
        finally:
            await client.http.aclose()

    result = asyncio.run(run())
    assert result["attemptid"] == 42
    assert result["question_count"] == 1
    assert result["questions"][0]["type"] == "multichoice"


def _mock_client(handler) -> MoodleClient:
    client = MoodleClient()
    client.site = "http://moodle.test"
    client.sesskey = "test-sesskey"
    client._bootstrapped = True
    client.http = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    )
    return client


def test_resolve_answers_by_label_value_and_letter():
    parsed = parse_attempt_page(fixture("attempt_form.html"))
    raw = resolve_answers(
        parsed,
        {"1": "b", "2": "Paris", "3": ["A", "C"]},
    )
    assert raw["q42:1_answer"] == "1"
    assert raw["q42:2_answer"] == "Paris"
    assert raw["q42:3_choice0"] == "1"
    assert raw["q42:3_choice1"] == ""
    assert raw["q42:3_choice2"] == "1"


def test_option_letter_takes_precedence_over_a_substring_in_another_choice():
    html = fixture("attempt_form.html").replace("a. 3", "a. bridge").replace("b. 4", "b. switch")
    parsed = parse_attempt_page(html)

    assert resolve_answers(parsed, {"1": "b"}) == {"q42:1_answer": "1"}


def test_resolve_answers_accepts_custom_displayed_numbers_and_rejects_duplicates():
    html = fixture("attempt_form.html").replace('class="qno">1', 'class="qno">2a')
    parsed = parse_attempt_page(html)
    assert parsed["questions"][0]["number"] == "2a"
    assert resolve_answers(parsed, {"2a": "b"}) == {"q42:1_answer": "1"}

    duplicate = parse_attempt_page(html.replace('class="qno">2<', 'class="qno">2a<'))
    with pytest.raises(MoodleError, match="Ambiguous"):
        resolve_answers(duplicate, {"2a": "b"})


def test_save_answers_posts_selected_values():
    posts: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/summary.php"):
            return httpx.Response(200, text=_summary_html())
        if request.method == "POST":
            posts.append(parse_qs(request.content.decode()))
            return httpx.Response(
                303,
                headers={"Location": "/mod/quiz/attempt.php?attempt=42&page=1"},
            )
        return httpx.Response(200, text=fixture("attempt_form.html"))

    async def run():
        client = _mock_client(handler)
        try:
            return await solve_attempt(
                client, 42, {"q42:1_answer": "1", "q42:2_answer": "Paris"}, advance=True
            )
        finally:
            await client.http.aclose()

    result = asyncio.run(run())
    assert result["attemptid"] == 42
    assert posts, "expected a POST to processattempt.php"
    post = posts[0]
    assert post["q42:1_answer"] == ["1"]
    assert post["q42:2_answer"] == ["Paris"]
    assert post["next"] == ["1"]
    assert "finishattempt" not in post


def test_submit_sends_finishattempt_and_parses_review():
    posts: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(parse_qs(request.content.decode()))
            return httpx.Response(
                303,
                headers={"Location": "/mod/quiz/review.php?attempt=42&cmid=1"},
            )
        if request.url.path == "/mod/quiz/review.php":
            return httpx.Response(200, text=fixture("multichoice.html"))
        assert request.url.path == "/mod/quiz/summary.php"
        return httpx.Response(200, text="""
            <form id="frm-finishattempt" action="/mod/quiz/processattempt.php" method="post">
                <input type="hidden" name="attempt" value="42">
                <input type="hidden" name="sesskey" value="test-sesskey">
                <input type="hidden" name="slots" value="">
                <input type="hidden" name="finishattempt" value="1">
            </form>
        """)

    async def run():
        client = _mock_client(handler)
        try:
            return await submit_attempt(client, 42)
        finally:
            await client.http.aclose()

    result = asyncio.run(run())
    assert result["finished"] is True
    assert posts[0]["finishattempt"] == ["1"]


def test_solve_attempt_maps_user_answers():
    posts: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/summary.php"):
            return httpx.Response(200, text=_summary_html())
        if request.method == "POST":
            posts.append(parse_qs(request.content.decode()))
            return httpx.Response(
                303,
                headers={"Location": "/mod/quiz/attempt.php?attempt=42&page=1"},
            )
        return httpx.Response(200, text=fixture("attempt_form.html"))

    async def run():
        client = _mock_client(handler)
        try:
            return await solve_attempt(
                client, 42, {"1": "b", "2": "Paris", "3": ["A", "C"]}
            )
        finally:
            await client.http.aclose()

    result = asyncio.run(run())
    assert result["attemptid"] == 42
    post = posts[0]
    assert post["q42:1_answer"] == ["1"]
    assert post["q42:2_answer"] == ["Paris"]
    assert post["q42:3_choice0"] == ["1"]
    assert "q42:3_choice1" not in post
    assert post["q42:3_choice2"] == ["1"]


@asynccontextmanager
async def _quiz_client(handler):
    client = _mock_client(handler)
    try:
        yield client
    finally:
        await client.http.aclose()


@pytest.mark.parametrize(
    ("markup", "navigation"),
    [
        ("", "unknown"),
        ('<body data-navmethod="sequential"></body>', "sequential"),
        (
            (
                '<form action="/course/modedit.php"><select name="navmethod">'
                '<option selected value="free">Free</option></select></form>'
            ),
            "free",
        ),
    ],
)
def test_quiz_view_and_start_guard_use_read_only_navigation_check(markup, navigation):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/mod/quiz/view.php":
            assert request.method == "GET"
            return httpx.Response(200, text=markup + fixture("view_start.html"))
        assert navigation == "free"
        assert request.method == "POST"
        return httpx.Response(200, text=fixture("multichoice.html"))

    async def run():
        async with _quiz_client(handler) as client:
            quiz = await get_quiz(client, 1)
            start = await start_quiz(client, 1, require_free_navigation=True)
            return quiz, start

    quiz, start = asyncio.run(run())
    assert quiz["navigation"] == navigation
    if navigation == "free":
        assert start["attemptid"] == 42
        assert start["navigation"] == "free"
    else:
        assert start["started"] is False
        assert start["navigation"] == navigation


def test_sequential_save_stays_on_page_and_uses_displayed_question_number():
    html = fixture("attempt_form.html").replace("question-42-1", "question-42-10")
    html += '<div id="mod_quiz_navblock"><span class="qnbutton sequential">1</span></div>'

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/summary.php"):
            return httpx.Response(200, text=_summary_html())
        if request.method == "POST":
            post = parse_qs(request.content.decode())
            assert post["q42:1_answer"] == ["1"]
            assert "next" not in post
            assert "finishattempt" not in post
        return httpx.Response(200, text=html)

    async def run():
        async with _quiz_client(handler) as client:
            return await solve_attempt(client, 42, {"1": "b"}, page=0)

    result = asyncio.run(run())
    assert result["navigation"] == "sequential"
    assert result["page"] == 0
    assert result["next_page"] == 1


def test_save_rejects_a_page_mismatch_before_posting():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/mod/quiz/summary.php"
        return httpx.Response(200, text=_summary_html())

    async def run():
        async with _quiz_client(handler) as client:
            return await solve_attempt(client, 42, {"1": "b"}, page=1)

    with pytest.raises(MoodleError, match="page 0"):
        asyncio.run(run())


def test_advancing_last_page_returns_summary_without_submitting():
    advanced = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal advanced
        if request.method == "POST":
            advanced = True
            post = parse_qs(request.content.decode())
            assert post["next"] == ["1"]
            assert post["nextpage"] == ["-1"]
            assert "finishattempt" not in post
            return httpx.Response(303, headers={"Location": "/mod/quiz/summary.php?attempt=42"})
        if request.url.path.endswith("/summary.php"):
            html = "<h2>Summary of attempt</h2>" if advanced else _summary_html()
            return httpx.Response(200, text=html)
        return httpx.Response(
            200, text=fixture("attempt_form.html").replace('name="nextpage" value="1"', 'name="nextpage" value="-1"')
        )

    async def run():
        async with _quiz_client(handler) as client:
            return await solve_attempt(client, 42, {"1": "b"}, page=0, advance=True)

    result = asyncio.run(run())
    assert result["attemptid"] == 42
    assert result["summary_url"].endswith("attempt=42")
    assert result["finished"] is False


def test_attempt_reports_free_navigation_from_moodle_question_buttons():
    html = fixture("attempt_form.html")
    html += '<div id="mod_quiz_navblock"><a class="qnbutton free" href="?page=1">2</a></div>'

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/summary.php"):
            return httpx.Response(200, text=_summary_html(navigation="free"))
        return httpx.Response(200, text=html)

    async def run():
        async with _quiz_client(handler) as client:
            return await get_attempt(client, 42)

    assert asyncio.run(run())["navigation"] == "free"


def test_reading_ahead_on_sequential_attempt_stops_before_opening_page():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/mod/quiz/summary.php"
        return httpx.Response(200, text=_summary_html(page=1))

    async def run():
        async with _quiz_client(handler) as client:
            return await get_attempt(client, 42, page=2)

    with pytest.raises(MoodleError, match="page 1"):
        asyncio.run(run())


def test_submit_confirms_same_attempt_even_when_moodle_hides_review():
    finished = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal finished
        path = request.url.path
        if path.endswith("/processattempt.php"):
            assert not finished
            assert parse_qs(request.content.decode())["attempt"] == ["42"]
            finished = True
        if finished and path.endswith(("/summary.php", "/processattempt.php")):
            return httpx.Response(303, headers={"Location": "/mod/quiz/review.php?attempt=42"})
        if path.endswith("/review.php"):
            return httpx.Response(303, headers={"Location": "/mod/quiz/view.php?id=1"})
        if path.endswith("/view.php"):
            return httpx.Response(200, text="<h2>Quiz completed</h2>")
        return httpx.Response(200, text="""
            <form id="frm-finishattempt" action="/mod/quiz/processattempt.php" method="post">
                <input type="hidden" name="attempt" value="42">
                <input type="hidden" name="finishattempt" value="1">
            </form>
        """)

    async def run():
        async with _quiz_client(handler) as client:
            return await submit_attempt(client, 42), await submit_attempt(client, 42)

    for result in asyncio.run(run()):
        assert result["finished"] is True
        assert result["attemptid"] == 42

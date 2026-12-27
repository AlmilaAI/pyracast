import logging
import time

import httpx
import pytest

from pyracast.epias import AUTH_URL, EpiasClient, EpiasError
from tests.support.domain import NOW
from tests.support.epias import PASSWORD, PLANT, TICKET, USERNAME


def allowance_lines(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    answers: dict[int, httpx.Response],
) -> list[str]:
    def handle(request: httpx.Request) -> httpx.Response:
        if str(request.url) == AUTH_URL:
            return httpx.Response(201, text=TICKET)
        return answers[int(time.monotonic())]

    with httpx.Client(transport=httpx.MockTransport(handle)) as transport:
        client = EpiasClient(transport, username=USERNAME, password=PASSWORD)
        with caplog.at_level(logging.INFO, "pyracast.epias"):
            for second in answers:
                monkeypatch.setattr("pyracast.epias.time.monotonic", lambda now=second: float(now))
                with pytest.raises(EpiasError):
                    client.fetch_day(PLANT, NOW.date())
    start = "market_allowance call=realtime_generation "
    return [line.removeprefix(start) for line in caplog.messages if line.startswith(start)]


def test_the_limit_an_answer_states_is_logged_every_ten_minutes(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = httpx.Response(
        200,
        json={"errors": ["fixture"]},
        headers={"RateLimit-Limit": "60", "RateLimit-Remaining": "59", "Set-Cookie": "private"},
    )

    lines = allowance_lines(caplog, monkeypatch, dict.fromkeys((0, 5, 599, 600, 700), answer))

    assert lines == ["status=200 stated=ratelimit-limit=60 ratelimit-remaining=59"] * 2


def test_every_refusal_is_logged_and_hides_no_later_answer(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    refused = httpx.Response(429, headers={"Retry-After": "30"})

    answer = httpx.Response(200, json={"errors": ["fixture"]}, headers={"RateLimit-Limit": "60"})

    lines = allowance_lines(caplog, monkeypatch, {0: refused, 5: refused, 6: answer})

    assert lines == [
        "status=429 stated=retry-after=30",
        "status=429 stated=retry-after=30",
        "status=200 stated=ratelimit-limit=60",
    ]


def test_an_answer_without_a_limit_says_so(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = httpx.Response(200, json={"errors": ["fixture"]})

    assert allowance_lines(caplog, monkeypatch, {0: answer}) == ["status=200 stated=-"]

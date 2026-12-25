import http.client
import json
import time
from collections.abc import Callable

import pytest

from deploy import probe_origin

REQUIRED_ANONYMOUS_SESSION_KEYS = (
    "user",
    "csrf_token",
    "language",
    "expires_at",
    "idle_seconds",
    "session_tag",
    "support",
)


def session_payload(**overrides: object) -> dict[str, object]:
    return {
        "user": None,
        "csrf_token": "token",
        "language": "tr",
        "expires_at": None,
        "idle_seconds": None,
        "session_tag": None,
        "support": None,
        **overrides,
    }


SESSION = json.dumps(session_payload()).encode()
APP = b"<!doctype html><html><head><title>Pyracast</title></head></html>"


def site(answers: dict[str, list[tuple[int, bytes]]]) -> Callable[[str], tuple[int, bytes]]:
    def fetch(url: str) -> tuple[int, bytes]:
        queue = answers[url]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    return fetch


def healthy() -> dict[str, list[tuple[int, bytes]]]:
    return {
        "https://pyracast.example/api/session/": [(200, SESSION)],
        "https://pyracast.example/app/": [(200, APP)],
    }


@pytest.mark.parametrize(
    "origin",
    ["https://pyracast.example", "https://forecast.pyracast.example"],
)
def test_a_public_https_origin_is_accepted(origin: str) -> None:
    assert probe_origin.public_origin(origin) == origin


@pytest.mark.parametrize(
    "origin",
    [
        "",
        "http://pyracast.example",
        "https://pyracast.example/",
        "https://pyracast.example/app/",
        "https://pyracast.example:8443",
        "https://user@pyracast.example",
        "https://PYRACAST.example",
        "https://pyracast.example?x=1",
    ],
)
def test_any_other_origin_is_refused(origin: str) -> None:
    with pytest.raises(ValueError, match="PYRACAST_PUBLIC_ORIGIN"):
        probe_origin.public_origin(origin)


def test_a_healthy_origin_answers_the_session_and_the_sign_in_page() -> None:
    sleeps: list[float] = []

    assert probe_origin.probe("https://pyracast.example", site(healthy()), sleeps.append) == []
    assert sleeps == []


def test_an_anonymous_session_with_unknown_extra_keys_is_accepted() -> None:
    answers = healthy()
    payload = session_payload(
        future_flag=True,
        nested={"a": 1},
        items=[1, 2],
        label="v2",
        optional=None,
    )
    answers["https://pyracast.example/api/session/"] = [(200, json.dumps(payload).encode())]
    sleeps: list[float] = []

    assert probe_origin.probe("https://pyracast.example", site(answers), sleeps.append) == []
    assert sleeps == []


def test_an_anonymous_session_with_a_numeric_idle_timeout_is_accepted() -> None:
    answers = healthy()
    payload = session_payload(idle_seconds=1800)
    answers["https://pyracast.example/api/session/"] = [(200, json.dumps(payload).encode())]
    sleeps: list[float] = []

    assert probe_origin.probe("https://pyracast.example", site(answers), sleeps.append) == []
    assert sleeps == []


@pytest.mark.parametrize("missing_key", REQUIRED_ANONYMOUS_SESSION_KEYS)
def test_a_session_missing_any_required_key_is_refused(missing_key: str) -> None:
    payload = session_payload()
    del payload[missing_key]
    answers = healthy()
    answers["https://pyracast.example/api/session/"] = [(200, json.dumps(payload).encode())]
    sleeps: list[float] = []

    assert probe_origin.probe("https://pyracast.example", site(answers), sleeps.append) == [
        "/api/session/ is not the session"
    ]
    assert sleeps == [probe_origin.RETRY_SECONDS] * (probe_origin.ATTEMPTS - 1)


@pytest.mark.parametrize(
    "user",
    [{"id": 1}, False, 0, "", {}],
    ids=["dict", "false", "zero", "empty-str", "empty-dict"],
)
def test_a_session_with_non_null_user_is_refused(user: object) -> None:
    answers = healthy()
    answers["https://pyracast.example/api/session/"] = [
        (200, json.dumps(session_payload(user=user)).encode())
    ]
    sleeps: list[float] = []

    assert probe_origin.probe("https://pyracast.example", site(answers), sleeps.append) == [
        "/api/session/ is not the session"
    ]
    assert sleeps == [probe_origin.RETRY_SECONDS] * (probe_origin.ATTEMPTS - 1)


@pytest.mark.parametrize(
    "support",
    [
        {
            "visit_id": 1,
            "tenant_id": 1,
            "workspace": "Acme",
            "ends_at": "2026-12-11T00:30:00Z",
            "editing": False,
        },
        {},
        False,
        0,
        "",
    ],
    ids=["visit", "empty-dict", "false", "zero", "empty-str"],
)
def test_a_session_with_non_null_support_is_refused(support: object) -> None:
    answers = healthy()
    answers["https://pyracast.example/api/session/"] = [
        (200, json.dumps(session_payload(support=support)).encode())
    ]
    sleeps: list[float] = []

    assert probe_origin.probe("https://pyracast.example", site(answers), sleeps.append) == [
        "/api/session/ is not the session"
    ]
    assert sleeps == [probe_origin.RETRY_SECONDS] * (probe_origin.ATTEMPTS - 1)


@pytest.mark.parametrize(
    "body",
    [b"[]", b"null", b'"ok"', b"\xff"],
    ids=["json-array", "json-null", "json-string", "undecodable-bytes"],
)
def test_a_non_object_or_undecodable_session_body_is_refused(body: bytes) -> None:
    answers = healthy()
    answers["https://pyracast.example/api/session/"] = [(200, body)]
    sleeps: list[float] = []

    assert probe_origin.probe("https://pyracast.example", site(answers), sleeps.append) == [
        "/api/session/ is not the session"
    ]
    assert sleeps == [probe_origin.RETRY_SECONDS] * (probe_origin.ATTEMPTS - 1)


def test_a_slow_origin_is_asked_again_within_the_budget() -> None:
    answers = healthy()
    answers["https://pyracast.example/api/session/"] = [(502, b""), (200, SESSION)]
    sleeps: list[float] = []

    assert probe_origin.probe("https://pyracast.example", site(answers), sleeps.append) == []
    assert sleeps == [probe_origin.RETRY_SECONDS]


@pytest.mark.parametrize(
    ("path", "answer", "problem"),
    [
        ("/api/session/", (503, b""), "/api/session/ answered 503"),
        ("/api/session/", (200, b"<html>challenge</html>"), "/api/session/ is not the session"),
        (
            "/api/session/",
            (200, json.dumps({"user": {"id": 1}, "csrf_token": "t"}).encode()),
            "/api/session/ is not the session",
        ),
        ("/app/", (200, b"<html>challenge</html>"), "/app/ is not the sign-in page"),
        ("/app/", (403, b""), "/app/ answered 403"),
    ],
)
def test_a_wrong_answer_after_every_attempt_is_a_problem(
    path: str, answer: tuple[int, bytes], problem: str
) -> None:
    answers = healthy()
    answers[f"https://pyracast.example{path}"] = [answer]
    sleeps: list[float] = []

    assert probe_origin.probe("https://pyracast.example", site(answers), sleeps.append) == [problem]
    assert sleeps == [probe_origin.RETRY_SECONDS] * (probe_origin.ATTEMPTS - 1)


def test_an_unreachable_origin_is_a_problem() -> None:
    def fetch(url: str) -> tuple[int, bytes]:
        raise OSError("connection refused")

    problems = probe_origin.probe("https://pyracast.example", fetch, lambda _seconds: None)

    assert problems == [
        "/api/session/ could not be fetched: connection refused",
        "/app/ could not be fetched: connection refused",
    ]


@pytest.mark.parametrize(
    "error",
    [
        http.client.IncompleteRead(b"partial"),
        http.client.BadStatusLine("invalid"),
        http.client.LineTooLong("header"),
    ],
)
@pytest.mark.parametrize("recovers", [False, True])
def test_protocol_errors_use_the_public_probe_retry_budget(
    error: http.client.HTTPException, recovers: bool
) -> None:
    calls: list[str] = []
    sleeps: list[float] = []
    answers = healthy()

    def fetch(url: str) -> tuple[int, bytes]:
        calls.append(url)
        if url.endswith("/api/session/") and (not recovers or calls.count(url) == 1):
            raise error
        return answers[url][0]

    problems = probe_origin.probe("https://pyracast.example", fetch, sleeps.append)

    attempts = 2 if recovers else probe_origin.ATTEMPTS
    assert calls == ["https://pyracast.example/api/session/"] * attempts + [
        "https://pyracast.example/app/"
    ]
    assert sleeps == [probe_origin.RETRY_SECONDS] * (attempts - 1)
    assert problems == ([] if recovers else [f"/api/session/ could not be fetched: {error}"])


def test_main_passes_a_healthy_origin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(probe_origin, "fetch", site(healthy()))

    assert probe_origin.main(["https://pyracast.example"]) == 0
    output = capsys.readouterr().out
    assert output == "https://pyracast.example serves the session and sign-in page.\n"


def test_main_fails_a_broken_origin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answers = healthy()
    answers["https://pyracast.example/app/"] = [(500, b"")]
    monkeypatch.setattr(probe_origin, "fetch", site(answers))
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    assert probe_origin.main(["https://pyracast.example"]) == 1
    assert capsys.readouterr().err == "The public origin failed its probe: /app/ answered 500\n"


def test_main_warns_that_an_unset_origin_was_not_probed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fetch(url: str) -> tuple[int, bytes]:
        raise AssertionError(url)

    monkeypatch.setattr(probe_origin, "fetch", fetch)

    assert probe_origin.main([""]) == 0
    assert capsys.readouterr().out == (
        "::warning::PYRACAST_PUBLIC_ORIGIN is not set; the public origin was not probed.\n"
    )


def test_main_refuses_an_invalid_origin(capsys: pytest.CaptureFixture[str]) -> None:
    assert probe_origin.main(["http://pyracast.example"]) == 2
    assert "PYRACAST_PUBLIC_ORIGIN" in capsys.readouterr().err


def test_a_probe_request_reads_one_uncached_answer_and_closes_its_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []

    class Response:
        status = 503

        def read(self) -> bytes:
            return b"maintenance"

    class Connection:
        def __init__(self, netloc: str, *, timeout: float) -> None:
            calls.append(("open", netloc, str(timeout)))

        def request(self, method: str, path: str, *, headers: dict[str, str]) -> None:
            calls.append((method, path, headers["Cache-Control"], headers["User-Agent"]))

        def getresponse(self) -> Response:
            return Response()

        def close(self) -> None:
            calls.append(("close",))

    monkeypatch.setattr(http.client, "HTTPSConnection", Connection)

    assert probe_origin.fetch("https://pyracast.example/api/session/") == (503, b"maintenance")
    assert calls == [
        ("open", "pyracast.example", "15"),
        ("GET", "/api/session/", "no-cache", "pyracast-release-probe"),
        ("close",),
    ]
# Run once beside this change.

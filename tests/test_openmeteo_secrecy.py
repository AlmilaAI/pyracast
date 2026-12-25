import json
import logging
import traceback
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from pyracast import outbound
from pyracast.openmeteo.access import Mode, access_for
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.fetch import fetch_by_lead, fetch_newest
from pyracast.openmeteo.series import HourWindow, Model, ModelSeries, Point, Variable
from tests.support.openmeteo import (
    DEMO_KEY,
    FORECAST_END,
    FORECAST_START,
    HISTORY_END,
    HISTORY_START,
    MALFORMED_KEY_CHARACTERS,
    body,
    clock,
    payload,
    recorder,
    sample,
)

START = datetime(2026, 11, 30, tzinfo=UTC)
WINDOW = HourWindow(START, START + timedelta(hours=3))
POINT = Point(39, 35)
INVALID = "invalid_provider_schema"
FAILED = "provider_request_failed"
REFUSED = "provider_refused"
UNSAFE = "unsafe_provider_response"


@pytest.fixture
def wire_logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.DEBUG, logger="httpx")
    caplog.set_level(logging.DEBUG, logger="httpcore")
    return caplog


def assert_logs_are_safe(logs: pytest.LogCaptureFixture) -> None:
    assert DEMO_KEY not in logs.text
    for record in logs.records:
        assert DEMO_KEY not in record.getMessage()
        assert DEMO_KEY not in repr(record.args)


def assert_error_is_safe(error: BaseException, key: str = DEMO_KEY) -> None:
    spellings = (key, ascii(key)[1:-1])
    pending = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        for rendered in (
            str(current),
            repr(current),
            repr(current.args),
            repr(vars(current)),
            "".join(traceback.format_exception(current)),
        ):
            assert all(spelling not in rendered for spelling in spellings)
        pending.extend(
            link for link in (current.__cause__, current.__context__) if link is not None
        )
    assert error.__context__ is None
    assert error.__cause__ is None


@pytest.mark.parametrize("production", [False, True])
@pytest.mark.parametrize("character", MALFORMED_KEY_CHARACTERS)
def test_a_malformed_key_is_refused_at_access_without_a_request(
    character: str, production: bool, wire_logs: pytest.LogCaptureFixture
) -> None:
    key = f"{DEMO_KEY}{character}tail"
    requests: list[httpx.Request] = []
    transport = recorder(requests, lambda _request: httpx.Response(403))
    with pytest.raises(OpenMeteoError) as caught:
        fetch_newest(
            access_for(key, production=production),
            Model.ICON_GLOBAL,
            POINT,
            WINDOW,
            now=clock,
            transport=transport,
        )
    assert caught.value.code == "invalid_api_key"
    assert caught.value.retryable is False
    assert not requests
    assert_error_is_safe(caught.value, key)
    assert_logs_are_safe(wire_logs)


@pytest.mark.parametrize(
    ("case", "status", "code", "retryable", "header", "seconds", "reason"),
    [
        ("timeout", None, FAILED, True, None, None, None),
        ("connect", None, FAILED, True, None, None, None),
        ("read", None, FAILED, True, None, None, None),
        ("deadline", None, FAILED, True, None, None, None),
        ("large", None, "provider_response_too_large", False, None, None, None),
        ("redirect", 302, REFUSED, False, None, None, None),
        ("invalid_redirect", 302, REFUSED, False, None, None, None),
        ("echo_redirect", None, UNSAFE, False, None, None, None),
        ("plain", 400, REFUSED, False, None, None, None),
        ("reason", 400, REFUSED, False, None, None, "Run refused"),
        ("long_reason", 400, REFUSED, False, None, None, "r" * 300),
        ("split_reason", 400, REFUSED, False, None, None, "***"),
        ("nonstring_reason", 400, REFUSED, False, None, None, None),
        ("plain", 401, "provider_authentication_failed", False, None, None, None),
        ("plain", 403, "provider_access_denied", False, None, None, None),
        ("plain", 404, REFUSED, False, None, None, None),
        ("plain", 408, FAILED, True, None, None, None),
        ("plain", 429, FAILED, True, "33", 33, None),
        ("plain", 429, FAILED, True, None, None, None),
        ("plain", 500, FAILED, True, "20", None, None),
        ("plain", 501, REFUSED, False, None, None, None),
        ("plain", 503, FAILED, True, "Thu, 01 Jan 1970 00:00:00 GMT", 0, None),
        ("plain", 503, FAILED, True, "invalid", None, None),
        ("encoding", None, INVALID, False, None, None, None),
        ("not_json", None, INVALID, False, None, None, None),
        ("invalid_utf8", None, INVALID, False, None, None, None),
        ("echo_body", None, UNSAFE, False, None, None, None),
        ("echo_header", None, UNSAFE, False, None, None, None),
        ("echo_escaped", None, UNSAFE, False, None, None, None),
        ("echo_refusal", None, UNSAFE, False, None, None, None),
    ],
)
def test_provider_failures_are_classified_without_retries_or_key_disclosure(
    case: str,
    status: int | None,
    code: str,
    retryable: bool,
    header: str | None,
    seconds: int | None,
    reason: str | None,
    wire_logs: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if case == "deadline":
        monkeypatch.setattr(outbound, "time", SimpleNamespace(monotonic=lambda: float("inf")))
    errors = {"timeout": httpx.ReadTimeout, "connect": httpx.ConnectError, "read": httpx.ReadError}

    def respond(request: httpx.Request) -> httpx.Response:
        if case in errors:
            raise errors[case](f"Request failed: {request.url}", request=request)
        if case == "large":
            return httpx.Response(200, content=b"x" * (2 * 1024 * 1024 + 1))
        if case == "redirect":
            return httpx.Response(302, headers={"Location": "https://api.open-meteo.com/other"})
        if case == "invalid_redirect":
            return httpx.Response(302, headers={"Location": "https://api.open-meteo.com:invalid/"})
        if case == "echo_redirect":
            return httpx.Response(
                302, headers={"Location": f"https://api.open-meteo.com:invalid/{DEMO_KEY}"}
            )
        if case == "encoding":
            return httpx.Response(200, headers={"Content-Encoding": "gzip"}, content=b"not gzip")
        if case == "echo_header":
            return httpx.Response(
                200, headers={"X-Echo": DEMO_KEY}, content=body("lead-icon_global")
            )
        headers = {"Retry-After": header} if header is not None else {}
        contents = {
            "reason": b'{"error":true,"reason":"Run refused"}',
            "long_reason": json.dumps({"error": True, "reason": "\x00" + "r" * 301}).encode(),
            "split_reason": json.dumps(
                {"error": True, "reason": DEMO_KEY[:6] + "\x00" + DEMO_KEY[6:]}
            ).encode(),
            "nonstring_reason": b'{"error":true,"reason":400}',
            "not_json": b"<html>",
            "invalid_utf8": b"\xff",
            "echo_body": json.dumps({"echo": DEMO_KEY}).encode(),
            "echo_escaped": ('{"hidden":[{"echo":"\\u0074' + DEMO_KEY[1:] + '"}]}').encode(),
            "echo_refusal": json.dumps({"error": True, "reason": DEMO_KEY}).encode(),
        }
        return httpx.Response(
            status or 200, headers=headers, content=contents.get(case, body("lead-icon_global"))
        )

    requests: list[httpx.Request] = []
    with pytest.raises(OpenMeteoError) as caught:
        fetch_by_lead(
            access_for(DEMO_KEY, production=True),
            Model.ICON_GLOBAL,
            POINT,
            HourWindow(HISTORY_START, HISTORY_END),
            1,
            now=clock,
            transport=recorder(requests, respond),
        )
    error = caught.value
    assert (
        error.code,
        error.retryable,
        error.status_code,
        error.retry_after_seconds,
        error.reason,
    ) == (
        code,
        retryable,
        status,
        seconds,
        reason,
    )
    assert len(requests) == 1
    assert requests[0].url.params["apikey"] == DEMO_KEY
    assert_error_is_safe(error)
    assert_logs_are_safe(wire_logs)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("hourly", None),
        ("hourly_units", None),
        ("utc_offset_seconds", 3600),
        ("utc_offset_seconds", False),
        ("latitude", 120),
        ("elevation", None),
        ("hourly_units.time", "unixtime"),
        ("hourly_units.wind_speed_10m", "km/h"),
        ("hourly.time", ["2026-11-30T01:00", "2026-11-30T03:00", "2026-11-30T02:00"]),
        ("hourly.time", ["2026-11-30T01:00", "2026-11-30T02:00", "2026-11-30T04:00"]),
        ("hourly.temperature_2m", [1, 2]),
        ("hourly.temperature_2m", [2, 1, 0, -1]),
        ("hourly.temperature_2m", [1, True, 3]),
        ("hourly.temperature_2m", [1, "2", 3]),
        ("hourly.temperature_2m", [1, float("inf"), 3]),
        ("hourly.temperature_2m", [1, float("nan"), 3]),
        ("hourly.temperature_2m", [1, 10**400, 3]),
    ],
)
def test_invalid_weather_data_has_no_result_or_key_disclosure(
    field: str, value: object, wire_logs: pytest.LogCaptureFixture
) -> None:
    answer = sample()
    container, _, name = field.rpartition(".")
    target = answer[container] if container else answer
    target[name] = value

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/forecast":
            return httpx.Response(200, content=json.dumps(answer).encode())
        return httpx.Response(200, content=body("meta-dwd_icon"))

    with pytest.raises(OpenMeteoError) as caught:
        fetch_newest(
            access_for(DEMO_KEY, production=True),
            Model.ICON_GLOBAL,
            POINT,
            WINDOW,
            now=clock,
            transport=recorder([], respond),
        )
    error = caught.value
    assert error.code == INVALID
    assert error.retryable is False
    assert error.status_code is None
    assert error.retry_after_seconds is None
    assert_error_is_safe(error)
    assert_logs_are_safe(wire_logs)


@pytest.mark.parametrize(
    "metadata",
    [[], {"last_run_initialisation_time": "now"}, {"last_run_availability_time": 10**100}],
)
def test_malformed_metadata_fails_before_the_forecast(
    metadata: object, wire_logs: pytest.LogCaptureFixture
) -> None:
    requests: list[httpx.Request] = []
    with pytest.raises(OpenMeteoError) as caught:
        fetch_newest(
            access_for(DEMO_KEY, production=True),
            Model.ICON_GLOBAL,
            POINT,
            WINDOW,
            now=clock,
            transport=recorder(requests, lambda _: httpx.Response(200, json=metadata)),
        )
    assert caught.value.code == INVALID
    assert caught.value.retryable is False
    assert len(requests) == 1
    assert_error_is_safe(caught.value)
    assert_logs_are_safe(wire_logs)


@pytest.mark.parametrize(
    "cell",
    [
        pytest.param(None, id="unchanged"),
        pytest.param((Variable.SHORTWAVE_RADIATION, None), id="missing"),
        pytest.param((Variable.SHORTWAVE_RADIATION, -1), id="negative_irradiance"),
        pytest.param((Variable.WIND_SPEED_10M, -1), id="negative_wind"),
        pytest.param((Variable.CLOUD_COVER_HIGH, -1), id="negative_high_cloud"),
        pytest.param((Variable.CLOUD_COVER_LOW, 101), id="low_cloud_above_one_hundred"),
    ],
)
def test_paid_results_and_logs_never_expose_the_key(
    cell: tuple[Variable, float | None] | None, wire_logs: pytest.LogCaptureFixture
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        logger = logging.getLogger("httpcore.http11")
        logger.debug(
            "receive_response_headers.complete return_value=%r", [(b"x-echo", DEMO_KEY.encode())]
        )
        if request.url.path != "/v1/forecast":
            return httpx.Response(200, content=body("meta-dwd_icon"))
        answer = payload("newest-icon_global")
        if cell is not None:
            variable, value = cell
            answer["hourly"][variable][0] = value
        return httpx.Response(200, json=answer)

    result = fetch_newest(
        access_for(DEMO_KEY, production=True),
        Model.ICON_GLOBAL,
        POINT,
        HourWindow(FORECAST_START, FORECAST_END),
        now=clock,
        transport=recorder([], respond),
    )
    assert isinstance(result, ModelSeries)
    assert bool(result.missing) is (cell is not None and cell[1] is None)
    if cell is not None:
        variable, value = cell
        assert result.hours[0].values[variable] == value
    assert result.mode == Mode.PAID
    assert DEMO_KEY not in repr(result)
    assert DEMO_KEY not in repr(asdict(result))
    for record in result.requests:
        assert record.mode == Mode.PAID
        assert DEMO_KEY not in repr(record)
        assert DEMO_KEY not in repr(asdict(record))
        assert "apikey" not in dict(record.params)
    assert "***" in wire_logs.text
    assert_logs_are_safe(wire_logs)


def test_request_hook_can_veto_without_receiving_provider_credentials(
    wire_logs: pytest.LogCaptureFixture,
) -> None:
    from pyracast.openmeteo.client import RequestNotSentError
    from pyracast.openmeteo.fetch import fetch_run

    events = []

    def send(request: httpx.Request) -> httpx.Response:
        events.append("sent")
        return httpx.Response(503)

    def veto() -> None:
        events.append("veto")
        raise RequestNotSentError

    for hook, error in [
        (veto, RequestNotSentError),
        (lambda: events.append("armed"), OpenMeteoError),
    ]:
        with pytest.raises(error) as caught:
            fetch_run(
                access_for(DEMO_KEY, production=False),
                Model.ICON_GLOBAL,
                POINT,
                START,
                WINDOW,
                transport=httpx.MockTransport(send),
                now=lambda: START,
                before_send=hook,
            )
        assert DEMO_KEY not in repr(caught.value)
    assert events == ["veto", "armed", "sent"]
    assert_logs_are_safe(wire_logs)
# Run once beside this change.

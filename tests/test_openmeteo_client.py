import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

import httpx
import pytest

from tests.support.openmeteo import (
    DEMO_KEY,
    FETCHED_AT,
    FIXTURES,
    FORECAST_END,
    FORECAST_START,
    HISTORY_END,
    HISTORY_START,
    VARIABLE_NAMES,
    body,
    clock,
    payload,
    recorder,
)


def test_recordings_match_their_manifest_and_size_limit() -> None:
    manifest = payload("manifest")
    files = set(FIXTURES.glob("*.json"))
    assert {path.name for path in files} == {*manifest, "manifest.json"}
    assert len(manifest) == 18
    assert sum(path.stat().st_size for path in files) <= 300_000
    for path in files:
        assert b"apikey" not in path.read_bytes().lower()
    for name, record in manifest.items():
        assert sha256((FIXTURES / name).read_bytes()).hexdigest() == record["sha256"]
        assert datetime.fromisoformat(record["fetched_at"]).tzinfo == UTC
        unavailable = name.startswith("run-unavailable-")
        if unavailable:
            assert record["host"] == "customer-single-runs-api.open-meteo.com"
        elif name == "previous-runs-before-archive-icon_global.json":
            assert record["host"] == "customer-previous-runs-api.open-meteo.com"
        else:
            assert record["host"] in {
                "api.open-meteo.com",
                "previous-runs-api.open-meteo.com",
                "single-runs-api.open-meteo.com",
            }
        assert record["status"] == (400 if unavailable or name == "refused.json" else 200)
        if record["path"] == "/v1/forecast":
            assert record["params"]["latitude"] == "39.0"
            assert record["params"]["longitude"] == "35.0"
        else:
            assert record["path"].startswith("/data/")
            assert record["params"] == {}


@pytest.mark.parametrize("key", ["", DEMO_KEY])
@pytest.mark.parametrize("kind", ["newest", "lead", "run"])
def test_each_endpoint_sends_the_exact_query_for_its_mode(key: str, kind: str) -> None:
    from pyracast.openmeteo.access import Mode, access_for
    from pyracast.openmeteo.client import Endpoint
    from pyracast.openmeteo.fetch import fetch_by_lead, fetch_newest, fetch_run
    from pyracast.openmeteo.series import HourWindow, Model, ModelSeries, Point

    access = access_for(key, production=False)
    point = Point(39.0, 35.0)
    model = Model.ICON_GLOBAL
    requests: list[httpx.Request] = []
    transport = recorder(requests)
    expected = {
        "latitude": "39.0",
        "longitude": "35.0",
        "models": "icon_global",
        "timezone": "GMT",
        "wind_speed_unit": "ms",
        "timeformat": "iso8601",
        "cell_selection": "land",
        "hourly": ",".join(VARIABLE_NAMES),
    }
    history = HourWindow(HISTORY_START, HISTORY_END)
    if kind == "newest":
        result = fetch_newest(
            access,
            model,
            point,
            HourWindow(FORECAST_START, FORECAST_END),
            now=clock,
            transport=transport,
        )
        endpoint = Endpoint.FORECAST
        forecast = requests[1]
        expected.update(start_hour="2026-11-30T13:00", end_hour="2026-12-02T12:00")
        assert [request.url.path for request in requests] == [
            "/data/dwd_icon/static/meta.json",
            "/v1/forecast",
            "/data/dwd_icon/static/meta.json",
        ]
        for metadata in requests[::2]:
            assert dict(metadata.url.params) == ({"apikey": key} if key else {})
            assert metadata.url.host == forecast.url.host
    elif kind == "lead":
        result = fetch_by_lead(access, model, point, history, 1, now=clock, transport=transport)
        endpoint = Endpoint.PREVIOUS_RUNS
        (forecast,) = requests
        expected.update(
            hourly=",".join(f"{name}_previous_day1" for name in VARIABLE_NAMES),
            start_hour="2026-11-29T01:00",
            end_hour="2026-11-30T00:00",
        )
    else:
        result = fetch_run(
            access, model, point, HISTORY_START, history, now=clock, transport=transport
        )
        endpoint = Endpoint.SINGLE_RUNS
        (forecast,) = requests
        expected.update(run="2026-11-29T00:00", forecast_hours="25")

    mode = Mode.PAID if key else Mode.FREE
    host = {
        "newest": "api.open-meteo.com",
        "lead": "previous-runs-api.open-meteo.com",
        "run": "single-runs-api.open-meteo.com",
    }[kind]
    if key:
        host = f"customer-{host}"
    assert forecast.url.host == host
    assert forecast.url.path == "/v1/forecast"
    assert dict(forecast.url.params) == (expected | ({"apikey": key} if key else {}))
    assert isinstance(result, ModelSeries)
    assert result.mode == mode
    assert len(result.requests) == len(requests)
    for record, request in zip(result.requests, requests, strict=True):
        assert request.method == "GET"
        assert request.headers["User-Agent"] == f"python-httpx/{httpx.__version__}"
        assert request.headers["Accept-Encoding"] == "identity"
        assert record.mode == mode
        assert record.endpoint == endpoint
        assert record.host == host
        assert record.path == request.url.path
        assert record.fetched_at == FETCHED_AT
        assert record.call_weight == 1.0
        assert dict(record.params) == {
            name: value for name, value in request.url.params.items() if name != "apikey"
        }
        assert DEMO_KEY not in repr(record)


@pytest.mark.parametrize(("variables", "hours", "expected"), [(10, 336, 1.0), (15, 336, 1.5)])
def test_call_weights_reflect_the_provider_thresholds(
    variables: int, hours: int, expected: float
) -> None:
    from pyracast.openmeteo.client import call_weight

    assert call_weight(variables, hours) == expected


def test_windows_over_the_call_limit_are_refused_before_any_request() -> None:
    from pyracast.openmeteo.access import access_for
    from pyracast.openmeteo.client import OpenMeteoError, call_weight
    from pyracast.openmeteo.fetch import fetch_newest
    from pyracast.openmeteo.series import HourWindow, Model, Point

    requests: list[httpx.Request] = []
    assert call_weight(10, 337) == 337 / 336
    with pytest.raises(OpenMeteoError, match=r"^request_too_heavy$") as caught:
        fetch_newest(
            access_for("", production=False),
            Model.ICON_GLOBAL,
            Point(39, 35),
            HourWindow(FORECAST_START, FORECAST_START + timedelta(hours=337)),
            now=clock,
            transport=recorder(requests),
        )
    assert caught.value.retryable is False
    assert caught.value.status_code is None
    assert caught.value.retry_after_seconds is None
    assert not requests


def test_client_has_no_scheduling_clock_or_application_dependencies() -> None:
    import ast
    import importlib

    package = importlib.import_module("pyracast.openmeteo")
    permitted = {"pyracast.openmeteo", "pyracast.outbound", "pyracast.provider_retry"}
    restricted = {"client.py", "fetch.py", "series.py"}
    for path in sorted(Path(package.__path__[0]).rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            imports: list[str] = []
            if isinstance(node, ast.Import):
                imports.extend(alias.name for alias in node.names)
            if isinstance(node, ast.ImportFrom) and node.module:
                imports.append(node.module)
                if node.module == "time":
                    assert all(alias.name == "monotonic" for alias in node.names), path
            for imported in imports:
                root = imported.split(".", 1)[0]
                assert root != "zoneinfo", path
                if path.name in restricted:
                    assert root != "django", path
                    if root == "pyracast":
                        assert ".".join(imported.split(".")[:2]) in permitted, path
            if isinstance(node, ast.Attribute):
                assert node.attr not in {"now", "today", "utcnow"}, path
                if isinstance(node.value, ast.Name) and node.value.id == "time":
                    assert node.attr != "time", path
            if isinstance(node, ast.Name):
                assert node.id != "ZoneInfo", path
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert node.value not in {"Europe/Istanbul", "Turkey"}, path


def test_recorded_refusal_keeps_the_providers_reason() -> None:
    from pyracast.openmeteo.access import access_for
    from pyracast.openmeteo.client import OpenMeteoError
    from pyracast.openmeteo.fetch import fetch_run
    from pyracast.openmeteo.series import HourWindow, Model, Point

    raw = (FIXTURES / "refused.json").read_bytes()
    transport = httpx.MockTransport(lambda _request: httpx.Response(400, content=raw))
    with pytest.raises(OpenMeteoError) as caught:
        fetch_run(
            access_for("", production=False),
            Model.ICON_GLOBAL,
            Point(39, 35),
            HISTORY_START,
            HourWindow(HISTORY_START, HISTORY_END),
            now=clock,
            transport=transport,
        )
    assert (
        caught.value.reason == json.loads(raw)["reason"] == "Parameter 'start_hour' must not be set"
    )


@pytest.mark.parametrize(
    ("status", "expected_code", "expected_status", "expected_delay"),
    [
        (401, "provider_authentication_failed", 401, None),
        (429, "provider_request_failed", 429, 3600),
        (200, "provider_request_failed", None, None),
    ],
)
def test_response_headers_preserve_http_failures_when_the_body_read_fails(
    status: int, expected_code: str, expected_status: int | None, expected_delay: int | None
) -> None:
    from pyracast.openmeteo.access import access_for
    from pyracast.openmeteo.client import Endpoint, OpenMeteoError, get_json, open_client

    class FailedBody(httpx.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            raise httpx.ReadError("Body read failed")

    def respond(_: httpx.Request) -> httpx.Response:
        headers = {"Retry-After": "3600"} if status == 429 else {}
        return httpx.Response(status, headers=headers, stream=FailedBody())

    with (
        open_client(httpx.MockTransport(respond)) as client,
        pytest.raises(OpenMeteoError) as caught,
    ):
        get_json(client, access_for("", production=False), Endpoint.FORECAST, "/", (), clock)

    error = caught.value
    assert (error.code, error.status_code, error.retry_after_seconds, error.reason) == (
        expected_code,
        expected_status,
        expected_delay,
        None,
    )


def test_public_requests_keep_the_ordinary_http_log(caplog: pytest.LogCaptureFixture) -> None:
    from pyracast.openmeteo.access import access_for
    from pyracast.openmeteo.fetch import fetch_by_lead
    from pyracast.openmeteo.series import HourWindow, Model, Point

    caplog.set_level(logging.DEBUG, logger="httpx")
    fetch_by_lead(
        access_for("", production=False),
        Model.ICON_GLOBAL,
        Point(39, 35),
        HourWindow(HISTORY_START, HISTORY_END),
        1,
        now=clock,
        transport=recorder([]),
    )
    assert "https://previous-runs-api.open-meteo.com/v1/forecast?" in caplog.text
    assert "apikey" not in caplog.text


def test_request_times_require_an_aware_utc_clock() -> None:
    from pyracast.openmeteo.access import access_for
    from pyracast.openmeteo.fetch import fetch_by_lead
    from pyracast.openmeteo.series import HourWindow, Model, Point

    requests: list[httpx.Request] = []
    with pytest.raises(ValueError, match="clock must return UTC"):
        fetch_by_lead(
            access_for("", production=False),
            Model.ICON_GLOBAL,
            Point(39, 35),
            HourWindow(HISTORY_START, HISTORY_END),
            1,
            now=lambda: FETCHED_AT.replace(tzinfo=None),
            transport=recorder(requests),
        )
    assert not requests


@pytest.mark.parametrize(
    "model", ["icon_global", "ecmwf_ifs025", "ecmwf_aifs025_single", "gfs_global"]
)
def test_recorded_refusal_matches_the_requested_run(model: str) -> None:
    from pyracast.openmeteo.access import access_for
    from pyracast.openmeteo.client import OpenMeteoError
    from pyracast.openmeteo.fetch import fetch_run
    from pyracast.openmeteo.series import HourWindow, Model, Point

    run = datetime(2020, 1, 1, tzinfo=UTC)
    name = f"run-unavailable-{model}"
    record = payload("manifest")[f"{name}.json"]

    def refuse(request: httpx.Request) -> httpx.Response:
        assert request.url.host == record["host"]
        assert request.url.path == record["path"]
        assert dict(request.url.params) == {**record["params"], "apikey": DEMO_KEY}
        return httpx.Response(400, content=body(name))

    with pytest.raises(OpenMeteoError) as caught:
        fetch_run(
            access_for(DEMO_KEY, production=True),
            Model(model),
            Point(39, 35),
            run,
            HourWindow(run, run + timedelta(days=1)),
            now=clock,
            transport=httpx.MockTransport(refuse),
        )
    assert caught.value.code == "provider_run_unavailable"
    assert caught.value.status_code == 400
    assert caught.value.refusal_reason_class is None
    assert not caught.value.retryable
# Run once beside this change.

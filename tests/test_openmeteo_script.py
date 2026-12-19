import json
import logging
import runpy
import sys
from datetime import UTC, datetime

import httpx
import pytest
from django.test import override_settings

from pyracast.openmeteo.access import Mode
from scripts import openmeteo_fetch
from tests.support.openmeteo import DEMO_KEY, clock, payload, recorded, recorder

pytestmark = pytest.mark.django_db(transaction=True)

ARGS = [
    "--model",
    "icon_global",
    "--point",
    "39.0,35.0",
    "--start",
    "2026-11-30T12:00Z",
    "--end",
    "2026-12-02T12:00Z",
]


@pytest.mark.parametrize(
    ("case", "exit_code"),
    [
        ("complete", 0),
        pytest.param("missing", 0, id="series_with_a_missing_value_is_reported_in_full"),
        ("refused", 2),
    ],
)
def test_operator_command_reports_decodable_series_in_full_without_the_key(
    case: str,
    exit_code: int,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/v1/forecast" or case == "complete":
            return recorded(request)
        if case == "refused":
            return httpx.Response(403)
        answer = payload("newest-icon_global")
        answer["hourly"]["shortwave_radiation"] = [None, *range(1, 48)]
        return httpx.Response(200, json=answer)

    with override_settings(DEBUG=False, PYRACAST_OPENMETEO_API_KEY=DEMO_KEY):
        assert openmeteo_fetch.main(ARGS, now=clock, transport=recorder([], respond)) == exit_code

    output = capsys.readouterr()
    assert DEMO_KEY not in output.out + output.err
    assert "apikey" not in output.out + output.err
    if case == "refused":
        assert output.err == "provider_access_denied\n"
        return
    report = json.loads(output.out)
    assert report["mode"] == Mode.PAID
    assert report["requests"][1]["host"] == "customer-api.open-meteo.com"
    assert report["requests"][1]["params"]["start_hour"] == "2026-11-30T13:00"
    assert report["requests"][1]["call_weight"] == 1.0
    assert report["runs"][0]["status"] == "known"
    assert report["cell"] == {"latitude": 39.0, "longitude": 35.0, "elevation_m": 1147.0}
    assert report["hours"] == 48
    if case == "complete":
        assert report["missing"] == []
        values = payload("newest-icon_global")["hourly"]["shortwave_radiation"]
        assert report["ranges"]["shortwave_radiation"] == {"min": min(values), "max": max(values)}
    else:
        assert report["missing"] == [
            {"variable": "shortwave_radiation", "hour_start": "2026-11-30T12:00:00+00:00"}
        ]
        assert report["ranges"]["shortwave_radiation"] == {"min": 1, "max": 47}


@pytest.mark.parametrize(
    ("selection", "lead", "run"),
    [
        (["--lead", "1"], 1, None),
        (["--run", "2026-11-29T00:00Z"], None, "2026-11-29T00:00:00+00:00"),
    ],
)
def test_operator_command_can_select_a_fixed_lead_or_named_run(
    selection: list[str], lead: int | None, run: str | None, capsys: pytest.CaptureFixture[str]
) -> None:
    arguments = [
        *ARGS[:4],
        "--start",
        "2026-11-29T00:00Z",
        "--end",
        "2026-11-30T00:00Z",
        *selection,
    ]
    with override_settings(DEBUG=True, PYRACAST_OPENMETEO_API_KEY=""):
        assert openmeteo_fetch.main(arguments, now=clock, transport=recorder([])) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["mode"] == Mode.FREE
    assert report["runs"] is None
    assert report["lead_days"] == lead
    assert report["run"] == run
    assert report["hours"] == 24
    if lead:
        assert report["ranges"]["cloud_cover_low"] == {"min": None, "max": None}


def test_operator_command_keeps_the_logging_of_a_process_that_set_django_up(
    capsys: pytest.CaptureFixture[str],
) -> None:
    def bindings() -> list[tuple[logging.Handler, object]]:
        return [
            (handler, getattr(handler, "stream", None)) for handler in logging.getLogger().handlers
        ]

    before = bindings()
    arguments = [*ARGS[:4], "--start", "2026-11-29T00:00Z", "--end", "2026-11-30T00:00Z"]
    with override_settings(DEBUG=True, PYRACAST_OPENMETEO_API_KEY=""):
        assert (
            openmeteo_fetch.main([*arguments, "--lead", "1"], now=clock, transport=recorder([]))
            == 0
        )

    assert bindings() == before
    assert json.loads(capsys.readouterr().out)["hours"] == 24


@pytest.mark.parametrize(
    ("argument", "value", "message"),
    [
        ("--point", "north,east", "latitude,longitude"),
        ("--start", "2026-11-30T12:00", "Use a UTC hour"),
        ("--end", "2026-11-30T12:00Z", "The end hour must follow the start hour"),
    ],
)
def test_operator_command_reports_invalid_arguments(
    argument: str, value: str, message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    arguments = [*ARGS, argument, value]
    with (
        override_settings(DEBUG=True, PYRACAST_OPENMETEO_API_KEY=""),
        pytest.raises(SystemExit) as stopped,
    ):
        openmeteo_fetch.main(arguments, now=clock, transport=recorder([]))
    assert stopped.value.code == 2
    assert message in capsys.readouterr().err


def test_operator_entry_point_exits_when_production_has_no_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["openmeteo_fetch.py", *ARGS])
    with (
        override_settings(DEBUG=False, PYRACAST_OPENMETEO_API_KEY=""),
        pytest.raises(SystemExit) as stopped,
    ):
        runpy.run_path(openmeteo_fetch.__file__, run_name="__main__")
    assert stopped.value.code == 2
    assert capsys.readouterr().err == "paid_mode_required\n"


def test_operator_command_prints_the_provider_refusal_reason(
    capsys: pytest.CaptureFixture[str],
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/v1/forecast":
            return recorded(request)
        return httpx.Response(400, json={"error": True, "reason": "No forecast for this window"})

    with override_settings(DEBUG=False, PYRACAST_OPENMETEO_API_KEY=DEMO_KEY):
        assert openmeteo_fetch.main(ARGS, now=clock, transport=recorder([], respond)) == 2

    assert capsys.readouterr().err == "provider_refused No forecast for this window\n"


def test_operator_command_refuses_requests_inside_the_update_window_and_succeeds_after(
    capsys: pytest.CaptureFixture[str],
) -> None:
    inside = datetime(2026, 11, 30, 6, 10, tzinfo=UTC)
    after = datetime(2026, 11, 30, 6, 11, tzinfo=UTC)
    requests: list[httpx.Request] = []

    with override_settings(DEBUG=False, PYRACAST_OPENMETEO_API_KEY=DEMO_KEY):
        assert openmeteo_fetch.main(ARGS, now=lambda: inside, transport=recorder(requests)) == 2
        refused = capsys.readouterr()
        assert refused.out == ""
        assert refused.err == "live_priority\n"
        assert requests == []

        assert openmeteo_fetch.main(ARGS, now=lambda: after, transport=recorder(requests)) == 0
        succeeded = capsys.readouterr()
        assert succeeded.err == ""
        assert json.loads(succeeded.out)["hours"] == 48
        assert len(requests) == 3

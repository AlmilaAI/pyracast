from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from typing import Any

import httpx
import pytest

from pyracast.openmeteo.access import access_for
from pyracast.openmeteo.client import KeptConnections, OpenMeteoError, open_client
from pyracast.openmeteo.fetch import fetch_by_lead, fetch_days_by_lead, fetch_run
from pyracast.openmeteo.series import (
    HourWindow,
    Model,
    ModelSeries,
    Point,
    Variable,
    stamp,
)
from tests.support.openmeteo import (
    HISTORY_END,
    HISTORY_START,
    clock,
    empty_run,
    payload,
    recorder,
)

POINT = Point(39, 35)
HISTORY = HourWindow(HISTORY_START, HISTORY_END)
HOSTED_FIXTURES = Path(__file__).parent / "fixtures" / "hosted_weather"


@pytest.mark.parametrize(
    ("model", "run", "missing_counts"),
    [
        (Model.ECMWF_IFS025, datetime(2026, 11, 29, tzinfo=UTC), {Variable.SHORTWAVE_RADIATION: 1}),
        (
            Model.ECMWF_AIFS025_SINGLE,
            datetime(2026, 11, 29, tzinfo=UTC),
            {Variable.SHORTWAVE_RADIATION: 3},
        ),
        (
            Model.ICON_GLOBAL,
            datetime(2026, 6, 11, tzinfo=UTC),
            {Variable.SHORTWAVE_RADIATION: 72, Variable.WIND_SPEED_10M: 72},
        ),
        (
            Model.GFS_GLOBAL,
            datetime(2026, 6, 11, tzinfo=UTC),
            {Variable.TEMPERATURE_2M: 72, Variable.WIND_SPEED_10M: 72},
        ),
    ],
)
def test_named_run_returns_recorded_hours_and_lists_provider_nulls(
    model: Model, run: datetime, missing_counts: dict[Variable, int]
) -> None:
    fixture = HOSTED_FIXTURES / f"run-{model}-{run:%Y-%m-%dT%H%M}.json"
    window = HourWindow(run, run + timedelta(hours=72))
    result = fetch_run(
        access_for("", production=False),
        model,
        POINT,
        run,
        window,
        now=clock,
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=fixture.read_bytes())),
    )

    assert isinstance(result, ModelSeries)
    assert len(result.hours) == 72
    assert result.hours[0].start == run
    assert result.hours[-1].end == window.end
    for variable, count in missing_counts.items():
        assert [cell.hour_start for cell in result.missing if cell.variable == variable] == [
            run + timedelta(hours=index) for index in range(count)
        ]
        assert [hour.start for hour in result.hours if hour.values[variable] is None] == [
            run + timedelta(hours=index) for index in range(count)
        ]


@pytest.mark.parametrize("model", list(Model))
def test_recorded_refusal_name_precedes_unconfirmed_domains(model: Model) -> None:
    recorded, *unconfirmed = model.run_refusal_domains
    reason = payload(f"run-unavailable-{model}")["reason"]
    assert f"Model: {recorded}, run: " in reason
    assert unconfirmed == [domain for domain in model.domains if domain != recorded]


def test_previous_run_values_drop_the_lead_suffix_but_keep_the_lead_and_missing_cells() -> None:
    result = fetch_by_lead(
        access_for("", production=False),
        Model.ICON_GLOBAL,
        POINT,
        HISTORY,
        1,
        now=clock,
        transport=recorder([]),
    )
    assert isinstance(result, ModelSeries)
    assert result.run is None
    assert result.lead_days == 1
    assert result.hours[0].start == HISTORY_START
    assert result.hours[-1].end == HISTORY_END
    assert (
        result.hours[0].values[Variable.TEMPERATURE_2M]
        == payload("lead-icon_global")["hourly"]["temperature_2m_previous_day1"][0]
    )
    assert len(result.missing) == 72
    assert {cell.variable for cell in result.missing} == {
        Variable.CLOUD_COVER_LOW,
        Variable.CLOUD_COVER_MID,
        Variable.CLOUD_COVER_HIGH,
    }


FIRST_DAY = datetime(2026, 1, 5, tzinfo=UTC)
DAYS = [
    HourWindow(FIRST_DAY + timedelta(days=at), FIRST_DAY + timedelta(days=at + 1))
    for at in range(14)
]


def _by_the_hour(change: Callable[[dict[str, Any]], None] = lambda _: None) -> httpx.MockTransport:
    """Any stretch of hours, each with values of its own; one hour lacks its wind."""

    def answer(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        first = datetime.fromisoformat(params["start_hour"]).replace(tzinfo=UTC)
        last = datetime.fromisoformat(params["end_hour"]).replace(tzinfo=UTC)
        ends = [first + timedelta(hours=at) for at in range((last - first).days * 24 + 24)]
        hours = [(end - FIRST_DAY) // timedelta(hours=1) for end in ends]
        reply: dict[str, Any] = {
            "latitude": 39.0,
            "longitude": 35.0,
            "elevation": 1000.0,
            "utc_offset_seconds": 0,
            "hourly": {"time": [stamp(end) for end in ends]}
            | {
                f"{variable}_previous_day1": [
                    None if (variable, hour) == (Variable.WIND_SPEED_10M, 30) else hour / 7 + at
                    for hour in hours
                ]
                for at, variable in enumerate(Variable)
            },
            "hourly_units": {"time": "iso8601"}
            | {f"{variable}_previous_day1": variable.unit for variable in Variable},
        }
        change(reply)
        return httpx.Response(200, json=reply)

    return httpx.MockTransport(answer)


def _days(transport: httpx.BaseTransport) -> list[ModelSeries | OpenMeteoError]:
    access = access_for("", production=False)
    return fetch_days_by_lead(
        access, Model.GFS_GLOBAL, POINT, DAYS, 1, now=clock, transport=transport
    )


def test_each_day_of_one_request_has_the_answer_it_would_get_alone() -> None:
    access, transport = access_for("", production=False), _by_the_hour()
    together = _days(transport)
    alone = [
        fetch_by_lead(access, Model.GFS_GLOBAL, POINT, day, 1, now=clock, transport=transport)
        for day in DAYS
    ]
    share = pytest.approx(1 / 14)
    for one, other in zip(together, alone, strict=True):
        assert isinstance(one, ModelSeries)
        (record,), (own,) = one.requests, other.requests
        assert record.call_weight == share
        assert replace(record, call_weight=own.call_weight) == own
        assert replace(one, requests=other.requests) == other
    assert [len(day.missing) for day in alone] == [0, 1] + [0] * 12


def test_a_damaged_day_spoils_no_other_and_a_damaged_answer_all() -> None:
    def no_number(reply: dict[str, Any]) -> None:
        reply["hourly"]["temperature_2m_previous_day1"][50] = "warm"

    def one_day_only(reply: dict[str, Any]) -> None:
        column = reply["hourly"]["temperature_2m_previous_day1"]
        reply["hourly"]["temperature_2m_previous_day1"] = column[:24]

    def no_table(reply: dict[str, Any]) -> None:
        reply["hourly"] = None

    def codes(change: Callable[[dict[str, Any]], None]) -> list[str]:
        answers = _days(_by_the_hour(change))
        return [answer.code if isinstance(answer, OpenMeteoError) else "" for answer in answers]

    invalid = "invalid_provider_schema"
    assert codes(no_number) == ["", "", invalid, *[""] * 11]
    assert codes(one_day_only) == [invalid] * 14
    assert codes(no_table) == [invalid] * 14


def test_one_request_asks_only_for_days_that_follow_one_another() -> None:
    with pytest.raises(ValueError, match="follow one another"):
        fetch_days_by_lead(
            access_for("", production=False),
            Model.GFS_GLOBAL,
            POINT,
            [DAYS[0], DAYS[2]],
            1,
            now=clock,
        )


def test_an_empty_fixed_lead_response_uses_the_requested_column_suffix() -> None:
    answer = empty_run(payload("lead-icon_global"), columns="absent")
    with pytest.raises(OpenMeteoError, match="provider_run_empty"):
        fetch_by_lead(
            access_for("", production=False),
            Model.ICON_GLOBAL,
            POINT,
            HISTORY,
            1,
            now=clock,
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=answer)),
        )


@pytest.mark.parametrize(
    ("model", "inclusive_hours"), [(Model.ICON_GLOBAL, 25), (Model.ECMWF_IFS025, 31)]
)
def test_named_runs_keep_only_the_asked_hours_and_retain_the_run(
    model: Model, inclusive_hours: int
) -> None:
    run = HISTORY_END - timedelta(hours=inclusive_hours - 1)
    result = fetch_run(
        access_for("", production=False),
        model,
        POINT,
        run,
        HISTORY,
        now=clock,
        transport=recorder([]),
    )
    assert isinstance(result, ModelSeries)
    assert result.run == run
    assert result.lead_days is None
    assert len(result.hours) == 24
    assert result.hours[0].start == HISTORY_START
    assert result.hours[-1].end == HISTORY_END
    assert not result.missing
    assert (
        result.hours[0].values[Variable.TEMPERATURE_2M]
        == payload(f"run-{model}")["hourly"]["temperature_2m"][inclusive_hours - 24]
    )
    assert dict(result.requests[0].params)["forecast_hours"] == str(inclusive_hours)


@pytest.mark.parametrize("source", ["lead", pytest.param("run", id="named_run")])
@pytest.mark.parametrize(
    "cells",
    [
        pytest.param(
            ((0, Variable.CLOUD_COVER, -1), (1, Variable.CLOUD_COVER, 101)), id="cloud_cover"
        ),
        pytest.param(
            ((0, Variable.SHORTWAVE_RADIATION, -0.5), (0, Variable.DIFFUSE_RADIATION, -111)),
            id="night_irradiance",
        ),
    ],
)
def test_history_fetches_preserve_weather_values(
    source: str, cells: tuple[tuple[int, Variable, float], ...]
) -> None:
    access = access_for("", production=False)
    model = Model.ICON_GLOBAL
    suffix, first_hour = ("_previous_day1", 0) if source == "lead" else ("", 1)
    answer = payload(f"{source}-{model}")
    for hour, variable, value in cells:
        answer["hourly"][f"{variable}{suffix}"][first_hour + hour] = value
    transport = recorder([], lambda _: httpx.Response(200, json=answer))

    if source == "lead":
        result = fetch_by_lead(access, model, POINT, HISTORY, 1, now=clock, transport=transport)
    else:
        result = fetch_run(
            access, model, POINT, HISTORY_START, HISTORY, now=clock, transport=transport
        )

    for hour, variable, value in cells:
        assert result.hours[hour].values[variable] == value


@pytest.mark.parametrize("lead", [0, -1, 8])
def test_invalid_leads_send_no_request(lead: int) -> None:
    requests: list[httpx.Request] = []
    with pytest.raises(ValueError, match="lead"):
        fetch_by_lead(
            access_for("", production=False),
            Model.ICON_GLOBAL,
            POINT,
            HISTORY,
            lead,
            now=clock,
            transport=recorder(requests),
        )
    assert not requests


@pytest.mark.parametrize(
    ("run", "message"),
    [
        (HISTORY_START.replace(tzinfo=None), "hour"),
        (HISTORY_START.replace(minute=30), "hour"),
        (HISTORY_START + timedelta(hours=1), "run"),
        (HISTORY_START + timedelta(hours=2), "run"),
    ],
)
def test_a_named_run_requires_a_utc_cycle_at_or_before_the_first_requested_hour(
    run: datetime, message: str
) -> None:
    requests: list[httpx.Request] = []
    with pytest.raises(ValueError, match=message):
        fetch_run(
            access_for("", production=False),
            Model.ICON_GLOBAL,
            POINT,
            run,
            HISTORY,
            now=clock,
            transport=recorder(requests),
        )
    assert not requests


def test_the_entire_named_run_query_including_its_prefix_is_subject_to_the_cost_limit() -> None:
    requests: list[httpx.Request] = []
    with pytest.raises(OpenMeteoError, match=r"^request_too_heavy$") as caught:
        fetch_run(
            access_for("", production=False),
            Model.ICON_GLOBAL,
            POINT,
            HISTORY_END - timedelta(hours=336),
            HISTORY,
            now=clock,
            transport=recorder(requests),
        )
    assert caught.value.retryable is False
    assert not requests


def test_the_requests_of_one_job_share_a_connection_until_it_is_released() -> None:
    opened: list[object] = []
    closed = Event()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self) -> None:
            opened.append(self.client_address)
            super().setup()

        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def finish(self) -> None:
            super().finish()
            closed.set()

        def log_message(self, format: str, *args: object) -> None:
            pass

    kept = KeptConnections(1)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            for _ in range(3):
                with open_client(None, before_send=lambda: None, kept=kept) as client:
                    answer = client.get(f"http://127.0.0.1:{server.server_port}/")
                    assert answer.json() == {}
            assert (len(opened), closed.is_set()) == (1, False)
            kept.release()
            assert closed.wait(10)
        finally:
            server.shutdown()
            thread.join()

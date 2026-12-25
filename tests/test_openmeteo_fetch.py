from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from pyracast.openmeteo.access import access_for
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.fetch import fetch_by_lead, fetch_newest, fetch_run
from pyracast.openmeteo.series import (
    HourWindow,
    Missing,
    Model,
    ModelSeries,
    Point,
    Variable,
)
from tests.support.openmeteo import (
    FORECAST_END,
    FORECAST_START,
    HISTORY_END,
    HISTORY_START,
    clock,
    empty_run,
    payload,
    recorded,
    recorder,
)

POINT = Point(39, 35)
HISTORY = HourWindow(HISTORY_START, HISTORY_END)
FORECAST = HourWindow(FORECAST_START, FORECAST_END)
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


@pytest.mark.parametrize("model", list(Model))
def test_newest_returns_exact_hours_and_observed_model_runs(model: Model) -> None:
    requests: list[httpx.Request] = []
    result = fetch_newest(
        access_for("", production=False),
        model,
        POINT,
        FORECAST,
        now=clock,
        transport=recorder(requests),
    )

    domains = {
        Model.ICON_GLOBAL: ("dwd_icon",),
        Model.ECMWF_IFS025: ("ecmwf_ifs025",),
        Model.ECMWF_AIFS025_SINGLE: ("ecmwf_aifs025_single",),
        Model.GFS_GLOBAL: ("ncep_gfs013", "ncep_gfs025"),
    }[model]
    paths = [f"/data/{domain}/static/meta.json" for domain in domains]
    assert [request.url.path for request in requests] == [*paths, "/v1/forecast", *paths]
    assert len(result.requests) == (5 if model == Model.GFS_GLOBAL else 3)
    assert isinstance(result, ModelSeries)
    assert result.model == model
    assert result.window == FORECAST
    assert result.hours[0].start == FORECAST_START
    assert result.hours[-1].end == FORECAST_END
    assert len(result.hours) == 48
    assert result.runs is not None
    assert tuple(run.domain for run in result.runs) == domains
    for run in result.runs:
        answer = payload(f"meta-{run.domain}")
        assert run.status == "known"
        assert run.initialised_at == datetime.fromtimestamp(
            answer["last_run_initialisation_time"], UTC
        )
        assert run.available_at == datetime.fromtimestamp(answer["last_run_availability_time"], UTC)
        assert run.initialised_at.tzinfo == UTC
    assert result.lead_days is None
    assert result.run is None


def test_newest_preserves_missing_gfs_values_and_both_metadata_reads() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/v1/forecast":
            return recorded(request)
        answer = payload("newest-gfs_global")
        answer["hourly"]["shortwave_radiation"][0] = None
        return httpx.Response(200, json=answer)

    result = fetch_newest(
        access_for("", production=False),
        Model.GFS_GLOBAL,
        POINT,
        FORECAST,
        now=clock,
        transport=recorder(requests, respond),
    )

    assert isinstance(result, ModelSeries)
    assert result.missing == (Missing(Variable.SHORTWAVE_RADIATION, FORECAST_START),)
    assert result.hours[0].values[Variable.SHORTWAVE_RADIATION] is None
    paths = [
        "/data/ncep_gfs013/static/meta.json",
        "/data/ncep_gfs025/static/meta.json",
        "/v1/forecast",
        "/data/ncep_gfs013/static/meta.json",
        "/data/ncep_gfs025/static/meta.json",
    ]
    assert [request.url.path for request in requests] == paths
    assert [record.path for record in result.requests] == paths


@pytest.mark.parametrize(
    ("before", "after", "status"),
    [(0, 21600, "changed"), (None, None, "unknown"), (None, 0, "unknown"), (0, None, "unknown")],
)
def test_newest_preserves_both_observations_when_a_run_moves_or_is_unknown(
    before: int | None, after: int | None, status: str
) -> None:
    observations = iter((before, after))

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/forecast":
            return recorded(request)
        observed = next(observations)
        metadata = (
            {}
            if observed is None
            else {
                "last_run_initialisation_time": observed,
                "last_run_availability_time": observed + 3600,
            }
        )
        return httpx.Response(200, json=metadata)

    result = fetch_newest(
        access_for("", production=False),
        Model.ICON_GLOBAL,
        POINT,
        FORECAST,
        now=clock,
        transport=recorder([], respond),
    )
    assert isinstance(result, ModelSeries)
    assert result.runs is not None
    (run,) = result.runs
    assert run.status == status
    assert run.previous_initialised_at == (
        None if before is None else datetime.fromtimestamp(before, UTC)
    )
    assert run.previous_available_at == (
        None if before is None else datetime.fromtimestamp(before + 3600, UTC)
    )
    assert run.initialised_at == (None if after is None else datetime.fromtimestamp(after, UTC))
    assert run.available_at == (
        None if after is None else datetime.fromtimestamp(after + 3600, UTC)
    )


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
    assert result.runs is None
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
    assert result.runs is None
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
# Run once beside this change.

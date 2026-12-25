from datetime import UTC, datetime, timedelta, timezone

import httpx
import pytest

from pyracast.openmeteo.access import Mode, access_for
from pyracast.openmeteo.fetch import fetch_newest
from pyracast.openmeteo.series import (
    VARIABLES,
    GridCell,
    HourWindow,
    Missing,
    Model,
    ModelSeries,
    Point,
    Variable,
)
from tests.support.openmeteo import body, clock, recorder, sample

START = datetime(2026, 11, 30, tzinfo=UTC)


def three_hours(answer: dict[str, object], requests: list[httpx.Request]) -> ModelSeries:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/forecast":
            return httpx.Response(200, json=answer)
        return httpx.Response(200, content=body("meta-dwd_icon"))

    return fetch_newest(
        access_for("", production=False),
        Model.ICON_GLOBAL,
        Point(39, 35),
        HourWindow(START, START + timedelta(hours=3)),
        now=clock,
        transport=recorder(requests, respond),
    )


def test_hour_starts_keep_the_preceding_hour_means_and_the_end_instants_together() -> None:
    requests: list[httpx.Request] = []
    result = three_hours(sample(), requests)

    assert isinstance(result, ModelSeries)
    assert result.mode == Mode.FREE
    assert result.cell == GridCell(39.0, 35.0, 1147.0)
    assert [(row.start.hour, row.end.hour) for row in result.hours] == [
        (0, 1),
        (1, 2),
        (2, 3),
    ]
    assert all(row.start.tzinfo == UTC and row.end.tzinfo == UTC for row in result.hours)
    assert [
        (
            row.values[Variable.SHORTWAVE_RADIATION],
            row.values[Variable.TEMPERATURE_2M],
            row.values[Variable.WIND_SPEED_10M],
            row.values[Variable.CLOUD_COVER],
        )
        for row in result.hours
    ] == [(0, -8, 1.5, 100), (23, -6, 3, 75), (46, -4, 4.5, 50)]
    assert not result.missing
    assert requests[1].url.params["start_hour"] == "2026-11-30T01:00"
    assert requests[1].url.params["end_hour"] == "2026-11-30T03:00"


def test_variable_units_and_kinds_are_explicit() -> None:
    assert {variable.value: (variable.unit, variable.kind) for variable in VARIABLES} == {
        "shortwave_radiation": ("W/m²", "mean_of_hour"),
        "direct_normal_irradiance": ("W/m²", "mean_of_hour"),
        "diffuse_radiation": ("W/m²", "mean_of_hour"),
        "direct_radiation": ("W/m²", "mean_of_hour"),
        "temperature_2m": ("°C", "instant_at_end"),
        "wind_speed_10m": ("m/s", "instant_at_end"),
        "cloud_cover": ("%", "instant_at_end"),
        "cloud_cover_low": ("%", "instant_at_end"),
        "cloud_cover_mid": ("%", "instant_at_end"),
        "cloud_cover_high": ("%", "instant_at_end"),
    }


@pytest.mark.parametrize("variable", ["shortwave_radiation", "direct_normal_irradiance"])
def test_nulls_report_the_cell_and_preserve_the_hourly_series(variable: str) -> None:
    answer = sample()
    answer["hourly"][variable][1] = None

    result = three_hours(answer, [])

    assert result.missing == (Missing(Variable(variable), START + timedelta(hours=1)),)
    assert isinstance(result, ModelSeries)
    assert result.hours[1].values[Variable(variable)] is None
    assert result.hours[0].values[Variable.SHORTWAVE_RADIATION] == 0
    assert len(result.requests) == 3


def test_forecast_preserves_cloud_cover_below_zero_and_above_one_hundred() -> None:
    answer = sample()
    answer["hourly"]["cloud_cover"][:2] = [-1, 101]

    result = three_hours(answer, [])

    assert [row.values[Variable.CLOUD_COVER] for row in result.hours[:2]] == [-1.0, 101.0]
    assert not result.missing


def test_real_units_preserve_an_entirely_null_weather_series() -> None:
    answer = sample()
    for variable in VARIABLES:
        answer["hourly"][variable.value] = [None] * len(answer["hourly"]["time"])

    result = three_hours(answer, [])

    assert [row.values for row in result.hours] == [{variable: None for variable in VARIABLES}] * 3
    assert set(result.missing) == {
        Missing(variable, row.start) for row in result.hours for variable in VARIABLES
    }


def test_forecast_preserves_negative_night_irradiance() -> None:
    answer = sample()
    answer["hourly"]["shortwave_radiation"][0] = -0.5
    answer["hourly"]["diffuse_radiation"][0] = -111

    result = three_hours(answer, [])

    assert result.hours[0].values[Variable.SHORTWAVE_RADIATION] == -0.5
    assert result.hours[0].values[Variable.DIFFUSE_RADIATION] == -111.0
    assert not result.missing


@pytest.mark.parametrize(
    ("latitude", "longitude"),
    [(91, 0), (-91, 0), (0, 181), (0, -181), (float("nan"), 0), (0, float("inf"))],
)
def test_out_of_range_and_non_finite_coordinates_are_refused(
    latitude: float, longitude: float
) -> None:
    with pytest.raises(ValueError, match="point"):
        Point(latitude, longitude)


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (START.replace(tzinfo=None), START + timedelta(hours=2)),
        (START, (START + timedelta(hours=2)).replace(tzinfo=None)),
        (START.replace(minute=1), START + timedelta(hours=2)),
        (START, START + timedelta(hours=2, microseconds=1)),
        (START, START),
        (START, START - timedelta(hours=1)),
        (START.replace(tzinfo=timezone(timedelta(hours=1))), START + timedelta(hours=2)),
    ],
)
def test_windows_require_increasing_whole_utc_hours(start: datetime, end: datetime) -> None:
    with pytest.raises(ValueError, match="hour"):
        HourWindow(start, end)
# Run once beside this change.

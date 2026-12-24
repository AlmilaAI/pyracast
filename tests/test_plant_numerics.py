import json
from datetime import UTC, datetime, timedelta
from typing import cast
from zoneinfo import ZoneInfo

import pytest

from pyracast.plants.numerics import (
    PowerInterval,
    forecast,
)

START = datetime(2026, 6, 1, tzinfo=UTC)


def test_native_clipping_precedes_hourly_aggregation() -> None:
    end = START + timedelta(hours=1)
    middle = START + timedelta(minutes=30)
    result = forecast(
        (PowerInterval(START, middle, 80), PowerInterval(middle, end, 120)),
        start=START,
        end=end,
        resolution_minutes=60,
        limit_mw=100,
    )
    assert result["energy_mwh"] == 90
    assert result["complete"] is True
    assert result["coverage_fraction"] == 1
    records = cast(list[dict[str, object]], result["intervals"])
    assert records[0]["mean_power_mw"] == 90
    assert json.loads(json.dumps(result))["model_version"] == "reference-power-transfer-v1"


def test_missing_energy_is_partial_and_not_zero() -> None:
    middle = START + timedelta(minutes=30)
    end = START + timedelta(hours=1)
    result = forecast(
        (PowerInterval(START, middle, 80), PowerInterval(middle, end, None)),
        start=START,
        end=end,
        resolution_minutes=60,
        limit_mw=None,
    )
    assert result["energy_mwh"] is None
    assert result["partial_energy_mwh"] == 40
    assert result["coverage_fraction"] == 0.5
    assert result["quality_flags"] == ["incomplete"]
    records = cast(list[dict[str, object]], result["intervals"])
    assert records[0]["mean_power_mw"] is None
    assert records[0]["energy_mwh"] is None


def test_empty_partial_overlap_and_final_short_interval() -> None:
    end = START + timedelta(minutes=90)
    result = forecast((), start=START, end=end, resolution_minutes=60, limit_mw=100)
    assert result["partial_energy_mwh"] == 0
    assert result["coverage_fraction"] == 0
    result = forecast(
        (PowerInterval(START - timedelta(hours=1), end + timedelta(hours=1), 40),),
        start=START,
        end=end,
        resolution_minutes=60,
        limit_mw=None,
    )
    assert result["energy_mwh"] == 60
    assert len(cast(list[object], result["intervals"])) == 2
    assert result["quality_flags"] == ["uniform_mean_proration"]


def test_nonfinite_computed_energy_is_rejected() -> None:
    end = START + timedelta(hours=1)
    half = START + timedelta(minutes=30)
    with pytest.raises(ValueError, match="Calculated energy must be finite"):
        forecast(
            (PowerInterval(START, half, 1.7e308), PowerInterval(half, end, 1.7e308)),
            start=START,
            end=end,
            resolution_minutes=60,
            limit_mw=None,
        )


def test_nonfinite_daily_energy_accumulation_is_rejected() -> None:
    end = START + timedelta(days=1)
    with pytest.raises(ValueError, match="Forecast total energy must be finite"):
        forecast(
            (PowerInterval(START, end, 1e308),),
            start=START,
            end=end,
            resolution_minutes=15,
            limit_mw=None,
        )


@pytest.mark.parametrize(("month", "day", "hours"), [(3, 29, 23), (10, 25, 25)])
def test_dst_energy_uses_explicit_utc_duration(month: int, day: int, hours: int) -> None:
    zone = ZoneInfo("Europe/Berlin")
    start = datetime(2026, month, day, tzinfo=zone)
    end = start + timedelta(days=1)
    result = forecast(
        (PowerInterval(start, end, 10),), start=start, end=end, resolution_minutes=60, limit_mw=100
    )
    assert result["energy_mwh"] == hours * 10
    assert len(cast(list[object], result["intervals"])) == hours


@pytest.mark.parametrize("power", [float("nan"), float("inf"), -1.0])
def test_invalid_native_power_rejected(power: float) -> None:
    end = START + timedelta(hours=1)
    with pytest.raises(ValueError, match="Power must"):
        forecast(
            (PowerInterval(START, end, power),),
            start=START,
            end=end,
            resolution_minutes=15,
            limit_mw=100,
        )


@pytest.mark.parametrize("cap", [-1, float("inf"), float("nan")])
def test_invalid_cap_rejected(cap: float) -> None:
    with pytest.raises(ValueError, match="finite and nonnegative"):
        forecast(
            (),
            start=START,
            end=START + timedelta(hours=1),
            resolution_minutes=15,
            limit_mw=cap,
        )


def test_zero_export_cap_yields_zero_energy_without_raising() -> None:
    end = START + timedelta(hours=1)
    result = forecast(
        (PowerInterval(START, end, 10.0),),
        start=START,
        end=end,
        resolution_minutes=15,
        limit_mw=0,
    )
    assert result["energy_mwh"] == 0.0
    records = cast(list[dict[str, object]], result["intervals"])
    assert all(interval["mean_power_mw"] == 0.0 for interval in records)


def test_invalid_bounds_resolution_and_overlap_rejected() -> None:
    end = START + timedelta(hours=1)
    with pytest.raises(ValueError, match="timezone-aware"):
        forecast((), start=START.replace(tzinfo=None), end=end, resolution_minutes=15, limit_mw=100)
    with pytest.raises(ValueError, match="timezone-aware"):
        forecast((), start=START, end=end.replace(tzinfo=None), resolution_minutes=15, limit_mw=100)
    with pytest.raises(ValueError, match="end must follow"):
        forecast((), start=START, end=START, resolution_minutes=15, limit_mw=100)
    with pytest.raises(ValueError, match="Resolution"):
        forecast((), start=START, end=end, resolution_minutes=30, limit_mw=100)
    with pytest.raises(ValueError, match="overlap"):
        forecast(
            (PowerInterval(START, end, 1), PowerInterval(START, end, 2)),
            start=START,
            end=end,
            resolution_minutes=15,
            limit_mw=100,
        )


def test_forecast_accepts_quarter_hours_and_refuses_30_minutes() -> None:
    end = START + timedelta(days=1)
    step = timedelta(minutes=15)
    quarters = tuple(
        PowerInterval(START + index * step, START + (index + 1) * step, float(index % 10 + 1))
        for index in range(96)
    )
    result = forecast(quarters, start=START, end=end, resolution_minutes=15, limit_mw=100)
    assert result["resolution_minutes"] == 15
    assert result["complete"] is True
    records = cast(list[dict[str, object]], result["intervals"])
    assert len(records) == 96
    assert all(
        datetime.fromisoformat(cast(str, row["end"]))
        - datetime.fromisoformat(cast(str, row["start"]))
        == step
        for row in records
    )
    expected_energy = sum(cast(float, item.power_mw) * 0.25 for item in quarters)
    assert result["energy_mwh"] == expected_energy
    assert sum(cast(float, row["energy_mwh"]) for row in records) == expected_energy
    assert "uniform_mean_proration" not in cast(list[str], result["quality_flags"])
    with pytest.raises(ValueError, match="15 or 60"):
        forecast((), start=START, end=end, resolution_minutes=30, limit_mw=100)
    with pytest.raises(ValueError, match="15 or 60"):
        forecast((), start=START, end=end, resolution_minutes=True, limit_mw=100)


@pytest.mark.parametrize(("month", "day", "quarters"), [(3, 29, 92), (10, 25, 100)])
def test_dst_quarter_forecast_emits_92_and_100_utc_intervals(
    month: int, day: int, quarters: int
) -> None:
    zone = ZoneInfo("Europe/Berlin")
    start = datetime(2026, month, day, tzinfo=zone).astimezone(UTC)
    end = datetime(2026, month, day + 1, tzinfo=zone).astimezone(UTC)
    step = timedelta(minutes=15)
    pieces = tuple(
        PowerInterval(start + index * step, start + (index + 1) * step, 12.0)
        for index in range(quarters)
    )
    result = forecast(pieces, start=start, end=end, resolution_minutes=15, limit_mw=100)
    assert result["resolution_minutes"] == 15
    records = cast(list[dict[str, object]], result["intervals"])
    assert len(records) == quarters
    starts = [datetime.fromisoformat(cast(str, row["start"])) for row in records]
    ends = [datetime.fromisoformat(cast(str, row["end"])) for row in records]
    assert len(set(starts)) == quarters
    assert starts[0] == start
    assert ends[-1] == end
    assert all(
        left_end == right_start for left_end, right_start in zip(ends[:-1], starts[1:], strict=True)
    )
    assert result["energy_mwh"] == quarters * 3.0
    assert "uniform_mean_proration" not in cast(list[str], result["quality_flags"])

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from math import copysign
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pyracast.plants.compared_hours import (
    _forecast,
    aggregate_decimal_intervals,
    decimal_interval_values,
    energy_difference,
    hourly_forecast_values,
    known_energy_difference,
    rounded_mean,
    rounded_mwh,
    rounded_sum,
)

DAY = date(2026, 12, 5)
START = datetime.combine(DAY, time.min, ZoneInfo("Europe/Istanbul")).astimezone(UTC)
HOUR = timedelta(hours=1)


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([], None),
        ([0.0, 0.0], 0.0),
        ([0.1, 0.2], 0.3),
        ([9999999999999.99], 9999999999999.99),
        ([5e12, 5e12], None),
        ([1e15], None),
        ([1e308, 1.0], None),
    ],
)
def test_hourly_error_sum_keeps_hundredths_within_its_bounds(
    values: list[float], expected: float | None
) -> None:
    total = rounded_sum(values)
    assert total == expected
    if total == 0:
        assert copysign(1, total) == 1


def _at(hour: float) -> datetime:
    return START + HOUR * hour


def _interval(start: datetime, energy: object) -> dict[str, Any]:
    return {"start": start.isoformat(), "end": (start + HOUR).isoformat(), "energy_mwh": energy}


def test_hourly_forecast_values_keep_missing_hours_and_skip_other_lengths() -> None:
    intervals = [
        _interval(_at(index), value) for index, value in enumerate((3, None, float("nan"), "3"))
    ]
    intervals.append({"start": _at(5).isoformat(), "end": _at(5.5).isoformat(), "energy_mwh": 3})
    assert hourly_forecast_values(list(reversed(intervals))) == {
        (_at(index), _at(index + 1)): value for index, value in enumerate((3.0, None, None, None))
    }


def test_hourly_forecast_values_refuse_a_repeated_hour() -> None:
    with pytest.raises(ValueError, match="overlap"):
        hourly_forecast_values([_interval(_at(12), 5), _interval(_at(12), 6)])


def test_mean_stays_finite_when_the_total_is_out_of_range() -> None:
    assert rounded_mean([1e308, 1e308, 0.0]) == 1e308 * (2 / 3)


def test_rounding_helpers_respect_custom_display_quantum() -> None:
    kwh_quantum = Decimal("0.001")
    tenth_kwh_quantum = Decimal("0.0001")
    assert rounded_mwh(0.4564, quantum=kwh_quantum) == 0.456
    assert rounded_mwh(0.4565, quantum=kwh_quantum) == 0.457
    assert rounded_mwh(0.02435, quantum=tenth_kwh_quantum) == 0.0244
    assert _forecast(10**310) is None
    assert _forecast(float("inf")) is None
    assert rounded_mean([0.001, 0.002], quantum=kwh_quantum) == 0.002
    assert rounded_sum([0.001, 0.002, 0.003], quantum=kwh_quantum) == 0.006


def test_energy_difference_accepts_float_and_decimal_inputs() -> None:
    assert energy_difference(None, 1.0) is None
    assert energy_difference(1.0, None) is None
    assert energy_difference(Decimal("2.6756"), 0.6054) == pytest.approx(2.0702)
    assert known_energy_difference(Decimal("1.236"), Decimal("1.234")) == pytest.approx(0.002)


def test_decimal_interval_edge_cases() -> None:
    assert decimal_interval_values("not-a-list") is None
    assert decimal_interval_values(["bad"]) is None
    assert decimal_interval_values([{"start": 123, "end": _at(11).isoformat()}]) is None
    assert decimal_interval_values([{"start": "bad", "end": _at(11).isoformat()}]) is None
    assert (
        decimal_interval_values([{"start": "2026-04-12T10:00:00", "end": "2026-04-12T11:00:00"}])
        is None
    )
    # Wrong-duration interval is skipped; overlapping intervals return None.
    assert decimal_interval_values(
        [
            {"start": _at(10).isoformat(), "end": _at(10.5).isoformat(), "energy_mwh": 1.0},
            {"start": _at(11).isoformat(), "end": _at(12).isoformat(), "energy_mwh": 2.0},
        ],
        resolution_minutes=60,
    ) == {(_at(11), _at(12)): Decimal("2.0")}
    assert (
        decimal_interval_values(
            [
                {"start": _at(10).isoformat(), "end": _at(11).isoformat(), "energy_mwh": 1.0},
                {"start": _at(10.5).isoformat(), "end": _at(11.5).isoformat(), "energy_mwh": 2.0},
            ],
            resolution_minutes=60,
        )
        is None
    )

    quarters = {
        (_at(10 + index * 0.25), _at(10.25 + index * 0.25)): Decimal("1.25") for index in range(4)
    }
    assert aggregate_decimal_intervals(quarters, 15, 60) == {(_at(10), _at(11)): Decimal("5.00")}
    single = {(_at(10), _at(11)): Decimal("3.0")}
    assert aggregate_decimal_intervals(single, 60, 60) == single
    partial = {
        (_at(10), _at(10.25)): Decimal("1.0"),
        (_at(10.25), _at(10.5)): Decimal("1.0"),
    }
    assert aggregate_decimal_intervals(partial, 15, 60) == {(_at(10), _at(11)): None}
    with_none = {
        (_at(10), _at(10.25)): Decimal("1.0"),
        (_at(10.25), _at(10.5)): None,
        (_at(10.5), _at(10.75)): Decimal("1.0"),
        (_at(10.75), _at(11)): Decimal("1.0"),
    }
    assert aggregate_decimal_intervals(with_none, 15, 60) == {(_at(10), _at(11)): None}
# Run once beside this change.

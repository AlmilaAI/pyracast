from datetime import UTC, date, datetime, time, timedelta
from itertools import pairwise
from math import copysign
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from pyracast.plants.compared_hours import rounded_sum
from pyracast.plants.production import NativeProductionDay, NativeSlot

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


def _slot(
    start: float,
    end: float,
    energy: float | None,
    *,
    quality: str = "valid",
    provisional: bool = False,
) -> NativeSlot:
    effective = (
        None
        if energy is None
        else {"energy_mwh": energy, "quality": quality, "provisional": provisional}
    )
    return NativeSlot(_at(start), _at(end), effective)


def _interval(start: datetime, energy: object) -> dict[str, Any]:
    return {"start": start.isoformat(), "end": (start + HOUR).isoformat(), "energy_mwh": energy}


def test_hourly_comparison_lists_daylight_and_counts_complete_values() -> None:
    from pyracast.plants.compared_hours import compared_hours, hourly_accuracy

    forecast = dict(enumerate((1, 6, 12, 18, 22, 24, 22, 16, 8, 2), start=7))
    intervals = [_interval(_at(hour), forecast.get(hour, 0)) for hour in range(24)]
    slots = (
        *(_slot(hour, hour + 1, 0) for hour in range(7)),
        _slot(7, 7.5, 0.1, quality="invalid"),
        _slot(7.5, 8, 0.4),
        *(_slot(hour, hour + 1, value) for hour, value in enumerate((7, 12, 15), start=8)),
        _slot(11, 12, 0, quality="outage"),
        _slot(12, 13, 25),
        _slot(13, 14, 21),
        _slot(14, 14.5, 8),
        _slot(14.5, 15, 9),
        _slot(15, 16, 10),
        _slot(16, 17, 2.5, provisional=True),
        *(_slot(hour, hour + 1, 0) for hour in range(17, 24)),
    )
    production = NativeProductionDay(DAY, ((_at(7 + 2 / 3), _at(17)),), None, False, slots)
    hours = compared_hours(list(reversed(intervals)), production)
    assert [hour.start for hour in hours] == [_at(index) for index in range(7, 17)]
    assert [hour.end for hour in hours] == [_at(index) for index in range(8, 18)]
    assert [hour.measured_energy_mwh for hour in hours] == [None, 7, 12, 15, 0, 25, 21, 17, 10, 2.5]
    assert [hour.predicted_energy_mwh for hour in hours] == list(forecast.values())
    assert [hour.error_mwh for hour in hours] == [None, -1, 0, 3, 22, -1, 1, -1, -2, -0.5]
    assert [hour.start for hour in hours if hour.provisional_production] == [_at(16)]
    assert hourly_accuracy(hours) == {"matched_hours": 9, "hourly_mae_mwh": 3.5}


def test_hourly_comparison_preserves_missing_values_and_requires_exact_meter_coverage() -> None:
    from pyracast.plants.compared_hours import compared_hours, hourly_accuracy

    intervals = [
        _interval(_at(index), value)
        for index, value in enumerate((3, 3, 3, 3, None, float("nan"), "3", 3, 3), start=7)
    ]
    intervals.append({"start": _at(15.5).isoformat(), "end": _at(16).isoformat(), "energy_mwh": 3})
    slots = (
        _slot(7.5, 8.5, 40, provisional=True),
        _slot(8.5, 9, 40),
        *(
            _slot(9 + quarter / 4, 9 + (quarter + 1) / 4, value)
            for quarter, value in enumerate((1, 2, 3, 4))
        ),
        _slot(10, 10.5, 5, provisional=True),
        _slot(10.5, 11, None),
        *(_slot(hour, hour + 1, 2) for hour in (11, 12, 13)),
        _slot(14, 14.25, 2),
        _slot(14.5, 15, 2),
        _slot(15, 15.5, 2),
    )
    production = NativeProductionDay(DAY, ((_at(7), _at(16)),), None, False, slots)
    hours = compared_hours(intervals, production)
    assert [hour.measured_energy_mwh for hour in hours] == [
        None,
        None,
        10,
        None,
        2,
        2,
        2,
        None,
        None,
    ]
    assert [hour.predicted_energy_mwh for hour in hours] == [3, 3, 3, 3, None, None, None, 3, 3]
    assert [hour.error_mwh for hour in hours] == [
        None,
        None,
        -7,
        None,
        None,
        None,
        None,
        None,
        None,
    ]
    assert not any(hour.provisional_production for hour in hours)
    assert hourly_accuracy(hours) == {"matched_hours": 1, "hourly_mae_mwh": 7}
    assert compared_hours(intervals, NativeProductionDay(DAY, (), None, False, slots)) == ()
    assert hourly_accuracy(()) == {"matched_hours": 0, "hourly_mae_mwh": None}


def test_hourly_comparison_matches_meter_rows_by_instant_across_a_clock_change() -> None:
    from pyracast.plants.compared_hours import compared_hours

    day = date(2026, 3, 29)
    zone = ZoneInfo("Europe/Berlin")
    start = datetime.combine(day, time.min, zone).astimezone(UTC)
    instants = [start + hour * HOUR for hour in range(24)]
    boundaries = list(pairwise(instants))
    slots = tuple(
        NativeSlot(
            begin.astimezone(zone),
            end.astimezone(zone),
            {"energy_mwh": index, "quality": "valid", "provisional": False},
        )
        for index, (begin, end) in enumerate(boundaries)
    )
    hours = compared_hours(
        [_interval(begin, index) for index, (begin, _) in enumerate(boundaries)],
        NativeProductionDay(
            day,
            ((instants[0].astimezone(zone), instants[-1].astimezone(zone)),),
            None,
            False,
            slots,
        ),
    )
    assert len(hours) == 23
    assert [hour.start for hour in hours] == instants[:-1]
    assert all(hour.error_mwh == 0 for hour in hours)


def test_hourly_comparison_rejects_repeated_daylight_intervals() -> None:
    from pyracast.plants.compared_hours import compared_hours

    production = NativeProductionDay(DAY, ((_at(12), _at(13)),), 4, True, (_slot(12, 13, 4),))
    intervals = [_interval(_at(12), 5), _interval(_at(12), 6)]

    with pytest.raises(ValueError, match="overlap"):
        compared_hours(intervals, production)


def test_hourly_average_stays_finite_when_the_total_error_is_out_of_range() -> None:
    from pyracast.plants.compared_hours import compared_hours, hourly_accuracy

    slots = (_slot(7, 8, 1e308), _slot(8, 9, 0), _slot(9, 10, 0))
    production = NativeProductionDay(DAY, ((_at(7), _at(10)),), 1e308, False, slots)
    intervals = [_interval(_at(7), 0), _interval(_at(8), 1e308), _interval(_at(9), 0)]
    hours = compared_hours(intervals, production)
    assert hourly_accuracy(hours) == {"matched_hours": 3, "hourly_mae_mwh": 1e308 * (2 / 3)}


def test_rounding_helpers_respect_custom_display_quantum() -> None:
    from decimal import Decimal

    from pyracast.plants.compared_hours import (
        ComparedHour,
        hourly_accuracy,
        rounded_mean,
        rounded_mwh,
        rounded_sum,
    )

    kwh_quantum = Decimal("0.001")
    tenth_kwh_quantum = Decimal("0.0001")
    assert rounded_mwh(0.4564, quantum=kwh_quantum) == 0.456
    assert rounded_mwh(0.4565, quantum=kwh_quantum) == 0.457
    assert rounded_mwh(0.02435, quantum=tenth_kwh_quantum) == 0.0244
    assert rounded_mean([0.001, 0.002], quantum=kwh_quantum) == 0.002
    assert rounded_sum([0.001, 0.002, 0.003], quantum=kwh_quantum) == 0.006
    hour = ComparedHour(_at(9), _at(10), 0.456, 0.452, False)
    assert hourly_accuracy([hour], quantum=kwh_quantum) == {
        "matched_hours": 1,
        "hourly_mae_mwh": 0.004,
    }

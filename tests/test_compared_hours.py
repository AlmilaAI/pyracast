from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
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
    from pyracast.plants.compared_hours import compared_hours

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
    assert sum(abs(hour.exact_error_mwh) for hour in hours if hour.exact_error_mwh is not None) == (
        Decimal("31.5")
    )


def test_hourly_comparison_preserves_missing_values_and_requires_exact_meter_coverage() -> None:
    from pyracast.plants.compared_hours import compared_hours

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
    assert [hour.exact_error_mwh for hour in hours if hour.exact_error_mwh is not None] == [
        Decimal("-7")
    ]
    assert compared_hours(intervals, NativeProductionDay(DAY, (), None, False, slots)) == ()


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
    from pyracast.plants.compared_hours import compared_hours, rounded_mean

    slots = (_slot(7, 8, 1e308), _slot(8, 9, 0), _slot(9, 10, 0))
    production = NativeProductionDay(DAY, ((_at(7), _at(10)),), 1e308, False, slots)
    intervals = [_interval(_at(7), 0), _interval(_at(8), 1e308), _interval(_at(9), 0)]
    hours = compared_hours(intervals, production)
    errors = [abs(hour.exact_error_mwh) for hour in hours if hour.exact_error_mwh is not None]
    assert len(errors) == 3
    assert rounded_mean(errors) == 1e308 * (2 / 3)


def test_rounding_helpers_respect_custom_display_quantum() -> None:
    from decimal import Decimal

    from pyracast.plants.compared_hours import (
        ComparedHour,
        _forecast,
        rounded_mean,
        rounded_mwh,
        rounded_sum,
    )

    kwh_quantum = Decimal("0.001")
    tenth_kwh_quantum = Decimal("0.0001")
    assert rounded_mwh(0.4564, quantum=kwh_quantum) == 0.456
    assert rounded_mwh(0.4565, quantum=kwh_quantum) == 0.457
    assert rounded_mwh(0.02435, quantum=tenth_kwh_quantum) == 0.0244
    assert _forecast(10**310) is None
    assert _forecast(float("inf")) is None
    assert rounded_mean([0.001, 0.002], quantum=kwh_quantum) == 0.002
    assert rounded_sum([0.001, 0.002, 0.003], quantum=kwh_quantum) == 0.006
    hour = ComparedHour(_at(9), _at(10), 0.456, 0.452, False)
    assert hour.exact_error_mwh == Decimal("-0.004")


def _quarter_interval(start: datetime, energy: object) -> dict[str, Any]:
    return {
        "start": start.isoformat(),
        "end": (start + timedelta(minutes=15)).isoformat(),
        "energy_mwh": energy,
    }


def test_quarter_hour_errors_stay_in_energy_units_without_multiplying_by_four() -> None:
    from pyracast.plants.compared_hours import ComparedHour, aggregate_decimal_intervals

    quarters = tuple(
        ComparedHour(
            _at(10 + idx * 0.25),
            _at(10 + (idx + 1) * 0.25),
            measured_energy_mwh=1.0,
            predicted_energy_mwh=1.25,
            provisional_production=False,
        )
        for idx in range(4)
    )
    assert [row.exact_error_mwh for row in quarters] == [Decimal("0.25")] * 4
    aggregated = aggregate_decimal_intervals(
        {(row.start, row.end): Decimal("1.25") for row in quarters}, 15, 60
    )
    assert aggregated == {(_at(10), _at(11)): Decimal("5.00")}


def test_quarter_comparison_matches_quarters_and_coarsens_forecast_without_splitting_meter() -> (
    None
):
    from pyracast.plants.compared_hours import compared_hours

    intervals = [_quarter_interval(_at(10 + idx * 0.25), 1.25) for idx in range(4)]
    quarter_slots = tuple(_slot(10 + idx * 0.25, 10 + (idx + 1) * 0.25, 1.0) for idx in range(4))
    quarter_day = NativeProductionDay(DAY, ((_at(10), _at(11)),), 4.0, True, quarter_slots)
    matched = compared_hours(intervals, quarter_day, resolution_minutes=15)
    assert len(matched) == 4
    assert all(row.end - row.start == timedelta(minutes=15) for row in matched)
    assert [row.error_mwh for row in matched] == [0.25, 0.25, 0.25, 0.25]

    half_slots = (_slot(10, 10.5, 2.0), _slot(10.5, 11, 2.0))
    half_day = NativeProductionDay(DAY, ((_at(10), _at(11)),), 4.0, True, half_slots)
    at_half = compared_hours(intervals, half_day, resolution_minutes=15)
    assert len(at_half) == 1
    assert at_half[0].end - at_half[0].start == HOUR
    assert at_half[0].predicted_energy_mwh == 5.0
    assert at_half[0].measured_energy_mwh == 4.0
    assert at_half[0].error_mwh == 1.0

    hour_slots = (_slot(10, 11, 4.0),)
    hour_day = NativeProductionDay(DAY, ((_at(10), _at(11)),), 4.0, True, hour_slots)
    at_hour = compared_hours(intervals, hour_day, resolution_minutes=15)
    assert len(at_hour) == 1
    assert at_hour[0].end - at_hour[0].start == HOUR
    assert at_hour[0].predicted_energy_mwh == 5.0
    assert at_hour[0].measured_energy_mwh == 4.0
    assert at_hour[0].error_mwh == 1.0


@pytest.mark.parametrize(("day", "quarters"), [(date(2026, 3, 29), 92), (date(2026, 10, 25), 100)])
def test_quarter_comparison_matches_92_and_100_dst_intervals_by_utc_instant(
    day: date, quarters: int
) -> None:
    from pyracast.plants.compared_hours import compared_hours

    zone = ZoneInfo("Europe/Berlin")
    start = datetime.combine(day, time.min, zone).astimezone(UTC)
    step = timedelta(minutes=15)
    instants = [start + index * step for index in range(quarters + 1)]
    boundaries = list(pairwise(instants))
    slots = tuple(
        NativeSlot(
            begin.astimezone(zone),
            end.astimezone(zone),
            {"energy_mwh": float(index), "quality": "valid", "provisional": False},
        )
        for index, (begin, end) in enumerate(boundaries)
    )
    intervals = [
        _quarter_interval(begin, float(index)) for index, (begin, _) in enumerate(boundaries)
    ]
    production = NativeProductionDay(
        day,
        ((instants[0].astimezone(zone), instants[-1].astimezone(zone)),),
        None,
        False,
        slots,
    )
    compared = compared_hours(intervals, production, resolution_minutes=15)
    assert len(compared) == quarters
    assert [row.start for row in compared] == instants[:-1]
    assert len({row.start for row in compared}) == quarters
    assert all(row.error_mwh == 0.0 for row in compared)


def test_quarter_forecast_coarsening_blanks_incomplete_or_missing_buckets() -> None:
    from pyracast.plants.compared_hours import compared_hours

    hour_slots = (_slot(10, 11, 4.0), _slot(11, 12, 4.0))
    hour_day = NativeProductionDay(DAY, ((_at(10), _at(12)),), 8.0, True, hour_slots)
    incomplete_and_null = [
        *(_quarter_interval(_at(10 + idx * 0.25), 1.25) for idx in range(3)),
        _quarter_interval(_at(11.0), 1.0),
        _quarter_interval(_at(11.25), None),
        _quarter_interval(_at(11.5), 1.0),
        _quarter_interval(_at(11.75), 1.0),
    ]
    coarsened = compared_hours(incomplete_and_null, hour_day, resolution_minutes=15)
    assert [row.predicted_energy_mwh for row in coarsened] == [None, None]
    assert [row.error_mwh for row in coarsened] == [None, None]

    empty_day = NativeProductionDay(DAY, ((_at(10), _at(11)),), None, False, ())
    unmatched = compared_hours(
        [_quarter_interval(_at(10 + idx * 0.25), 1.25) for idx in range(4)],
        empty_day,
        resolution_minutes=15,
    )
    assert len(unmatched) == 1
    assert unmatched[0].end - unmatched[0].start == HOUR
    assert unmatched[0].predicted_energy_mwh == 5.0
    assert unmatched[0].measured_energy_mwh is None
    assert unmatched[0].error_mwh is None


def test_quarter_forecast_aggregation_preserves_sub_wh_energy() -> None:
    from pyracast.plants.compared_hours import compared_hours, display_compared_hour

    intervals = [_quarter_interval(_at(10 + idx * 0.25), 0.000251225) for idx in range(4)]
    hour_day = NativeProductionDay(DAY, ((_at(10), _at(11)),), 0.001, True, (_slot(10, 11, 0.001),))
    [row] = compared_hours(intervals, hour_day, resolution_minutes=15)
    assert row.predicted_energy_mwh == pytest.approx(0.0010049, abs=1e-12)
    shown = display_compared_hour(row, quantum=Decimal("0.00001"))
    assert shown.measured_energy_mwh == 0.001
    assert shown.predicted_energy_mwh == 0.001
    assert shown.error_mwh == 0.0


def test_energy_difference_accepts_float_and_decimal_inputs() -> None:
    from pyracast.plants.compared_hours import energy_difference, known_energy_difference

    assert energy_difference(None, 1.0) is None
    assert energy_difference(1.0, None) is None
    assert energy_difference(Decimal("2.6756"), 0.6054) == pytest.approx(2.0702)
    assert known_energy_difference(Decimal("1.236"), Decimal("1.234")) == pytest.approx(0.002)


def test_compared_hour_unscored_and_decimal_interval_edge_cases() -> None:
    from pyracast.plants.compared_hours import (
        ComparedHour,
        aggregate_decimal_intervals,
        compared_hours,
        decimal_interval_values,
    )

    unscored = ComparedHour(_at(10), _at(11), 4.0, 5.0, False, scored=False)
    assert unscored.exact_error_mwh is None
    assert unscored.error_mwh is None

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

    q_intervals = [_quarter_interval(_at(10 + idx * 0.25), 1.25) for idx in range(4)]
    q_slots = tuple(_slot(10 + idx * 0.25, 10 + (idx + 1) * 0.25, 1.0) for idx in range(4))
    q_day = NativeProductionDay(DAY, ((_at(10), _at(11)),), 4.0, True, q_slots)
    [forced] = compared_hours(
        q_intervals,
        q_day,
        resolution_minutes=15,
        target_minutes=60,
        excluded_spans=((_at(10), _at(11)),),
    )
    assert forced.end - forced.start == HOUR
    assert forced.scored is False
    assert forced.error_mwh is None

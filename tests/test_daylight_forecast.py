from datetime import UTC, date, datetime, timedelta
from math import fsum
from typing import Any, cast

import pytest

from pyracast.local_time import local_day_bounds
from pyracast.plants.numerics import PowerInterval, forecast
from pyracast.plants.operating_limits import OperatingLimit, affected_power
from pyracast.solar import Daylight, daylight_energy_windows, daylight_window, summarize_daylight


@pytest.mark.parametrize("resolution", [15, 60])
def test_missing_night_leaves_the_daylight_generation_complete(
    resolution: int,
) -> None:
    day = date(2026, 11, 14)
    start, end = local_day_bounds(day, "Europe/Istanbul")
    daylight = daylight_window(day, "Europe/Istanbul", 37.80375, 34.460913)
    intervals = tuple(
        PowerInterval(
            start + timedelta(minutes=30 * index),
            start + timedelta(minutes=30 * (index + 1)),
            (80 if index % 2 == 0 else 120) if 14 <= index < 36 else 0,
        )
        for index in range(7, 48)
    )
    result = forecast(
        intervals,
        start=start,
        end=end,
        resolution_minutes=resolution,
        limit_mw=100,
        daylight=daylight,
    )
    summary = cast(dict[str, Any], result["daylight"])
    assert result["energy_mwh"] is None
    assert result["coverage_fraction"] == pytest.approx(41 / 48)
    assert result["partial_energy_mwh"] == 990
    assert summary["complete"] is True
    assert summary["coverage_fraction"] == 1
    assert summary["energy_mwh"] == 990


@pytest.mark.parametrize("resolution", [15, 60])
def test_night_gaps_keep_native_clipping_and_boundary_energy(resolution: int) -> None:
    start = datetime(2026, 11, 14, tzinfo=UTC)
    end = start + timedelta(days=1)
    rise, setting = start + timedelta(hours=6, minutes=15), start + timedelta(hours=17, minutes=45)
    daylight = Daylight(((rise, setting),), rise, setting, "normal")
    intervals = tuple(
        PowerInterval(
            start + timedelta(minutes=30 * index),
            start + timedelta(minutes=30 * (index + 1)),
            80 if index % 2 == 0 else 120,
        )
        for index in range(12, 36)
    )
    result = forecast(
        intervals,
        start=start,
        end=end,
        resolution_minutes=resolution,
        limit_mw=100,
        daylight=daylight,
    )
    summary = cast(dict[str, Any], result["daylight"])
    assert result["energy_mwh"] is None
    assert result["coverage_fraction"] == 0.5
    assert summary["energy_mwh"] == 1080
    assert summary["coverage_fraction"] == 1
    assert summary["duration_seconds"] == 11.5 * 3600
    assert summary["energy_scope"] == "whole_native_intervals"
    assert cast(list[dict[str, Any]], result["intervals"])[0]["mean_power_mw"] is None


@pytest.mark.parametrize("gap", [6, 12, 17])
@pytest.mark.parametrize("missing_row", [False, True])
def test_daylight_boundary_and_internal_gaps_remain_incomplete(gap: int, missing_row: bool) -> None:
    start = datetime(2026, 11, 14, tzinfo=UTC)
    rise, setting = start + timedelta(hours=6, minutes=15), start + timedelta(hours=17, minutes=45)
    daylight = Daylight(((rise, setting),), rise, setting, "normal")
    intervals = tuple(
        PowerInterval(
            start + timedelta(hours=index),
            start + timedelta(hours=index + 1),
            None if index == gap else 10,
        )
        for index in range(6, 18)
        if not (missing_row and index == gap)
    )
    result = forecast(
        intervals,
        start=start,
        end=start + timedelta(days=1),
        resolution_minutes=60,
        limit_mw=None,
        daylight=daylight,
    )
    summary = cast(dict[str, Any], result["daylight"])
    assert summary["complete"] is False
    assert summary["energy_mwh"] is None
    assert summary["partial_energy_mwh"] == 110
    assert summary["coverage_fraction"] < 1
    assert (summary["coverage_seconds"] == summary["duration_seconds"]) is not missing_row


def test_dark_intervals_touching_daylight_do_not_enter_energy_and_zero_is_valid() -> None:
    start = datetime(2026, 11, 14, tzinfo=UTC)
    rise, setting = start + timedelta(hours=6), start + timedelta(hours=18)
    daylight = Daylight(((rise, setting),), rise, setting, "normal")
    intervals = (
        PowerInterval(start, rise, 7),
        PowerInterval(rise, setting, 0),
        PowerInterval(setting, start + timedelta(days=1), 7),
    )
    result = forecast(
        intervals,
        start=start,
        end=start + timedelta(days=1),
        resolution_minutes=60,
        limit_mw=None,
        daylight=daylight,
    )
    assert result["energy_mwh"] == 84
    summary = cast(dict[str, Any], result["daylight"])
    assert summary["complete"] is True
    assert summary["energy_mwh"] == 0


def test_outage_fragments_keep_whole_native_boundary_scope() -> None:
    start = datetime(2026, 11, 14, 6, tzinfo=UTC)
    end = start + timedelta(hours=1)
    rise = start + timedelta(minutes=20)
    daylight = Daylight(((rise, end),), rise, end, "normal")
    native = (PowerInterval(start, end, 100),)
    windows = daylight_energy_windows(daylight, ((start, end),))
    pieces = affected_power(
        native,
        (OperatingLimit(start + timedelta(minutes=10), None, stopped=True),),
        normal_limit_mw=100,
    )
    result = forecast(
        pieces,
        start=start,
        end=end,
        resolution_minutes=15,
        limit_mw=None,
        daylight=daylight,
        energy_windows=windows,
    )
    summary = cast(dict[str, Any], result["daylight"])
    assert summary["complete"] is True
    assert summary["energy_mwh"] == pytest.approx(100 / 6)
    assert summary["energy_mwh"] == pytest.approx(result["energy_mwh"])


def test_unknown_outage_before_sunrise_within_native_boundary_keeps_total_missing() -> None:
    start = datetime(2026, 11, 14, 6, tzinfo=UTC)
    end = start + timedelta(hours=1)
    rise = start + timedelta(minutes=20)
    daylight = Daylight(((rise, end),), rise, end, "normal")
    windows = daylight_energy_windows(daylight, ((start, end),))
    pieces = affected_power(
        (PowerInterval(start, end, 100),),
        (OperatingLimit(start, start + timedelta(minutes=10), stopped=False),),
        normal_limit_mw=100,
    )
    result = forecast(
        pieces,
        start=start,
        end=end,
        resolution_minutes=60,
        limit_mw=None,
        daylight=daylight,
        energy_windows=windows,
    )
    summary = cast(dict[str, Any], result["daylight"])
    assert summary["coverage_fraction"] == 1
    assert summary["complete"] is False
    assert summary["energy_mwh"] is None
    assert summary["partial_energy_mwh"] == pytest.approx(100 * 5 / 6)


def test_missing_original_native_boundary_piece_does_not_become_complete() -> None:
    start = datetime(2026, 11, 14, 6, tzinfo=UTC)
    end = start + timedelta(hours=1)
    rise = start + timedelta(minutes=20)
    daylight = Daylight(((rise, end),), rise, end, "normal")
    result = forecast(
        (PowerInterval(start + timedelta(minutes=10), end, 100),),
        start=start,
        end=end,
        resolution_minutes=60,
        limit_mw=None,
        daylight=daylight,
        energy_windows=daylight_energy_windows(daylight, ((start, end),)),
    )
    summary = cast(dict[str, Any], result["daylight"])
    assert summary["coverage_fraction"] == 1
    assert summary["complete"] is False
    assert summary["energy_mwh"] is None


@pytest.mark.parametrize(
    ("day", "latitude", "hours"), [(date(2026, 3, 29), 90, 23), (date(2026, 10, 25), -90, 25)]
)
def test_polar_day_uses_elapsed_dst_hours(day: date, latitude: float, hours: int) -> None:
    start, end = local_day_bounds(day, "Europe/Berlin")
    daylight = daylight_window(day, "Europe/Berlin", latitude, 13.405)
    result = forecast(
        (PowerInterval(start, end, 3),),
        start=start,
        end=end,
        resolution_minutes=60,
        limit_mw=None,
        daylight=daylight,
    )
    summary = cast(dict[str, Any], result["daylight"])
    assert summary["status"] == "polar_day"
    assert summary["duration_seconds"] == hours * 3600
    assert summary["energy_mwh"] == 3 * hours
    assert summary["coverage_fraction"] == 1


def test_polar_night_and_unobserved_daylight_never_claim_complete_zero() -> None:
    start = datetime(2026, 12, 21, tzinfo=UTC)
    for latitude in (90, 37.80375):
        daylight = daylight_window(start.date(), "UTC", latitude, 34.460913)
        result = forecast(
            (),
            start=start,
            end=start + timedelta(days=1),
            resolution_minutes=60,
            limit_mw=None,
            daylight=daylight,
        )
        summary = cast(dict[str, Any], result["daylight"])
        assert summary["complete"] is False
        assert summary["energy_mwh"] is None
        assert summary["partial_energy_mwh"] == 0
        assert summary["coverage_fraction"] == (None if latitude == 90 else 0)


def test_midnight_crossing_daylight_counts_each_native_interval_once() -> None:
    start = datetime(2026, 6, 21, tzinfo=UTC)
    end = start + timedelta(days=1)
    daylight = daylight_window(start.date(), "UTC", 65, 25)
    assert len(daylight.windows) == 2
    result = forecast(
        (PowerInterval(start, end, 2),),
        start=start,
        end=end,
        resolution_minutes=60,
        limit_mw=None,
        daylight=daylight,
    )
    summary = cast(dict[str, Any], result["daylight"])
    assert summary["energy_mwh"] == 48
    assert summary["coverage_fraction"] == 1


def test_native_window_union_and_day_clipping_prevent_duplicate_energy() -> None:
    start = datetime(2026, 11, 14, tzinfo=UTC)
    end = start + timedelta(days=1)
    daylight = Daylight(((start, end),), None, None, "polar_day")
    windows = daylight_energy_windows(
        daylight, ((start - timedelta(hours=1), end), (start, end + timedelta(hours=1)))
    )
    assert windows == ((start - timedelta(hours=1), end + timedelta(hours=1)),)
    summary = summarize_daylight(
        daylight,
        (
            (start - timedelta(hours=2), start - timedelta(hours=1), 10),
            (start - timedelta(hours=1), end + timedelta(hours=1), 2),
        ),
        start=start,
        end=end,
        energy_windows=windows,
    )
    assert summary["energy_mwh"] == 48
    with pytest.raises(ValueError, match="finite"):
        summarize_daylight(
            daylight,
            ((start, end, 1e308),),
            start=start,
            end=end,
            energy_windows=windows,
        )


def test_hourly_forecast_and_daylight_preserve_running_piece_accumulation_order() -> None:
    start = datetime(2026, 6, 21, tzinfo=UTC)
    end = start + timedelta(days=1)
    daylight = Daylight(
        ((start + timedelta(hours=6), start + timedelta(hours=18)),),
        start + timedelta(hours=6),
        start + timedelta(hours=18),
        "normal",
    )
    hourly_powers = {
        6: 2.44,
        7: 8.12,
        8: 14.9,
        9: 31.54,
        10: 48.36,
        11: 61.8,
        12: 68.48,
        13: 63.26,
        14: 51.9,
        16: 17.0,
        17: 2.88,
    }
    split_hour = 15
    split_quarters = (21.1, 22.3, 23.7, 24.1)

    intervals: list[PowerInterval] = []
    running_day = 0.0
    hourly_energies: list[float] = []
    running_daylight = 0.0
    grouped_daylight_by_hour = 0.0
    daylight_piece_energies: list[float] = []
    for hour in range(24):
        hour_start = start + timedelta(hours=hour)
        if hour == split_hour:
            piece_energies = [power * 0.25 for power in split_quarters]
            for quarter, power in enumerate(split_quarters):
                intervals.append(
                    PowerInterval(
                        hour_start + timedelta(minutes=15 * quarter),
                        hour_start + timedelta(minutes=15 * (quarter + 1)),
                        power,
                    )
                )
            hour_energy = sum(piece_energies)
            hourly_energies.append(hour_energy)
            running_day += hour_energy
            for piece_energy in piece_energies:
                running_daylight += piece_energy
                daylight_piece_energies.append(piece_energy)
            grouped_daylight_by_hour += fsum(piece_energies)
        else:
            power = hourly_powers.get(hour, 0.0)
            intervals.append(PowerInterval(hour_start, hour_start + timedelta(hours=1), power))
            hourly_energies.append(power)
            running_day += power
            if 6 <= hour < 18:
                running_daylight += power
                grouped_daylight_by_hour += power
                daylight_piece_energies.append(power)

    # Confirm the fixture distinguishes running piece order from grouped sums in the last digit.
    assert running_day != fsum(hourly_energies)
    assert running_daylight != grouped_daylight_by_hour
    assert running_daylight != fsum(daylight_piece_energies)

    result = forecast(
        tuple(intervals),
        start=start,
        end=end,
        resolution_minutes=60,
        limit_mw=None,
        daylight=daylight,
    )
    summary = cast(dict[str, Any], result["daylight"])
    assert result["energy_mwh"] == running_day
    assert result["partial_energy_mwh"] == running_day
    assert summary["energy_mwh"] == running_daylight
    assert summary["partial_energy_mwh"] == running_daylight
# Run once beside this change.

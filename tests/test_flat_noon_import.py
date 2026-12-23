from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import NamedTuple

import pytest

from pyracast.plants.capacity import Row, assumed_array_for_mounting
from pyracast.plants.production_import_analysis import Analysis, analyse_file
from pyracast.plants.production_import_reader import read_file
from pyracast.plants.reading_checks import DayConditions, judge_readings

HOUR = timedelta(hours=1)
TRACKER = Row(1, date(2025, 1, 1), None, 14, inverter_capacity_mw=10)


class Stored(NamedTuple):
    starts_at: datetime
    ends_at: datetime
    day: date
    energy_mwh: Decimal
    quality: str


def upload(
    day: datetime,
    minutes: int,
    unit: str,
    values: str,
    *capacities: Row,
    basis: str = "ac_generation",
) -> Analysis:
    rows = [
        f"{day + timedelta(minutes=minutes * index):%Y-%m-%d %H:%M},{value}"
        for index, value in enumerate(values.split())
    ]
    return analyse_file(
        read_file("\n".join([f"time,{unit}", *rows]).encode(), "csv"),
        {"timestamp_edge": "start"},
        zone="Europe/Istanbul",
        latitude=38.4,
        longitude=28.0,
        basis=basis,
        capacities=capacities,
        cutoff=datetime(2026, 11, 9, tzinfo=UTC),
    )


def invalid(result: Analysis) -> list[str]:
    return [row.value for row in result.refused]


# Clear-sky days with 0.3 % minute noise: a 12 MWp tracker and a 100 kWp roof.
TRACKER_EXACT = (
    "0 0 0 0 0 0 0.022 1.690 5.887 7.906 8.451 8.514 8.436 8.403 8.449 8.411 8.021 6.621 2.700"
    " 0.142 0 0 0 0"
)
TRACKER_ONE_DECIMAL = "0 0 0 0 0 0 0.0 1.7 5.9 7.9 8.5 8.5 8.4 8.4 8.4 8.4 8.0 6.6 2.7 0.1 0 0 0 0"
ROOF_WHOLE_KWH = (
    "0 "
    * 30
    + "1 2 3 4 6 7 8 9 10 11 12 13 14 15 16 16 17 17 18 18 18 18 18 18 18 18 18 17 17 16 16 15 14"
    " 14 13 12 11 10 9 7 6 5 4 3 2 1" + " 0" * 20
)


@pytest.mark.parametrize(
    ("minutes", "unit", "values", "dc", "ac"),
    [
        pytest.param(60, "MWh", TRACKER_EXACT, 12, 10, id="tracker, three decimals"),
        pytest.param(60, "MWh", TRACKER_ONE_DECIMAL, 12, 10, id="tracker, one decimal"),
        pytest.param(15, "kWh", ROOF_WHOLE_KWH, 0.1, 0.08, id="roof, whole kWh"),
    ],
)
def test_equal_rounded_values_of_a_flat_noon_are_not_a_frozen_meter(
    minutes: int, unit: str, values: str, dc: float, ac: float
) -> None:
    day = datetime(2026, 4, 16) if minutes == 60 else datetime(2026, 4, 1)
    result = upload(
        day, minutes, unit, values, Row(1, date(2025, 1, 1), None, dc, inverter_capacity_mw=ac)
    )
    assert result.review["questions"] == []
    assert invalid(result) == []


# Clear-sky days of a 14 MWp tracker with 10 MW of inverters, 0.3 % minute noise, hourly MWh.
ALL_STATIONS = (
    "0 0 0 0 0 0 0.77 4.70 8.25 9.72 10.00 10.00 10.00 10.00 10.00 9.99 9.82 8.69 5.99 1.62 0.03"
    " 0 0 0"
)
EIGHT_OF_TEN_STATIONS = (
    "0 0 0 0 0 0 0.62 3.76 6.60 7.77 8.00 8.00 8.00 8.00 8.00 7.99 7.86 6.95 4.79 1.30 0.02 0 0 0"
)
STUCK_METER = (
    "0 0 0 0 0 0 0.62 3.76 5.10 5.10 5.10 5.10 5.10 5.10 8.00 7.99 7.86 6.95 4.79 1.30 0.02 0 0 0"
)


def test_inverters_at_their_limit_are_not_a_frozen_meter() -> None:
    result = upload(datetime(2026, 6, 18), 60, "MWh", ALL_STATIONS, TRACKER)
    assert result.review["questions"] == []
    assert invalid(result) == []


def test_a_fine_value_that_holds_over_noon_below_the_limit_is_frozen() -> None:
    held = upload(datetime(2026, 6, 18), 60, "MWh", EIGHT_OF_TEN_STATIONS, TRACKER)
    assert invalid(held) == ["8.00"] * 5
    two_values_show_no_step = "0 " * 9 + "8.4 " * 4 + "4.2" + " 0" * 10
    held = upload(datetime(2026, 6, 18), 60, "MWh", two_values_show_no_step, TRACKER)
    assert invalid(held) == ["8.4"] * 4


@pytest.mark.parametrize(("mounting", "frozen"), [("fixed", 4), ("tracking", 0)])
def test_a_step_that_hides_the_noon_of_a_tracker_shows_that_of_fixed_panels(
    mounting: str, frozen: int
) -> None:
    layout = (assumed_array_for_mounting(mounting),)
    plant = Row(1, date(2025, 1, 1), None, 14, inverter_capacity_mw=10, arrays=layout)
    quarter_mwh_steps = (
        "0 0 0 0 0 0 0 1.25 3.5 5.75 7.5 8.5 8.5 8.5 8.5 7.25 5.5 3.25 1.0 0 0 0 0 0"
    )
    held = upload(datetime(2026, 6, 18), 60, "MWh", quarter_mwh_steps, plant)
    assert invalid(held) == ["8.5"] * frozen


def test_a_plant_is_frozen_below_its_export_limit_and_not_at_it() -> None:
    limited = Row(1, date(2025, 1, 1), 5, 14, inverter_capacity_mw=10)
    day = datetime(2026, 6, 18)
    at_limit = "0 0 0 0 0 0 0.62 3.76 5.00 5.00 5.00 5.00 5.00 5.00 4.99 4.71 3.86 2.95 1.79 0.30"
    assert invalid(upload(day, 60, "MWh", at_limit, limited, basis="net_export")) == []
    below = at_limit.replace("5.00", "4.41").replace("4.99", "4.40").replace("4.71", "4.32")
    held = upload(day, 60, "MWh", below, limited, basis="net_export")
    assert invalid(held) == ["4.41"] * 6


def test_a_value_that_holds_and_then_jumps_stays_invalid() -> None:
    assert len(invalid(upload(datetime(2026, 6, 18), 60, "MWh", STUCK_METER, TRACKER))) == 6


def month(top_mw: dict[int, float], *capacities: Row) -> Analysis:
    """Clear days of June at 9.5 MW whose noon rises and falls, but holds the value given."""
    shape = [0.6, 3.8, 6.6, 7.8, 8.4, 8.9, 9.3, 9.5, 9.2, 8.8, 8.2, 7.0, 4.8, 1.3]
    day = [0.0] * 6 + shape + [0.0] * 4
    values = [min(power, top_mw.get(index, 9.5)) for index in range(30) for power in day]
    return upload(
        datetime(2026, 6, 1), 60, "MWh", " ".join(map(str, values)), *(capacities or (TRACKER,))
    )


@pytest.mark.parametrize("fine", [True, False])
def test_stored_readings_show_the_step_they_were_written_in(fine: bool) -> None:
    values = [*map(Decimal, (TRACKER_EXACT if fine else TRACKER_ONE_DECIMAL).split())]
    values[11:14] = [values[11]] * 3
    start = datetime(2026, 4, 15, 21, tzinfo=UTC)
    day = date(2026, 4, 16)
    rows = [
        Stored(start + index * HOUR, start + (index + 1) * HOUR, day, value, "valid")
        for index, value in enumerate(values)
    ]
    capacity = Row(1, date(2025, 1, 1), None, 12, inverter_capacity_mw=10)
    lit = ((start + 6 * HOUR, start + 20 * HOUR),)
    conditions = {day: DayConditions(capacity, 10, 10, lit)}
    faults = judge_readings({day: rows}, conditions, frozenset()).faults
    assert len(faults) == (3 if fine else 0)


def test_a_meter_frozen_at_the_top_of_its_day_is_known_by_the_days_around_it() -> None:
    assert invalid(month({})) == []
    assert invalid(month({12: 6.6})) == ["6.6"] * 10


def test_a_hazy_flat_noon_stays_valid_while_the_inverter_power_is_not_known() -> None:
    unknown_inverters = Row(1, date(2025, 1, 1), None, 14)
    assert invalid(month({12: 6.6}, unknown_inverters)) == []


def test_weeks_at_a_lower_limit_are_the_usual_peak_of_the_plant() -> None:
    assert invalid(month(dict.fromkeys(range(30), 8.0))) == []


def test_days_with_another_capacity_do_not_tell_the_usual_peak() -> None:
    larger = Row(2, date(2026, 6, 16), None, 16, inverter_capacity_mw=12)
    assert invalid(month(dict.fromkeys(range(15), 8.0), TRACKER, larger)) == []


def test_a_value_below_the_limit_that_holds_through_the_night_is_frozen() -> None:
    values = " ".join(["8.0"] * 72)
    result = upload(datetime(2026, 6, 18), 60, "MWh", values, TRACKER)
    assert set(invalid(result)) == {"8.0"}

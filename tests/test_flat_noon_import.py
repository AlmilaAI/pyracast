from datetime import UTC, date, datetime, timedelta

import pytest

from pyracast.plants.capacity import Row
from pyracast.plants.production_import_analysis import Analysis, analyse_file
from pyracast.plants.production_import_reader import read_file

TRACKER = Row(1, date(2025, 1, 1), None, 14, inverter_capacity_mw=10)


def upload(day: datetime, minutes: int, unit: str, values: str, *capacities: Row) -> Analysis:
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
        basis="ac_generation",
        capacities=capacities,
        cutoff=datetime(2026, 11, 9, tzinfo=UTC),
    )


def invalid(result: Analysis) -> list[str]:
    return [str(row.energy_mwh) for row in result.rows if row.quality == "invalid"]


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


@pytest.mark.parametrize("values", [ALL_STATIONS, EIGHT_OF_TEN_STATIONS])
def test_inverters_at_their_limit_are_not_a_frozen_meter(values: str) -> None:
    result = upload(datetime(2026, 6, 18), 60, "MWh", values, TRACKER)
    assert result.review["questions"] == []
    assert invalid(result) == []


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


def test_a_meter_frozen_at_the_top_of_its_day_is_known_by_the_days_around_it() -> None:
    assert invalid(month({})) == []
    assert invalid(month({12: 6.6})) == ["6.600000"] * 10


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
    assert set(invalid(result)) == {"8.000000"}

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pyracast.errors import DomainError
from pyracast.incidents.capacity_in_service import (
    check_capacity_change,
    check_partial_outages,
    check_whole_days,
    dated_facts_in_service,
)
from pyracast.incidents.capacity_timeline import (
    CapacityInServiceError,
    PartialOutage,
    capacity_timeline,
)
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import CapacityStation, Row
from pyracast.plants.models import MeasurementBasis

ZONE = "Europe/Istanbul"
FIRST = date(2026, 3, 8)
MONDAY = date(2026, 12, 7)
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
SITE = Row(1, FIRST, 100, 120, 10)


def at(hour: float, day: date = MONDAY, zone: str = ZONE) -> datetime:
    return local_day_bounds(day, zone)[0] + hour * HOUR


def stations(start: datetime, back: datetime | None, *numbers: int) -> PartialOutage:
    return PartialOutage(start, back, frozenset(numbers), None)


def panels(start: datetime, back: datetime | None, mwp: float) -> PartialOutage:
    return PartialOutage(start, back, frozenset(), mwp)


def by_hour(losses: Sequence[PartialOutage], hours: Sequence[float]) -> list[float]:
    timeline = capacity_timeline((SITE,), losses, ZONE)
    return [timeline.at(at(hour)).capacity.dc_mw for hour in hours]


def test_a_station_back_at_three_leaves_the_morning_loss_in_place() -> None:
    out = stations(at(0), at(15), 3, 7)
    assert by_hour([out], [-1, 0, 14, 15, 23]) == [120, 96, 96, 120, 120]


def test_overlapping_losses_combine_in_each_hour() -> None:
    losses = [
        stations(at(8), at(14), 3, 7),
        stations(at(10), at(16), 7, 9),
        panels(at(12), at(13), 80),
    ]
    assert by_hour(losses, [7, 8, 10, 12, 13, 14, 16]) == [120, 96, 84, 80, 84, 96, 120]


def inverter_ac(row: Row, *losses: PartialOutage) -> float | None:
    return capacity_timeline((row,), losses, ZONE).at(at(12)).capacity.inverter_ac_mw


def test_inverter_ac_in_service_leaves_out_the_stations_named_by_any_record() -> None:
    equal = replace(SITE, inverter_capacity_mw=110)
    unequal = replace(
        equal,
        stations=tuple(
            CapacityStation(n, ac_capacity_mw=20 if n <= 1 else 10) for n in range(1, 11)
        ),
    )
    losses = [stations(at(8), at(14), 1, 7), stations(at(10), None, 7), panels(at(9), None, 60)]

    assert inverter_ac(equal, *losses) == 88
    assert inverter_ac(unequal, *losses) == 80
    one_unknown = (replace(unequal.stations[0], ac_capacity_mw=None), *unequal.stations[1:])
    assert inverter_ac(replace(unequal, stations=one_unknown), *losses) == 80


def test_inverter_ac_in_service_is_unknown_without_a_station_out_or_its_ac() -> None:
    known = replace(SITE, inverter_capacity_mw=110)
    assert inverter_ac(known) is None
    assert inverter_ac(known, panels(at(8), at(14), 60)) is None
    assert inverter_ac(known, stations(at(14), None, 1)) is None
    assert inverter_ac(SITE, stations(at(8), None, 1)) is None


def powers(*station_ac: float | None, total: float | None = None, dc: float = 120) -> Row:
    return Row(
        1,
        FIRST,
        100,
        dc,
        len(station_ac),
        total,
        stations=tuple(
            CapacityStation(number, ac_capacity_mw=ac) for number, ac in enumerate(station_ac, 1)
        ),
    )


@pytest.mark.parametrize("row", [Row(1, FIRST, 100, 120), powers(5, 1)])
def test_inverter_ac_in_service_refuses_a_station_the_row_does_not_hold(row: Row) -> None:
    with pytest.raises(ValueError, match="not in the row's station count"):
        inverter_ac(row, stations(at(8), None, 3))


def panels_left(rows: Sequence[Row], *losses: PartialOutage, hour: float = 12) -> float:
    return capacity_timeline(rows, losses, ZONE).at(at(hour)).capacity.dc_mw


def out(*numbers: int) -> PartialOutage:
    return stations(at(0), None, *numbers)


@pytest.mark.parametrize(
    ("row", "numbers", "left"),
    [
        pytest.param(powers(5, 1), [1], 20, id="own-power"),
        pytest.param(powers(5, None, None, total=8), [2], 97.5, id="what-the-total-leaves"),
        pytest.param(powers(5, 1, None), [1], 120 * 4 / 9, id="average-without-a-total"),
        pytest.param(powers(5, 1, None, total=6), [3], 80, id="average-when-nothing-is-left"),
        pytest.param(powers(None, None, None, total=8), [2], 80, id="nothing-recorded"),
    ],
)
def test_a_station_out_takes_the_panels_of_its_recorded_power(
    row: Row, numbers: list[int], left: float
) -> None:
    assert panels_left((row,), out(*numbers)) == pytest.approx(left)


def test_the_station_powers_of_each_hour_count_during_one_outage() -> None:
    changed = replace(powers(5, 5), entry=2, first_day=MONDAY + DAY)
    grown = replace(powers(5, 5, 10, dc=240), entry=3, first_day=MONDAY + 2 * DAY)
    rows = (powers(5, 1), changed, grown)
    left = [panels_left(rows, out(1), hour=hour) for hour in (12, 36, 60)]
    assert left == pytest.approx([20, 60, 180])


def test_unequal_stations_out_together_are_taken_once_each() -> None:
    row = powers(5, 1, 2)
    assert panels_left((row,), out(1), out(1, 2)) == pytest.approx(30)
    assert panels_left((row,), out(1), panels(at(0), None, 40)) == 40
    assert panels_left((row,), out(1), panels(at(0), None, 50)) == pytest.approx(45)


@pytest.mark.parametrize(
    ("count", "station_ac", "total"),
    [(2, 0.7, 1.4), (3, 1.4, 4.2), (7, 0.1, 0.7), (28, 3.57, 99.96)],
)
def test_equal_stations_leave_the_same_figure_recorded_or_not(
    count: int, station_ac: float, total: float
) -> None:
    dc = 130.48
    unrecorded = powers(*[None] * count, total=total, dc=dc)
    recorded = powers(*[station_ac] * count, total=total, dc=dc)
    partly = powers(station_ac, *[None] * (count - 1), total=total, dc=dc)
    for lost in range(1, count):
        loss = out(*range(1, lost + 1))
        expected = dc * (count - lost) / count
        assert [panels_left((row,), loss) for row in (unrecorded, recorded, partly)] == [
            expected
        ] * 3
        assert inverter_ac(unrecorded, loss) == total * (count - lost) / count


@settings(max_examples=200)
@given(
    station_ac=st.lists(st.none() | st.floats(0.01, 500), min_size=1, max_size=12),
    total=st.none() | st.floats(0.01, 6000),
    data=st.data(),
)
def test_the_panels_left_fall_with_each_station_and_end_with_the_last(
    station_ac: list[float | None], total: float | None, data: st.DataObject
) -> None:
    row = powers(*station_ac, total=total)
    order = data.draw(st.permutations(range(1, len(station_ac) + 1)))
    left = [120.0, *(panels_left((row,), out(*order[:lost])) for lost in range(1, len(order)))]
    assert all(0 < after <= before for before, after in pairwise(left))

    stopped = capacity_timeline((row,), [out(*order)], ZONE).at(at(12)).capacity
    assert stopped.every_station_out
    with pytest.raises(CapacityInServiceError):
        _ = stopped.dc_mw


def test_changes_at_one_moment_make_one_period() -> None:
    larger = Row(2, MONDAY, 100, 150, 10)
    timeline = capacity_timeline(
        (SITE, larger), [stations(at(-24), at(0), 1), stations(at(0), None, 2)], ZONE
    )
    assert [(period.starts_at, period.capacity.dc_mw) for period in timeline.periods] == [
        (at(0, FIRST), 120),
        (at(-24), 108),
        (at(0), 135),
    ]


def test_a_repeated_clock_hour_is_two_hours_of_the_timeline() -> None:
    berlin, night = "Europe/Berlin", date(2026, 10, 25)
    second_two_oclock = at(3, night, berlin)
    timeline = capacity_timeline((SITE,), [stations(second_two_oclock, None, 1)], berlin)
    assert timeline.at(second_two_oclock - HOUR).capacity.dc_mw == 120
    assert timeline.at(second_two_oclock).capacity.dc_mw == 108


def test_a_loss_between_the_two_passes_of_a_clock_hour_keeps_both_ends() -> None:
    berlin = ZoneInfo("Europe/Berlin")
    first = datetime(2026, 10, 25, 2, tzinfo=berlin)
    timeline = capacity_timeline(
        (SITE,), [stations(first, first.replace(fold=1), 1)], "Europe/Berlin"
    )
    passes = [first.astimezone(UTC) + hour * HOUR for hour in (-1, 0, 1)]
    assert [timeline.at(moment).capacity.dc_mw for moment in passes] == [120, 108, 120]


def test_a_capacity_row_near_the_last_date_is_read_by_whole_days() -> None:
    far = Row(2, date.max - DAY, 100, 150, 10)
    facts = dated_facts_in_service((SITE, far), [], ZONE, MeasurementBasis.NET_EXPORT)
    assert [fact.first_day for fact in facts] == [FIRST, far.first_day]


def test_whole_plant_outages_mark_their_hours_and_keep_the_panels() -> None:
    timeline = capacity_timeline(
        (SITE,), [stations(at(0), None, 1)], ZONE, [(at(9.5), at(11)), (at(20), None)]
    )
    periods = [timeline.at(at(hour)) for hour in (9, 9.5, 11, 20, 90)]
    assert [period.whole_plant_out for period in periods] == [False, True, False, True, True]
    assert {period.capacity.dc_mw for period in periods} == {108}


def test_the_timeline_starts_with_the_capacity_list() -> None:
    timeline = capacity_timeline((SITE,), [panels(at(-24, FIRST), None, 90)], ZONE)
    assert timeline.at(at(0, FIRST)).capacity.dc_mw == 90
    with pytest.raises(ValueError, match="capacity list starts after"):
        timeline.at(at(-1, FIRST))


def test_readers_of_whole_days_leave_out_a_loss_of_some_hours() -> None:
    facts = dated_facts_in_service(
        (SITE,),
        [stations(at(10), at(15), 3), stations(at(10), at(63), 7)],
        ZONE,
        MeasurementBasis.NET_EXPORT,
    )
    assert [(fact.first_day, fact.dc_mw) for fact in facts] == [
        (FIRST, 120),
        (MONDAY + DAY, 108),
        (MONDAY + 2 * DAY, 120),
    ]


def test_an_inferred_return_belongs_only_to_the_systems_own_record() -> None:
    inferred = PartialOutage(
        at(0), None, frozenset({3}), None, recorded_by_system=True, inferred_return_at=at(15)
    )
    assert by_hour([inferred], [14, 15]) == [108, 120]
    with pytest.raises(ValueError, match="system's own record"):
        PartialOutage(at(0), None, frozenset({3}), None, inferred_return_at=at(15))
    with pytest.raises(ValueError, match="after the start"):
        replace(inferred, inferred_return_at=at(0))
    with pytest.raises(DomainError) as refused:
        check_partial_outages((SITE,), replace(inferred, inferred_return_at=at(15.5)), (), ZONE)
    assert refused.value.field == "ends_at"


RECOUNTED = (SITE, Row(2, MONDAY, 100, 120, 9))


@pytest.mark.parametrize(
    ("rows", "written", "others", "field", "message"),
    [
        pytest.param(
            (SITE,), stations(at(13 + 1 / 3), None, 3), (), "starts_at", "whole hour", id="start"
        ),
        pytest.param(
            (SITE,), panels(at(9), at(15.25), 90), (), "ends_at", "whole hour", id="return"
        ),
        pytest.param(
            (SITE,),
            stations(at(9), at(10), 1, 2, 3, 4, 5),
            (stations(at(0), at(12), 6, 7, 8, 9, 10),),
            "stations_out",
            "Every station would be out on 7 December 2026",
            id="every-station-out-for-one-hour",
        ),
        pytest.param(
            RECOUNTED,
            stations(at(-24), at(1), 3),
            (),
            "ends_at",
            "changes on 7 December 2026",
            id="count-changes-on-the-return-day",
        ),
    ],
)
def test_a_loss_of_some_hours_is_refused_by_name(
    rows: tuple[Row, ...],
    written: PartialOutage,
    others: tuple[PartialOutage, ...],
    field: str,
    message: str,
) -> None:
    with pytest.raises(DomainError) as refused:
        check_partial_outages(rows, written, others, ZONE)
    assert refused.value.field == field
    assert message in str(refused.value)


def test_losses_that_leave_a_station_in_every_hour_are_accepted() -> None:
    morning = stations(at(6), at(12), 1, 2, 3, 4, 5)
    afternoon = stations(at(12), at(18), 6, 7, 8, 9, 10)
    check_partial_outages((SITE,), afternoon, (morning,), ZONE)
    check_partial_outages(RECOUNTED, stations(at(-24), at(0), 3), (), ZONE)


def test_a_capacity_change_meets_a_loss_in_its_last_hours() -> None:
    returning = stations(at(-24), at(1), 3)
    with pytest.raises(DomainError) as refused:
        check_capacity_change((SITE,), RECOUNTED, (returning,), ZONE)
    assert refused.value.field == "inverter_station_count"
    check_capacity_change((SITE,), RECOUNTED, (stations(at(-24), at(0), 3),), ZONE)


@pytest.mark.parametrize(
    ("written", "field"),
    [(stations(at(9), None, 3), "starts_at"), (panels(at(0), at(15), 90), "ends_at")],
)
def test_records_of_single_hours_stay_closed(written: PartialOutage, field: str) -> None:
    with pytest.raises(DomainError) as refused:
        check_whole_days(written, ZONE)
    assert refused.value.field == field
    assert "Choose whole days" in str(refused.value)

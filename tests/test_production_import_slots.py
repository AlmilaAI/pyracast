from collections import Counter
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from itertools import pairwise

import pytest
from openpyxl import Workbook

from pyracast.plants.capacity import Row
from pyracast.plants.production_import_analysis import Analysis, analyse_file
from pyracast.plants.production_import_reader import FileRefused, read_file

MAY = datetime(2026, 5, 1)
DAY = timedelta(days=1)


def analyse(
    data: str | bytes, kind: str = "csv", zone: str = "Europe/Istanbul", **answers: str
) -> Analysis:
    return analyse_file(
        read_file(data.encode() if isinstance(data, str) else data, kind),
        answers,
        zone=zone,
        latitude=40,
        longitude=29,
        basis="net_export",
        capacities=(Row(1, date(2025, 1, 1), 10, 12),),
        cutoff=datetime(2026, 11, 9, tzinfo=UTC),
    )


def day(start: datetime, minutes: int, first: float = 0, last: float = 24) -> list[datetime]:
    """Starts of a day's intervals between two clock hours."""
    return [
        start + timedelta(minutes=minute)
        for minute in range(int(first * 60), int(last * 60), minutes)
    ]


def power_mw(moment: datetime) -> float:
    lit = 6 <= moment.hour < 20
    return 1 + moment.hour % 7 if lit else 0


def power_file(moments: Iterable[datetime]) -> str:
    return "\n".join(["time,kW", *(f"{m},{1000 * power_mw(m):.0f}" for m in moments)])


def lengths(result: Analysis) -> dict[date, Counter[int]]:
    found: dict[date, Counter[int]] = {}
    for row in result.rows:
        found.setdefault(row.day, Counter())[int(row.length / timedelta(minutes=1))] += 1
    return found


@pytest.mark.parametrize("edge", ["start", "end"])
@pytest.mark.parametrize("steps", [(60, 15), (15, 60), (15, 60, 15), (60, 60, 15, 15, 15)])
def test_each_day_is_read_at_its_own_step(steps: tuple[int, ...], edge: str) -> None:
    rows = ["time,kW"]
    for index, minutes in enumerate(steps):
        for start in day(MAY + index * DAY, minutes):
            named = start + timedelta(minutes=minutes) if edge == "end" else start
            rows.append(f"{named},{1000 * power_mw(start):.0f}")
    result = analyse("\n".join(rows), timestamp_edge=edge)
    assert result.refused == []
    assert lengths(result) == {
        (MAY + index * DAY).date(): Counter({minutes: 1440 // minutes})
        for index, minutes in enumerate(steps)
    }
    # Every day produced the same, whatever its step.
    assert {
        sum((r.energy_mwh for r in result.rows if r.day == found), Decimal())
        for found in lengths(result)
    } == {Decimal(sum(power_mw(h) for h in day(MAY, 60)))}
    review = result.review
    assert (review["interval_minutes"], review["interval_lengths"]) == (None, [15, 60])
    assert (review["gap_intervals"], review["incomplete_hours"]) == (0, 0)


def test_one_step_keeps_naming_the_interval_of_the_file() -> None:
    review = analyse(power_file(day(MAY, 15)), timestamp_edge="start").review
    assert review["interval_minutes"] == 15
    assert "interval_lengths" not in review


@pytest.mark.parametrize("sparse", [(10, 11), (10, 10.5, 11), (10,)])
def test_a_quarter_hour_day_with_few_readings_stays_a_day_with_gaps(
    sparse: tuple[float, ...],
) -> None:
    few = [MAY + DAY + timedelta(hours=hour) for hour in sparse]
    result = analyse(power_file([*day(MAY, 15), *few]), timestamp_edge="start")
    assert result.review["interval_minutes"] == 15
    assert result.review["gap_intervals"] == 96 - len(few)


def test_missing_time_is_counted_at_the_step_of_its_day() -> None:
    moments = [*day(MAY, 60, 0, 20), *day(MAY + 2 * DAY, 15, 1)]
    review = analyse(power_file(moments), timestamp_edge="start").review
    # Four hours, a day of quarter-hours without a reading, and one hour of quarter-hours.
    assert review["gap_intervals"] == 4 + 96 + 4
    assert review["incomplete_hours"] == 4 + 24 + 1


def test_a_day_that_mixes_steps_is_named() -> None:
    mixed = [*day(MAY + DAY, 60, 0, 20), *day(MAY + DAY, 15, 20)]
    with pytest.raises(FileRefused, match="unsupported_interval") as refused:
        analyse(power_file([*day(MAY, 60), *mixed, *day(MAY + 2 * DAY, 15)]))
    assert refused.value.mixed_days == [date(2026, 5, 2)]


@pytest.mark.parametrize("hours", [(10, 10.25, 11, 12), (10, 10.25), (10, 10.5)])
def test_a_stray_time_on_a_short_hourly_day_is_refused_alone(hours: tuple[float, ...]) -> None:
    few = [MAY + DAY + timedelta(hours=hour) for hour in hours]
    result = analyse(power_file([*day(MAY, 60), *few]), timestamp_edge="start")
    assert result.review["refused_by_reason"] == {"off_grid_timestamp": 1}
    assert lengths(result)[date(2026, 5, 2)] == Counter({60: len(few) - 1})


@pytest.mark.parametrize("readings", [3, 4])
def test_a_short_day_that_repeats_a_finer_step_is_read_at_it(readings: int) -> None:
    few = day(MAY + DAY, 15, 10, 11)[:readings]
    result = analyse(power_file([*day(MAY, 60), *few]), timestamp_edge="start")
    assert (result.refused, lengths(result)[date(2026, 5, 2)]) == ([], Counter({15: readings}))


@pytest.mark.parametrize(
    "mixed",
    [
        [*day(MAY, 15, 8, 8.5), *day(MAY, 30, 8.5, 9), *day(MAY, 60, 9, 12)],
        [*day(MAY, 15, 0, 1), *day(MAY, 60, 1, 6)],
        [*day(MAY, 60, 0, 5), *day(MAY, 15, 5, 6.25)],
    ],
)
def test_a_day_with_as_many_quarters_as_hours_is_named(mixed: list[datetime]) -> None:
    with pytest.raises(FileRefused, match="unsupported_interval") as refused:
        analyse(power_file(mixed))
    assert refused.value.mixed_days == [date(2026, 5, 1)]


def test_the_day_a_plant_changes_from_hours_to_quarters_is_named() -> None:
    changed = [*day(MAY + DAY, 60, 0, 12), *day(MAY + DAY, 15, 12)]
    with pytest.raises(FileRefused, match="unsupported_interval") as refused:
        analyse(power_file([*day(MAY, 60), *changed, *day(MAY + 2 * DAY, 15)]))
    assert refused.value.mixed_days == [date(2026, 5, 2)]


def written_file(*rows: tuple[str, str, float]) -> str:
    return "\n".join(["Start,End,Actual (MWh)", *(f"{s},{e},{v}" for s, e, v in rows)])


def test_written_ends_allow_both_steps_inside_a_day() -> None:
    result = analyse(
        written_file(
            ("2026-05-01 10:00", "2026-05-01 11:00", 4),
            ("2026-05-01 11:00", "2026-05-01 11:15", 1),
            ("2026-05-01 11:15", "2026-05-01 11:30", 1.5),
            ("2026-05-01 11:30", "2026-05-01 11:45", 1.25),
            ("2026-05-01 11:45", "2026-05-01 12:00", 1.75),
            ("2026-05-01 12:00", "2026-05-01 13:00", 5),
        )
    )
    assert result.refused == []
    assert [float(r.energy_mwh) for r in result.rows] == [4, 1, 1.5, 1.25, 1.75, 5]
    assert result.review["incomplete_hours"] == 21


def test_a_spike_needs_neighbours_of_its_own_length() -> None:
    clocks = ("11:00", "11:15", "11:30", "12:00", "13:00", "13:30")
    energies = (0.25, 0.25, 4, 1, 0.5)
    rows = [
        (f"2026-05-01 {start}", f"2026-05-01 {end}", energy)
        for (start, end), energy in zip(pairwise(clocks), energies, strict=True)
    ]
    assert "spike" not in analyse(written_file(*rows)).review["findings"]


def test_an_hour_written_over_its_own_quarters_is_named() -> None:
    with pytest.raises(FileRefused, match="unsupported_interval") as refused:
        analyse(
            written_file(
                ("2026-05-01 10:00", "2026-05-01 11:00", 4),
                ("2026-05-02 10:00", "2026-05-02 11:00", 4),
                ("2026-05-02 10:30", "2026-05-02 10:45", 1),
            )
        )
    assert refused.value.mixed_days == [date(2026, 5, 2)]


@pytest.mark.parametrize("hour", [10, 14])
def test_an_off_grid_row_neither_mixes_a_day_nor_names_a_length(hour: int) -> None:
    result = analyse(
        written_file(
            ("2026-05-01 10:00", "2026-05-01 11:00", 4),
            (f"2026-05-01 {hour}:05", f"2026-05-01 {hour}:20", 1),
            ("2026-05-01 11:00", "2026-05-01 12:00", 5),
        )
    )
    assert result.review["refused_by_reason"] == {"off_grid_timestamp": 1}
    assert result.review["interval_minutes"] == 60
    assert "interval_lengths" not in result.review


def test_the_unit_follows_the_power_of_each_step() -> None:
    rows = ["time,production"]
    for start, minutes in ((MAY, 60), (MAY + DAY, 15)):
        rows += [f"{m},{1.2 * power_mw(m) * minutes / 60}" for m in day(start, minutes)]
    (option,) = analyse("\n".join(rows)).review["column_options"]
    assert (option["inferred_unit"], option["unit_choices"]) == ("", ["MW", "MWh"])


def test_a_value_stuck_through_a_change_of_step_is_judged_on_each_day() -> None:
    moments = [*day(MAY, 60), *day(MAY + DAY, 15)]
    rows = ["time,MW", *(f"{m},{2.5 if 10 <= m.hour < 16 else power_mw(m)}" for m in moments)]
    review = analyse("\n".join(rows), timestamp_edge="start").review
    assert review["findings"]["frozen"] == {
        "count": 6 + 24,
        "days": 2,
        "first_days": ["2026-05-01", "2026-05-02"],
    }


def test_light_keeps_the_step_of_its_day() -> None:
    moments = [*day(MAY, 60), *day(MAY + DAY, 15)]
    rows = [
        "Tarih,Uretim (kW),Isinim (W/m2)",
        *(f"{m},{1000 * power_mw(m):.0f},{100 * power_mw(m) + m.minute}" for m in moments),
    ]
    (found,) = analyse("\n".join(rows), timestamp_edge="start").sensors
    assert Counter(r.minutes for r in found.readings) == {60: 24, 15: 96}


@pytest.mark.parametrize("empty", ["Yedek (kW)", "Durum", "Kaynak"])
def test_an_empty_column_asks_nothing_and_refuses_nothing(empty: str) -> None:
    rows = [f"time,kW,{empty}", *(f"{m},{1000 * power_mw(m):.0f}," for m in day(MAY, 60))]
    result = analyse("\n".join(rows), timestamp_edge="start")
    assert result.review["questions"] == []
    assert (len(result.rows), result.refused) == (24, [])


def test_a_sheet_that_starts_in_its_second_column_is_read() -> None:
    book = Workbook()
    sheet = book.worksheets[0]
    sheet.append([None, "Tarih", None, "kW"])
    for moment in day(MAY, 60):
        sheet.append([None, moment, None, 1000 * power_mw(moment)])
    buffer = BytesIO()
    book.save(buffer)
    assert len(analyse(buffer.getvalue(), "xlsx", timestamp_edge="start").rows) == 24
    sheet["C5"] = 7
    buffer = BytesIO()
    book.save(buffer)
    with pytest.raises(FileRefused, match="column_without_heading"):
        read_file(buffer.getvalue(), "xlsx")


def test_dates_as_turkish_excel_writes_them_are_read() -> None:
    result = analyse(
        "Tarih;kW\n1.05.2026 9:00;1500,5\n01.05.2026 10:00;2500,25\n1.5.2026 11:00:00;3000\n",
        timestamp_edge="start",
    )
    assert [(r.starts_at.hour, float(r.energy_mwh)) for r in result.rows] == [
        (6, 1.5005),
        (7, 2.50025),
        (8, 3),
    ]


def test_an_hour_written_twice_at_a_clock_change_costs_only_that_hour() -> None:
    sunday = datetime(2026, 10, 25)
    moments = [*day(sunday - DAY, 60), *day(sunday, 15, 0, 3), *day(sunday, 15, 2)]
    result = analyse(power_file(moments), zone="Europe/Berlin", timestamp_edge="start")
    assert result.review["refused_by_reason"] == {"ambiguous_local_time": 8}
    assert len(result.rows) == 24 + 100 - 8


@pytest.mark.parametrize("minutes", [5, 10, 20])
def test_a_logger_finer_than_quarter_hours_is_refused_with_its_days(minutes: int) -> None:
    moments = [*day(MAY, 60), *day(MAY + DAY, minutes)]
    with pytest.raises(FileRefused, match="unsupported_interval") as refused:
        analyse(power_file(moments), timestamp_edge="end")
    assert refused.value.mixed_days == [date(2026, 5, 2)]


def test_light_every_five_minutes_leaves_hourly_production_alone() -> None:
    rows = ["Tarih,Uretim (kW),Isinim (W/m2)"]
    for m in day(MAY, 5):
        power = f"{1000 * power_mw(m):.0f}" if m.minute == 0 else ""
        rows.append(f"{m},{power},{100 * power_mw(m) + m.minute}")
    result = analyse("\n".join(rows), timestamp_edge="start")
    assert lengths(result) == {date(2026, 5, 1): Counter({60: 24})}
    (light,) = result.sensors
    assert {reading.minutes for reading in light.readings} == {15}

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from pyracast.plants.capacity import OtherGenerationSpec, Row, StorageSpec

PLANT = Row(1, date(2025, 1, 1), 14, 16)


def analyse(
    text: str,
    capacity: Row = PLANT,
    *,
    capacities: tuple[Row, ...] = (),
    **answers: str,
) -> Any:
    from pyracast.plants.production_import_analysis import analyse_file
    from pyracast.plants.production_import_reader import read_file

    return analyse_file(
        read_file(text.encode(), "csv"),
        answers,
        zone="Europe/Istanbul",
        latitude=40,
        longitude=29,
        basis="net_export",
        capacities=capacities or (capacity,),
        cutoff=datetime(2026, 11, 9, tzinfo=UTC),
    )


def test_power_is_converted_exactly_and_ambiguous_units_are_reviewed() -> None:
    from pyracast.energy import interval_energy_to_mwh, quantize_interval_energy_mwh

    assert interval_energy_to_mwh(Decimal(4000), "kW", 15) == Decimal(1)
    assert interval_energy_to_mwh(Decimal("1.23456"), "MW", 30) == Decimal("0.61728")
    assert interval_energy_to_mwh(Decimal("1234.56"), "kWh", 60) == Decimal("1.23456")
    assert quantize_interval_energy_mwh(Decimal("127.17"), "kW", 15) == Decimal("0.031793")
    text = "time,power\n2026-05-01 11:00,12000\n2026-05-01 12:00,11000\n"
    result = analyse(text)
    option = result.review["column_options"][0]
    assert set(option["unit_choices"]) == {"kW", "kWh"}
    assert option["example_producing_row"]["start"] != option["example_producing_row"]["end"]
    assert analyse(text.replace("power", "MW")).review["questions"]
    assert (
        analyse(text, Row(1, date(2025, 1, 1), 0, 14)).review["refusal_code"]
        == "zero_power_ceiling"
    )
    assert analyse(text.replace("12000", "9999999")).review["refusal_code"] == "no_unit_fits"


def test_review_distinguishes_capacity_fit_from_a_possible_unit() -> None:
    review = analyse(
        "time,Generation,Low kW,Too high\n"
        "2026-05-01 11:00,12000,0.1,90000\n"
        "2026-05-01 12:00,11000,0.2,80000\n"
    ).review
    assert review["questions"] == ["column", "timestamp_edge"]
    generation, low, high = review["column_options"]
    assert generation["unit_choices"] == ["kW", "kWh"]
    assert low["inferred_unit"] == "kW"
    assert high["refusal_code"] == "no_unit_fits"
    assert [c["fits_capacity"] for c in review["column_options"]] == [True, False, False]


def test_review_covers_local_calendar_days_including_gaps_and_midnight_ends() -> None:
    text = (
        "time,MW\n2026-05-01 00:15,1\n2026-05-01 00:30,2\n2026-05-03 23:45,3\n2026-05-04 00:00,4\n"
    )
    assert analyse(text).review["period"] == {
        "first_day": "2026-05-01",
        "last_day": "2026-05-04",
        "days": 4,
    }
    assert analyse(text, timestamp_edge="end").review["period"] == {
        "first_day": "2026-05-01",
        "last_day": "2026-05-03",
        "days": 3,
    }


def test_local_end_stamps_and_decimal_comma_give_the_same_intervals() -> None:
    start = analyse(
        "time;kW\n01.05.2026 23:30;1.234,56\n01.05.2026 23:45;12000\n", timestamp_edge="start"
    )
    end = analyse(
        "time,kW\n2026-05-01 23:45,1234.56\n2026-05-02 00:00,12000\n", timestamp_edge="end"
    )
    assert len(start.rows) == len(end.rows) == 2
    assert [(r.starts_at, r.energy_mwh) for r in start.rows] == [
        (r.starts_at, r.energy_mwh) for r in end.rows
    ]
    assert end.rows[-1].ends_at == datetime(2026, 5, 1, 21, tzinfo=UTC)
    assert start.review["night_zeroed"] == 2


def test_sun_alignment_precedes_cleaning_and_removes_a_positive_baseline() -> None:
    def days(shift: int) -> str:
        rows = ["time,kW"]
        for i in range(96 * 4):
            stamp = datetime(2026, 5, 1) + timedelta(minutes=15 * i)
            power = 200 if 9 <= (stamp.hour - shift) % 24 < 17 else 19
            rows.append(f"{stamp},{power}")
        return "\n".join(rows)

    capacity = Row(1, date(2025, 1, 1), 0.3, 0.4)
    assert analyse(days(0), capacity, timestamp_edge="start").review["night_zeroed"] > 0
    assert analyse(days(-3), capacity, timestamp_edge="start").review["refusal_code"] == (
        "sun_offset_exceeded"
    )


def test_short_bursts_do_not_establish_a_daylight_offset() -> None:
    rows = ["time,kW"]
    for day in range(1, 4):
        for minute, power in zip((0, 15, 30, 45), (8000, 9000, 9500, 8500), strict=True):
            rows.append(f"2026-05-{day:02d} 09:{minute:02d},{power}")
    result = analyse("\n".join(rows), timestamp_edge="start")
    assert result.review["warnings"] == ["sun_check_skipped"]
    assert len(result.rows) == 12


def test_only_solar_nights_are_zero_and_only_daylight_can_freeze() -> None:
    rows = ["time,kW"]
    for i in range(96):
        power = (
            -100
            if i == 0
            else 15
            if i < 26
            else 3000
            if 36 <= i < 48
            else 0
            if i < 36
            else 13440
            if i < 60
            else -56
            if i == 60
            else -84
            if i == 61
            else 0
        )
        rows.append(f"2026-05-01 {i // 4:02d}:{15 * (i % 4):02d},{power}")
    text = "\n".join(rows)
    result = analyse(text, timestamp_edge="start")
    assert result.review["night_zeroed"] > 1
    assert result.review["daylight_rest_zeroed"] == 1
    assert result.review["findings"]["frozen"]["count"] == 12
    assert result.review["refused_by_reason"] == {"below_zero": 1}
    assert result.rows[0].energy_mwh == 0
    assert result.rows[50].quality == "valid"
    for storage, other in ((True, False), (False, True)):
        row = Row(
            1,
            date(2025, 1, 1),
            14,
            16,
            storage=StorageSpec(storage),
            other_generation=OtherGenerationSpec(other),
        )
        result = analyse(text, row, timestamp_edge="start")
        assert result.review["night_zeroed"] == 0
        assert result.review["refused_by_reason"] == {"below_zero": 2}
        assert result.rows[0].energy_mwh > 0


def test_import_quantizes_exact_decimals_half_away_from_zero_and_normalizes_negative_zero() -> None:
    text = "\n".join(
        [
            "time,kW",
            "2026-05-01 10:00,127.17",
            "2026-05-01 10:15,0.006",
            "2026-05-01 10:30,0.0016",
            "2026-05-01 10:45,-0.0",
            "2026-05-01 11:00,3647.07",
            "2026-05-01 11:15,3647.03",
            "2026-05-01 11:30,3647.05",
            "2026-05-01 11:45,3647.09",
        ]
    )
    result = analyse(text, timestamp_edge="start", unit="kW")
    energies = [row.energy_mwh for row in result.rows]
    assert all(isinstance(value, Decimal) for value in energies)
    assert energies == [
        Decimal("0.031793"),
        Decimal("0.000002"),
        Decimal("0.000000"),
        Decimal("0.000000"),
        Decimal("0.911768"),
        Decimal("0.911758"),
        Decimal("0.911763"),
        Decimal("0.911773"),
    ]
    assert not energies[3].is_signed()

    overflow_rows = ["Start,End,Actual (MWh)"]
    for day_offset in range(25):
        day_str = (date(2026, 5, 1) + timedelta(days=day_offset)).isoformat()
        overflow_rows.append(f"{day_str} 10:00,{day_str} 11:00,4")
        overflow_rows.append(f"{day_str} 11:00,{day_str} 12:00,5")
    overflow_rows.append("2026-05-26 10:00,2026-05-26 11:00,1000000000")
    overflow_rows.append("2026-05-26 11:00,2026-05-26 12:00,-1000000000")
    overflow_result = analyse("\n".join(overflow_rows), unit="MWh")
    assert overflow_result.review["refused_by_reason"] == {
        "exceeds_capacity": 1,
        "below_zero": 1,
    }


def _xlsx_with_raw_numeric_xml(raw_value_xml: str) -> bytes:
    from io import BytesIO
    from zipfile import ZipFile

    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.append(["Start", "End", "Actual (kWh)"])
    sheet.append(["2026-05-01 10:00", "2026-05-01 11:00", 1.1])
    raw = BytesIO()
    book.save(raw)

    patched = BytesIO()
    with ZipFile(BytesIO(raw.getvalue())) as src, ZipFile(patched, "w") as dst:
        for info in src.infolist():
            content = src.read(info.filename)
            if info.filename == "xl/worksheets/sheet1.xml":
                xml_text = content.decode("utf-8")
                assert "<v>1.1</v>" in xml_text
                content = xml_text.replace("<v>1.1</v>", f"<v>{raw_value_xml}</v>", 1).encode(
                    "utf-8"
                )
            dst.writestr(info, content)
    return patched.getvalue()


def test_workbook_numeric_cells_use_shortest_double_text_while_csv_keeps_exact_text() -> None:
    from pyracast.plants.production_import_analysis import analyse_file
    from pyracast.plants.production_import_reader import number, read_file

    capacity = Row(1, date(2025, 1, 1), 14, 16)
    cutoff = datetime(2026, 11, 9, tzinfo=UTC)
    short_book = _xlsx_with_raw_numeric_xml("1.1")
    long_book = _xlsx_with_raw_numeric_xml("1.1000000000000001")

    short_result = analyse_file(
        read_file(short_book, "xlsx"),
        {"unit": "kWh"},
        zone="Europe/Istanbul",
        latitude=40,
        longitude=29,
        basis="net_export",
        capacities=(capacity,),
        cutoff=cutoff,
    )
    long_result = analyse_file(
        read_file(long_book, "xlsx"),
        {"unit": "kWh"},
        zone="Europe/Istanbul",
        latitude=40,
        longitude=29,
        basis="net_export",
        capacities=(capacity,),
        cutoff=cutoff,
    )
    assert [row.energy_mwh for row in short_result.rows] == [Decimal("0.001100")]
    assert [row.energy_mwh for row in long_result.rows] == [Decimal("0.001100")]

    csv_text = "Start,End,Actual (kWh)\n2026-05-01 10:00,2026-05-01 11:00,1.2344999999999999\n"
    csv_table = read_file(csv_text.encode(), "csv")
    assert number(csv_table.rows[0].cells[2], csv_table.decimal_comma) == Decimal(
        "1.2344999999999999"
    )
    csv_result = analyse(csv_text, unit="kWh")
    assert [row.energy_mwh for row in csv_result.rows] == [Decimal("0.001234")]


def test_unit_heuristic_refuses_finite_values_whose_capacity_ratio_overflows() -> None:
    small_plant = Row(1, date(2025, 1, 1), 0.03, 0.03)
    huge = "1" + "0" * 308

    single_day = analyse(
        f"time,power\n2026-05-01 11:00,{huge}\n2026-05-01 12:00,10\n",
        small_plant,
        timestamp_edge="start",
    )
    assert single_day.review["refusal_code"] == "no_unit_fits"
    assert single_day.rows == []

    two_days = analyse(
        f"time,power\n2026-05-01 11:00,{huge}\n2026-05-01 12:00,10\n"
        f"2026-05-02 11:00,{huge}\n2026-05-02 12:00,10\n",
        small_plant,
        timestamp_edge="start",
    )
    assert two_days.review["refusal_code"] == "no_unit_fits"
    assert two_days.rows == []


def production_file(hourly_mw: dict[int, float], *, minutes: int) -> str:
    """MW from 1 May 2026, zero at night and changing by day except in the hours given."""
    rows = ["time,MW"]
    for index in range(72 * 60 // minutes):
        stamp = datetime(2026, 5, 1) + timedelta(minutes=minutes * index)
        hour = index * minutes // 60
        lit = 6 <= stamp.hour < 20
        rows.append(f"{stamp},{hourly_mw.get(hour, 1 + index % 7 / 10 if lit else 0)}")
    return "\n".join(rows)


PLANT_14_MW_AC = Row(1, date(2025, 1, 1), 14, 16, inverter_capacity_mw=14)


def held(first: int, last: int, power_mw: float) -> dict[int, float]:
    return dict.fromkeys(range(first, last), power_mw)


def standing_and_frozen(review: dict[str, Any]) -> tuple[int, int]:
    return review["standing_still"], review["findings"].get("frozen", {"count": 0})["count"]


def reviewed(hourly_mw: dict[int, float], *, minutes: int = 60) -> tuple[int, int]:
    text = production_file(hourly_mw, minutes=minutes)
    review = analyse(text, PLANT_14_MW_AC, timestamp_edge="start").review
    return standing_and_frozen(review)


@pytest.mark.parametrize("minutes", [15, 60])
def test_a_small_constant_daylight_reading_is_production_of_a_standing_plant(minutes: int) -> None:
    text = production_file(held(9, 17, 0.049), minutes=minutes)
    result = analyse(text, PLANT_14_MW_AC, timestamp_edge="start")
    values = 8 * 60 // minutes
    assert standing_and_frozen(result.review) == (values, 0)
    stood = [row for row in result.rows if row.energy_mwh == Decimal("0.049") * minutes / 60]
    assert [row.quality for row in stood] == ["valid"] * values


@pytest.mark.parametrize("minutes", [15, 60])
def test_a_constant_reading_from_half_a_percent_of_ac_capacity_is_frozen(minutes: int) -> None:
    values = 8 * 60 // minutes
    assert reviewed(held(9, 17, 0.069996), minutes=minutes) == (values, 0)
    assert reviewed(held(9, 17, 0.07), minutes=minutes) == (0, values)


def test_the_capacity_of_each_day_decides_what_stands_still() -> None:
    text = production_file(held(9, 17, 0.049) | held(33, 41, 0.049), minutes=60)
    capacities = (
        Row(1, date(2025, 1, 1), 14, 16, inverter_capacity_mw=8),
        Row(2, date(2026, 5, 2), 14, 16, inverter_capacity_mw=14),
    )
    result = analyse(text, capacities=capacities, timestamp_edge="start")
    assert {row.day for row in result.rows if row.quality == "invalid"} == {date(2026, 5, 1)}
    assert standing_and_frozen(result.review) == (8, 8)


def test_a_reading_just_under_half_a_percent_stands_whatever_the_capacity_rounds_to() -> None:
    capacity = Row(1, date(2025, 1, 1), 13.33326, 16, inverter_capacity_mw=13.33326)
    text = production_file(held(9, 17, 0.066666), minutes=60)
    assert analyse(text, capacity, timestamp_edge="start").review["standing_still"] == 8


@pytest.mark.parametrize(
    ("hourly_mw", "expected"),
    [
        pytest.param(held(9, 20, 0.049) | held(30, 41, 0.049), (22, 0), id="zero at night"),
        pytest.param(
            held(9, 20, 0.049) | held(20, 30, -0.014) | held(30, 41, 0.049),
            (22, 0),
            id="own use at night",
        ),
        pytest.param(held(19, 55, 0.049), (14, 0), id="last value repeated at night"),
        pytest.param(held(9, 41, 0.049), (0, 22), id="held by a stopped logger"),
        pytest.param(held(9, 65, 0.049), (0, 36), id="logger stopped for days"),
    ],
)
def test_the_night_between_tells_a_stopped_logger_from_a_standing_plant(
    hourly_mw: dict[int, float], expected: tuple[int, int]
) -> None:
    assert reviewed(hourly_mw) == expected


def test_dawn_and_dusk_alone_say_nothing_about_a_standing_plant() -> None:
    assert reviewed(held(3, 8, 0.049) | held(18, 24, 0.049)) == (0, 0)


def findings(text: str, capacity: Row = PLANT_14_MW_AC) -> dict[str, tuple[int, list[str]]]:
    review = analyse(text, capacity, timestamp_edge="start").review
    return {
        kind: (found["count"], found["first_days"]) for kind, found in review["findings"].items()
    }


def test_a_reading_above_what_the_plant_can_deliver_is_kept_as_invalid() -> None:
    text = production_file({11: 12, 12: 15.4, 36: 15.5, 60: 17}, minutes=60)
    result = analyse(text, PLANT_14_MW_AC, timestamp_edge="start")
    assert result.review["findings"] == {
        "above_capacity": {"count": 2, "days": 2, "first_days": ["2026-05-02", "2026-05-03"]}
    }
    assert result.review["refused"] == 0
    assert [row.energy_mwh for row in result.rows if row.quality == "invalid"] == [
        Decimal("15.5"),
        Decimal(17),
    ]


def test_a_battery_may_lift_output_above_what_the_panels_deliver() -> None:
    capacity = Row(
        1, date(2025, 1, 1), 14, 16, inverter_capacity_mw=14, storage=StorageSpec(present=True)
    )
    text = production_file({12: 17}, minutes=60)
    assert findings(text) == {"above_capacity": (1, ["2026-05-01"])}
    assert findings(text, capacity) == {}


def test_a_lone_spike_between_calm_readings_is_invalid() -> None:
    assert findings(production_file({12: 9}, minutes=60)) == {"spike": (1, ["2026-05-01"])}


@pytest.mark.parametrize(
    "hourly_mw",
    [
        pytest.param({11: 4, 12: 9}, id="rises over two readings"),
        pytest.param({10: 3, 12: 9}, id="broken clouds"),
        pytest.param({12: 6}, id="small rise"),
    ],
)
def test_changing_weather_is_not_a_spike(hourly_mw: dict[int, float]) -> None:
    assert findings(production_file(hourly_mw, minutes=60)) == {}


def test_a_spike_beside_a_gap_is_not_judged() -> None:
    text = production_file({12: 9}, minutes=60)
    without_next = "\n".join(r for r in text.splitlines() if not r.startswith("2026-05-01 13:"))
    assert findings(without_next) == {}


@pytest.mark.parametrize("negative_mw", [-1, -0.02])
def test_a_rise_among_refused_negatives_stays_no_reading_of_the_plant(negative_mw: float) -> None:
    text = production_file(held(10, 15, -10) | {12: negative_mw}, minutes=60)
    result = analyse(text, PLANT_14_MW_AC, timestamp_edge="start")
    assert result.review["findings"] == {}
    assert min(row.energy_mwh for row in result.rows) == 0


def test_refused_negatives_are_no_neighbours_of_a_spike() -> None:
    assert findings(production_file(held(10, 15, -5) | {12: 2}, minutes=60)) == {}


@pytest.mark.parametrize(
    ("dawn_mw", "spikes"),
    [
        pytest.param({6: 6, 7: 0, 8: 0}, 1, id="spike above the zeroed night"),
        pytest.param({6: 8, 7: 2, 8: 2}, 0, id="calm only before the night is zeroed"),
    ],
)
def test_dawn_is_compared_with_the_night_as_it_is_stored(
    dawn_mw: dict[int, float], spikes: int
) -> None:
    found = findings(production_file({4: 2, 5: 2} | dawn_mw, minutes=60))
    assert found["night_output"] == (2, ["2026-05-01"])
    assert found.get("spike", (0, []))[0] == spikes


def test_output_at_night_reads_as_zero_and_is_named() -> None:
    result = analyse(
        production_file({2: 5, 26: 0.05, 50: -0.2}, minutes=60),
        PLANT_14_MW_AC,
        timestamp_edge="start",
    )
    assert result.review["findings"] == {
        "night_output": {"count": 1, "days": 1, "first_days": ["2026-05-01"]}
    }
    assert result.review["night_zeroed"] == 3
    assert result.rows[2].energy_mwh == 0


def test_a_day_of_zeros_stays_valid_and_is_named() -> None:
    text = production_file(held(24, 48, 0), minutes=60)
    result = analyse(text, PLANT_14_MW_AC, timestamp_edge="start")
    assert result.review["findings"] == {
        "no_production": {"count": 1, "days": 1, "first_days": ["2026-05-02"]}
    }
    assert {row.quality for row in result.rows} == {"valid"}


def test_the_dark_ends_of_dawn_and_dusk_do_not_make_up_for_a_missing_hour() -> None:
    whole = [f"2026-06-01 {hour:02}:00,0" for hour in range(24)]
    assert findings("\n".join(["time,MW", *whole])) == {"no_production": (1, ["2026-06-01"])}
    assert findings("\n".join(["time,MW", *whole[:12], *whole[13:]])) == {}

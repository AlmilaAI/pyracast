from codecs import BOM_UTF16_BE, BOM_UTF16_LE
from datetime import UTC, date, datetime
from decimal import Decimal
from io import BytesIO
from zoneinfo import ZoneInfo

import pytest
from openpyxl import Workbook

from pyracast.plants.capacity import Row
from pyracast.plants.production_import_analysis import Analysis, analyse_file
from pyracast.plants.production_import_reader import (
    MAX_IMPORT_ROWS,
    FileRefused,
    RowRefusedError,
    read_file,
    timestamp,
)


def review(data: bytes, kind: str = "csv", **answers: str) -> Analysis:
    return analyse_file(
        read_file(data, kind),
        answers,
        zone="Europe/Istanbul",
        latitude=40,
        longitude=29,
        basis="net_export",
        capacities=(Row(1, date(2026, 1, 1), 10, 12),),
        cutoff=datetime(2026, 7, 1, tzinfo=UTC),
    )


def test_corrections_retain_export_precision_and_only_remove_the_formula_guard() -> None:
    result = review(
        b"Start,End,Actual (kWh),Status,Source\r\n"
        b"2026-05-01 10:00,2026-05-01 11:00,1234.56,Production curtailed,'+manual\r\n"
        b"2026-05-01 11:00,2026-05-01 12:00,1200,Outage,'Control\r\n"
        b"2026-05-01 12:00,2026-05-01 13:00,1250,Normal,'-123\r\n"
        b"2026-05-01 13:00,2026-05-01 14:00,1210,,meter\r\n"
        b"2026-05-01 14:00,2026-05-01 15:00,1250,Normal,\r\n"
        b"2026-05-01 15:00,2026-05-01 16:00,missing,Normal,meter\r\n"
    )
    assert [(r.energy_mwh, r.quality, r.source) for r in result.rows] == [
        (Decimal("1.234560"), "curtailed", "+manual"),
        (Decimal("1.200000"), "outage", "'Control"),
        (Decimal("1.250000"), "valid", "'-123"),
    ]
    assert result.review["refused_by_reason"] == {
        "invalid_status_or_source": 2,
        "unreadable_value": 1,
    }


def test_turkish_curtailed_label_parses_on_reimport() -> None:
    result = review(
        "Ba\u015flang\u0131\u00e7;Biti\u015f;Ger\u00e7ekle\u015fen (kWh);Durum;Kaynak\r\n"
        "2026-05-01 10:00;2026-05-01 11:00;1234,56;K\u0131s\u0131ld\u0131;Girilen\r\n".encode(),
    )
    assert [(r.energy_mwh, r.quality) for r in result.rows] == [
        (Decimal("1.234560"), "curtailed"),
    ]


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        ("2026-10-25 02:00", "ambiguous_local_time"),
        ("2026-03-29 02:00", "ambiguous_local_time"),
        ("2026-05-01T11:00Z", "timezone_mismatch"),
        ("2026-05-01T11:00+04:00", "timezone_mismatch"),
        ("01/05/2026 11:00", "unreadable_timestamp"),
        ("=time()", "formula_cell"),
    ],
)
def test_timestamps_must_identify_one_plant_wall_time(value: str, reason: str) -> None:
    with pytest.raises(RowRefusedError, match=reason):
        timestamp(value, ZoneInfo("Europe/Berlin"))


def test_off_grid_future_and_uncovered_rows_are_refused_individually() -> None:
    result = review(
        b"Start,End,MW\n"
        b"2025-12-01 11:00,2025-12-01 12:00,1\n"
        b"2026-05-01 11:01,2026-05-01 12:01,1\n"
        b"2026-05-01 12:00,2026-05-01 13:00,1\n"
        b"2026-07-01 12:00,2026-07-01 13:00,1\n"
    )
    assert len(result.rows) == 1
    assert result.review["refused_by_reason"] == {
        "off_grid_timestamp": 1,
        "interval_not_ended": 1,
        "uncovered_capacity_date": 1,
    }


def test_workbook_merges_matching_sheets_before_removing_duplicates() -> None:
    book = Workbook()
    for title in ("North", "South"):
        sheet = book.create_sheet(title)
        sheet.append(["Time", "MW"])
        sheet.append([datetime(2026, 5, 1, 11, 0, 0, 500000), 2])
        sheet.append([datetime(2026, 5, 1, 12), 3])
        sheet.append([datetime(2026, 5, 1, 13, 0, 3), 4])
        sheet.append([datetime(2026, 5, 1, 14), "=1+2"])
    buffer = BytesIO()
    book.save(buffer)
    result = review(buffer.getvalue(), "xlsx", timestamp_edge="start")
    assert result.review["duplicates"] == 2
    assert [r.energy_mwh for r in result.rows] == [2.0, 3.0]
    assert result.review["refused_by_reason"] == {"formula_cell": 2, "off_grid_timestamp": 2}
    book.create_sheet("Other").append(["Date", "kW"])
    buffer = BytesIO()
    book.save(buffer)
    with pytest.raises(FileRefused, match="sheets_differ"):
        read_file(buffer.getvalue(), "xlsx")


def workbook(*sheets: list[list[object]]) -> bytes:
    book = Workbook()
    book.remove(book.worksheets[0])
    for rows in sheets:
        sheet = book.create_sheet()
        for row in rows:
            sheet.append(row)
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def test_a_title_above_the_headings_of_each_sheet_is_passed_over() -> None:
    def titled(day: int, *above: list[object]) -> list[list[object]]:
        hours = [[datetime(2026, 5, day, hour), 500 * hour] for hour in (11, 12)]
        return [*above, ["Tarih", "kW"], *hours, ["later", 5]]

    note: list[list[object]] = [["Prepared by the portal"]]
    data = workbook(titled(1, ["Plant report"], []), titled(2, [None, "Plant report"]), note)
    result = review(data, "xlsx", timestamp_edge="start")
    assert [row.energy_mwh for row in result.rows] == [5.5, 6, 5.5, 6]
    assert [(r.record.sheet, r.record.number) for r in result.refused] == [
        ("Sheet", 6),
        ("Sheet1", 5),
    ]


@pytest.mark.parametrize(
    "above",
    [
        "Santral raporu\n",
        "Santral raporu\n\nOcak 2026\n",
        "Santral raporu, Ocak 2026\n",
        "Santral raporu;\n",
        "sep=;\n",
        "sep=;\nSantral raporu, Ocak 2026\n",
        "Santral raporu, Ocak 2026\nBor, Niğde\n",
        "Santral raporu, 01.05.2026\n",
        "Santral raporu, Bor\n01.05.2026\n",
    ],
)
def test_the_separator_of_a_text_file_is_that_of_its_headings(above: str) -> None:
    rows = '"Time";"Power, kW"\n2026-05-01 11:00;1000,5\n2026-05-01 12:00;2000,5\nlater;5\n'
    result = review((above + rows).encode(), timestamp_edge="start")
    assert [row.value for row in result.rows] == ["1000,5", "2000,5"]
    assert [r.record.number for r in result.refused] == [above.count("\n") + 4]


@pytest.mark.parametrize(
    "above",
    ["Plant; May\nTime,kW\n", 'Time,"Power\n(kW; AC)"\n', "Time,kW\nnot read; see log\n"],
)
def test_a_semicolon_outside_the_values_leaves_a_comma_file_readable(above: str) -> None:
    data = above + "2026-05-01 11:00,1000.5\n2026-05-01 12:00,2000.5\n"
    assert len(review(data.encode(), timestamp_edge="start").rows) == 2


UNICODE_TEXT = (
    "Tarih\tÜretim (kW)\tDurum\r\n"
    '01.05.2026 11:00\t"1.000,5"\tNormal\r\n'
    "01.05.2026 12:00\t2000,5\tK\u0131s\u0131ld\u0131\r\n"
)


@pytest.mark.parametrize(
    "data",
    [
        UNICODE_TEXT.encode(),
        UNICODE_TEXT.encode("cp1254"),
        BOM_UTF16_LE + UNICODE_TEXT.encode("utf-16-le"),
        BOM_UTF16_BE + UNICODE_TEXT.encode("utf-16-be"),
        BOM_UTF16_LE + UNICODE_TEXT.replace("\t", ";").encode("utf-16-le"),
        BOM_UTF16_LE + ("Santral raporu, Ocak 2026\r\n" + UNICODE_TEXT).encode("utf-16-le"),
    ],
    ids=["utf-8", "turkish windows", "utf-16 le", "utf-16 be", "semicolons", "title"],
)
def test_a_text_file_of_excel_or_a_scada_is_read_like_any_other(data: bytes) -> None:
    result = review(data, timestamp_edge="start")
    assert [(row.energy_mwh, row.quality) for row in result.rows] == [
        (Decimal("1.0005"), "valid"),
        (Decimal("2.0005"), "curtailed"),
    ]
    assert result.refused == []


@pytest.mark.parametrize("above", ["", "Plant, Bor, Ni\u011fde\n", "Plant; Bor\n"])
def test_tabs_part_a_file_whose_other_lines_hold_more_commas(above: str) -> None:
    rows = "Time\tPower, kW, net\n2026-05-01 11:00\t1000,5\n2026-05-01 12:00\t2000,5\n"
    assert len(review((above + rows).encode(), timestamp_edge="start").rows) == 2


def test_a_tabbed_copy_of_a_download_does_not_guess_its_decimal_mark() -> None:
    copy = (
        "Start\tEnd\tActual (MWh)\tStatus\tSource\n2026-05-01 11:00\t2026-05-01 12:00\t1,234\t\t\n"
    )
    result = review(copy.encode())
    assert [row.reason for row in result.refused] == ["unreadable_value"]


@pytest.mark.parametrize(
    "data",
    [
        (BOM_UTF16_LE + UNICODE_TEXT.encode("utf-16-le"))[:-1],
        BOM_UTF16_LE + b"\x00\xd8",
        UNICODE_TEXT.encode("utf-16-le"),
        UNICODE_TEXT.encode("utf-32"),
        b"Time,kW\n2026-05-01 12:00,1\0\n",
        b"PK\x03\x04" + b"x" * 600 + bytes(8),
    ],
    ids=["cut off", "half a letter", "no mark", "utf-32", "zero byte", "binary"],
)
def test_a_file_that_is_not_text_is_not_called_too_large(data: bytes) -> None:
    with pytest.raises(FileRefused, match="unreadable_file"):
        read_file(data, "csv")


def test_the_row_limit_counts_the_rows_of_a_decoded_file() -> None:
    data = ("t\t1\n" * (MAX_IMPORT_ROWS + 2)).encode("utf-16")
    with pytest.raises(FileRefused, match="file_limits"):
        read_file(data, "csv")


def test_columns_below_a_title_may_be_named_by_a_number() -> None:
    data = "Santral raporu\nTarih;1;2026;Toplam kW\n2026-05-01 11:00;5;5;10\n"
    assert read_file(data.encode(), "csv").columns == ("Tarih", "1", "2026", "Toplam kW")


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (workbook([["Time", "kW"], ["t", 1]], [["Month", "MWh"], ["May", 9]]), "sheets_differ"),
        (workbook([["Plant", "Roof"], ["Time", "Light", "kW"]]), "column_without_heading"),
        (workbook([["Plant report"], ["Time", "kW"]]), "empty_file"),
        (workbook([]), "empty_file"),
        (workbook([["Plant report"]]), "no_production_column"),
        # A protected workbook and an old .xls are the same kind of container.
        (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(504), "unreadable_file"),
    ],
)
def test_a_refused_workbook_names_what_the_person_can_mend(data: bytes, code: str) -> None:
    with pytest.raises(FileRefused, match=code):
        read_file(data, "xlsx")


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (b"Start,End,kW\n", "empty_file"),
        (b"Time,MW,mw\n2026-05-01 12:00,1,2", "repeated_heading"),
        (b"Start,End,kW\n2026-05-01 12:00,2026-05-01 12:20,1", "unsupported_interval"),
        (b"Time,kW\n2026-05-01 12:00,1", "unsupported_interval"),
        (b"Start,End,kW\n2026-05-01 12:00,later,1", "unsupported_interval"),
        (b"Start,End,kW\nnoon,later,1", "no_times"),
        (b"Photo,Size\nroof.jpg,12\ngate.jpg,15", "no_times"),
        (b"Start,End,kW\n2026-05-01 11:00,2026-05-01 12:00,1,2", "column_without_heading"),
        (b"Time\tkW\n2026-05-01 12:00\t1", "unsupported_interval"),
        (b"Time|kW\n2026-05-01 12:00|1", "no_production_column"),
        (b";kW\n2026-05-01 11:00;1\n2026-05-01 12:00;2", "column_without_heading"),
        (
            b";kW\n2026-05-01T00:00:00+03:00;-\n2026-05-01T01:00:00+03:00;0",
            "column_without_heading",
        ),
        (b";;kW\n01.05.2026;11:00;n/a\n01.05.2026;12:00;2", "column_without_heading"),
        (b"Start,End,kW\n" + b"v" * 513, "file_limits"),
    ],
)
def test_file_errors_cannot_produce_a_partial_plan(data: bytes, code: str) -> None:
    with pytest.raises(FileRefused, match=code):
        review(data)


def test_the_basis_and_capacity_constrain_an_explicit_answer() -> None:
    data = b"time,energy\n2026-05-01 11:00,5000\n2026-05-01 12:00,6000"
    assert (
        review(data, measurement_basis="ac_generation").review["refusal_code"]
        == "wrong_meter_basis"
    )
    assert review(data, unit="MW").review["refusal_code"] == "no_unit_fits"
    assert review(data, unit="kW", timestamp_edge="start").review["questions"] == []


def test_a_late_flat_peak_warns_before_confirmation_without_invalidating_clipping() -> None:
    data = ["time,kW"]
    for d in (1, 2, 3):
        for n in range(96):
            power = 9500 if 41 <= n < 70 else 0
            data.append(f"2026-05-{d:02d} {n // 4:02d}:{n % 4 * 15:02d},{power}")
    result = review("\n".join(data).encode(), timestamp_edge="start")
    assert 45 <= result.review["offset_minutes"] < 60
    assert set(result.review["warnings"]) == {
        "plateau",
        "sun_offset_warning",
        "timestamp_edge_sun_mismatch",
    }
    assert all(row.quality == "valid" for row in result.rows)


def test_bad_timestamps_keep_the_physical_row_and_leave_the_valid_row_alone() -> None:
    result = review(
        b"Start,End,MW,label\r\n\r\n"
        b'2026-05-01 11:00,2026-05-01 12:00,1,"first\nsecond"\r\n'
        b"2026-05-01 12:00Z,2026-05-01 13:00Z,2,third\r\n"
    )
    assert result.review["questions"] == []
    assert [(r.record.number, r.reason) for r in result.refused] == [(5, "timezone_mismatch")]
    assert [r.energy_mwh for r in result.rows] == [1]


def test_only_one_unit_fits_a_quarter_hour_peak() -> None:
    data = b"time,value\n2026-05-01 11:00,8000\n2026-05-01 11:15,9000"
    result = review(data, timestamp_edge="start")
    assert result.review["file_unit"] == "kW"
    assert [r.energy_mwh for r in result.rows] == [2, 2.25]


def test_mixed_cadence_is_not_silently_rounded_to_the_mode() -> None:
    data = "time,kW\n" + "\n".join(
        f"2026-05-01 {clock},100"
        for clock in ["10:00", "11:00", "12:00", "13:00", "13:15", "13:30"]
    )
    with pytest.raises(FileRefused, match="unsupported_interval"):
        review(data.encode())


def test_empty_oversized_and_nonnumeric_inputs_fail_before_planning() -> None:
    from pyracast.plants.production_import_reader import MAX_PRODUCTION_IMPORT_BYTES, number

    for data in (b"", b"x" * (MAX_PRODUCTION_IMPORT_BYTES + 1)):
        with pytest.raises(FileRefused, match="file_limits"):
            read_file(data, "csv")
    with pytest.raises(FileRefused, match="no_production_column"):
        review(b"Start,End,label\n2026-05-01 11:00,2026-05-01 12:00,no")
    for invalid in ["1.2,345", "9" * 400]:
        with pytest.raises(RowRefusedError, match="unreadable_value"):
            number(invalid, True)
    with pytest.raises(RowRefusedError, match="unreadable_timestamp"):
        timestamp("1850-01-01 12:00", ZoneInfo("Europe/Istanbul"))


def test_formula_detection_sees_invisible_prefixes_and_full_width_formula_starts() -> None:
    from pyracast.plants.production_import_reader import formula_like

    assert all(
        formula_like(value)
        for value in ["\tsafe", "\rtext", "\u200b\uff1d1", "  +meter", "\uff20x", "\uff0d1"]
    )
    assert not formula_like("  ")
    assert not formula_like("meter")


def test_sheet_dimensions_are_bounded_before_reading_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyracast.plants import production_import_reader as reader

    book = Workbook()
    sheet = book.create_sheet("Meter")
    sheet.append(["Time", "Power"])
    sheet.append(["t", 2])
    sheet.append(["u", 3])
    output = BytesIO()
    book.save(output)
    with monkeypatch.context() as limits:
        limits.setattr(reader, "MAX_IMPORT_COLUMNS", 1)
        with pytest.raises(FileRefused, match="file_limits"):
            read_file(output.getvalue(), "xlsx")
    book.create_sheet("Second").append(["Time", "Power"])
    book["Second"].append(["v", 4])
    output = BytesIO()
    book.save(output)
    monkeypatch.setattr(reader, "MAX_IMPORT_ROWS", 2)
    with pytest.raises(FileRefused, match="file_limits"):
        read_file(output.getvalue(), "xlsx")


def test_future_readings_do_not_define_a_gap_in_past_production() -> None:
    result = review(b"Start,End,MW\n2026-07-01 12:00,2026-07-01 13:00,1\n")
    assert not result.rows
    assert result.review["refused_by_reason"] == {"interval_not_ended": 1}
    assert not result.review.get("gap_intervals")


@pytest.mark.parametrize("start", ["2026-06-01T12:00", "2026-06-01T12:01Z", "2026-06-01T20:30Z"])
def test_an_edit_requires_an_aware_aligned_interval_inside_one_plant_day(start: str) -> None:
    from datetime import timedelta

    from django.core.exceptions import ValidationError

    from pyracast.plants.intervals import validate_interval_bounds

    instant = datetime.fromisoformat(start)
    with pytest.raises(ValidationError):
        validate_interval_bounds(instant, instant + timedelta(hours=1), ZoneInfo("Europe/Istanbul"))


def test_polar_night_has_no_offset_and_only_zero_solar_production() -> None:
    data = b"Start,End,MW\n2026-01-01 12:00,2026-01-01 13:00,1\n"
    result = analyse_file(
        read_file(data, "csv"),
        {},
        zone="Arctic/Longyearbyen",
        latitude=78.22,
        longitude=15.65,
        basis="net_export",
        capacities=(Row(1, date(2026, 1, 1), 10, 12),),
        cutoff=datetime(2026, 1, 3, tzinfo=UTC),
    )
    assert result.review["night_zeroed"] == 1
    assert result.review["warnings"] == ["sun_check_skipped"]
    assert [r.energy_mwh for r in result.rows] == [0]


def test_semicolon_rows_refuse_ambiguous_grouping_only() -> None:
    result = review(
        b"time;kW\n2026-05-01 11:00;850\n2026-05-01 12:00;12.345\n"
        b"2026-05-01 13:00;1.234,56\n2026-05-01 14:00;0.250\n",
        timestamp_edge="start",
    )
    assert [r.energy_mwh for r in result.rows] == [
        Decimal("0.850000"),
        Decimal("1.234560"),
        Decimal("0.000250"),
    ]
    assert [(r.record.number, r.reason) for r in result.refused] == [(3, "unreadable_value")]


def test_workbook_distinguishes_grouped_text_from_numeric_cells() -> None:
    book = Workbook()
    sheet = book.create_sheet("Meter")
    sheet.append(["Time", "kW"])
    for hour, value in enumerate([12.345, "12.345", "1.234,56", "850,5", "0.250", 850], 10):
        sheet.append([datetime(2026, 5, 1, hour), value])
    buffer = BytesIO()
    book.save(buffer)

    result = review(buffer.getvalue(), "xlsx", timestamp_edge="start")

    assert [(r.record.number, r.reason) for r in result.refused] == [(3, "unreadable_value")]
    assert [r.energy_mwh for r in result.rows] == [
        Decimal("0.012345"),
        Decimal("1.234560"),
        Decimal("0.850500"),
        Decimal("0.000250"),
        Decimal("0.850000"),
    ]
    assert result.review["column_options"][0]["samples"] == ["12.345", "1.234,56", "850,5"]


def test_low_output_keeps_the_named_power_unit_available() -> None:
    data = b"time,Power (kW)\n2026-05-01 11:00,300\n2026-05-01 11:15,200"
    result = review(data, timestamp_edge="start")
    assert result.review["questions"] == ["unit"]
    assert set(result.review["column_options"][0]["unit_choices"]) == {"kW", "kWh"}
    answered = review(data, timestamp_edge="start", unit="kW")
    assert [r.energy_mwh for r in answered.rows] == [Decimal("0.075000"), Decimal("0.050000")]


def test_only_absent_intervals_are_gaps_but_refusals_leave_hours_incomplete() -> None:
    result = review(
        b"time,kW\n2026-05-01 11:00,3000\n2026-05-01 11:30,bad\n"
        b"2026-05-01 12:00,2000\n2026-05-01 12:30,-1000\n"
        b"2026-05-01 13:00,2000\n2026-05-01 13:30,3000\n",
        timestamp_edge="start",
    )
    assert result.review["gap_intervals"] == 42
    assert result.review["incomplete_hours"] == 23


def test_local_exports_can_identify_either_fold_and_the_zero_offset() -> None:
    london = ZoneInfo("Europe/London")
    assert timestamp("2026-01-01T12:00+00:00", london) == datetime(2026, 1, 1, 12, tzinfo=UTC)
    for suffix in ("Z", "z"):
        with pytest.raises(RowRefusedError, match="timezone_mismatch"):
            timestamp("2026-01-01T12:00" + suffix, london)
    berlin = ZoneInfo("Europe/Berlin")
    for offset, hour in (("+02:00", 0), ("+01:00", 1)):
        assert timestamp("2026-10-25T02:30" + offset, berlin) == datetime(
            2026, 10, 25, hour, 30, tzinfo=UTC
        )
        with pytest.raises(RowRefusedError):
            timestamp("2026-03-29T02:30" + offset, berlin)


def test_workbook_formatting_does_not_define_the_data_range() -> None:
    from zipfile import ZipFile

    book = Workbook()
    sheet = book.create_sheet("Meter")
    sheet.append(["Time", "MW", " "])
    sheet.append(["2026-05-01 11:00", 2])
    sheet["D2"].number_format = "0.00"
    sheet.append(["2026-05-01 12:00", 3])
    output = BytesIO()
    book.save(output)
    inflated = BytesIO()
    with ZipFile(output) as source, ZipFile(inflated, "w") as target:
        for name in source.namelist():
            target.writestr(name, source.read(name).replace(b"A1:D3", b"A1:E1048576"))
    result = review(inflated.getvalue(), "xlsx", timestamp_edge="start")
    assert [r.energy_mwh for r in result.rows] == [2, 3]


@pytest.mark.parametrize("language", ["en", "tr"])
def test_download_reasons_match_the_review(language: str) -> None:
    import json
    from pathlib import Path

    from django.utils import translation

    from pyracast.plants.production_import_api import refusal_reasons

    messages = Path(__file__).parents[1] / "web" / "messages" / language / "forecast.json"
    with translation.override(language):
        assert refusal_reasons() == json.loads(messages.read_text())["ProductionImport"]["reasons"]
# Run once beside this change.

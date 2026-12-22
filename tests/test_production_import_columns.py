from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from io import BytesIO
from math import cos, pi

import pytest
from openpyxl import Workbook

from pyracast.plants.capacity import Row
from pyracast.plants.production_import_analysis import Analysis, analyse_file
from pyracast.plants.production_import_reader import FileRefused, read_file


def share(at: datetime) -> float:
    return max(0.0, cos(pi * (at.hour + at.minute / 60 + 0.5 - 13) / 15))


HOURS = [datetime(2026, 6, 1) + timedelta(hours=i) for i in range(240)]
READINGS = [(at, round(8000 * share(at) * (0.9 + n * 7 % 40 / 400))) for n, at in enumerate(HOURS)]
TOTAL_MWH = sum(kwh for _, kwh in READINGS) / 1000


def analyse(data: bytes | str, kind: str = "csv", **answers: str) -> Analysis:
    return analyse_file(
        read_file(data.encode() if isinstance(data, str) else data, kind),
        {"timestamp_edge": "start", **answers},
        zone="Europe/Istanbul",
        latitude=39,
        longitude=33,
        basis="net_export",
        capacities=(Row(1, date(2025, 1, 1), 10, 12),),
        cutoff=datetime(2026, 11, 9, tzinfo=UTC),
    )


def workbook(rows: Iterable[Sequence[object]]) -> bytes:
    book = Workbook()
    for row in rows:
        book.worksheets[0].append(list(row))
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def stored(result: Analysis) -> float:
    return float(sum(row.energy_mwh for row in result.rows))


def csv_file(header: str, row: str) -> str:
    lines = [row.format(at=at, kwh=kwh) for at, kwh in READINGS]
    return "\n".join([header, *lines])


@pytest.mark.parametrize(
    "header",
    [
        "Santral;Tarih;Üretim (kWh)",
        "SANTRAL;TARİH;ÜRETİM (KWH)",
        "Santral;Tarih/Saat;Üretim (kWh)",
        "Santral;Okuma an\u0131;Üretim (kWh)",
        "Santral;Date_Time;Üretim (kWh)",
    ],
)
def test_the_time_column_is_found_beside_other_columns(header: str) -> None:
    result = analyse(csv_file(header, "Merkez GES;{at:%d.%m.%Y %H:%M};{kwh}"))
    assert len(result.rows) == 240
    assert stored(result) == pytest.approx(TOTAL_MWH)


def test_a_named_time_column_that_cannot_be_read_is_not_replaced_by_another() -> None:
    with pytest.raises(FileRefused, match="no_times"):
        analyse(csv_file("Aktarma;Tarih;kWh", "{at};{at:%d/%m/%Y %H:%M};{kwh}"))


@pytest.mark.parametrize("heading", ["Tag", "Quality", "Status"])
def test_a_column_of_good_readings_leaves_them_valid(heading: str) -> None:
    result = analyse(csv_file(f"Timestamp,Value (kWh),{heading}", "{at},{kwh},Good"))
    assert (len(result.rows), result.refused) == (240, [])


def test_only_a_status_column_with_known_words_speaks_of_the_plant() -> None:
    header = "Timestamp,Value (kWh),Status"
    codes = analyse(csv_file(header, "{at},{kwh},192"))
    assert (codes.review["questions"], len(codes.rows)) == ([], 240)
    rows = csv_file(header, "{at},{kwh},Good").replace(",Good", ",Bad", 1)
    rows = ",Ar\u0131za".join(rows.rsplit(",Good", 1))
    result = analyse(rows)
    assert result.rows[0].quality == "invalid"
    assert result.review["refused_by_reason"] == {"invalid_status_or_source": 1}


@pytest.mark.parametrize("kind", ["00:00", "clock cell", "number", "dates as text"])
@pytest.mark.parametrize("header", [("Tarih", "Saat", "kWh"), ("Gün", "HOUR", "kWh")])
def test_a_date_and_an_hour_in_two_columns_are_one_time(kind: str, header: Sequence[str]) -> None:
    rows: list[Sequence[object]] = [header]
    for at, kwh in READINGS:
        day: object = f"{at:%d.%m.%Y}" if kind == "dates as text" else at.replace(hour=0)
        hour: object = {"clock cell": time(at.hour), "number": at.hour}.get(kind, f"{at:%H:%M}")
        rows.append((day, hour, kwh))
    result = analyse(workbook(rows), "xlsx")
    assert [o["column"] for o in result.review["column_options"]] == ["kWh"]
    assert [row.starts_at.hour for row in result.rows[:4]] == [21, 22, 23, 0]
    assert len(result.rows) == 240
    assert stored(result) == pytest.approx(TOTAL_MWH)


def test_the_hour_may_stand_before_its_date_and_a_total_below_both() -> None:
    rows = [(at.hour, f"{at:%d.%m.%Y}", kwh) for at, kwh in READINGS]
    data = workbook([("Saat", "Tarih", "kWh"), *rows, ("", "Toplam", TOTAL_MWH * 1000)])
    result = analyse(data, "xlsx")
    assert len(result.rows) == 240
    assert stored(result) == pytest.approx(TOTAL_MWH)
    assert result.review["refused_by_reason"] == {"unreadable_timestamp": 1}


@pytest.mark.parametrize("numbered", ["Gün", "Day"])
def test_the_number_of_a_day_is_never_read_as_its_hour(numbered: str) -> None:
    result = analyse(
        csv_file(f"Tarih;{numbered};Saat;Üretim (kWh)", "{at:%d.%m.%Y};{at.day};{at.hour};{kwh}"),
        column="Üretim (kWh)",
    )
    assert len(result.rows) == 240
    assert stored(result) == pytest.approx(TOTAL_MWH)
    daily = csv_file(f"Tarih;{numbered};Üretim (kWh)", "{at:%d.%m.%Y};{at.day};{kwh}")
    with pytest.raises(FileRefused, match="no_times"):
        analyse(daily)


def test_a_whole_time_beside_its_hour_stays_as_it_is() -> None:
    result = analyse(csv_file("Saat;Tarih;kWh", "{at:%H:%M};{at};{kwh}"))
    assert len(result.rows) == 240
    assert stored(result) == pytest.approx(TOTAL_MWH)


@pytest.mark.parametrize("last", ["24", "24:00", timedelta(days=1)])
def test_hours_counted_from_one_to_twenty_four_end_at_midnight(last: object) -> None:
    rows: list[Sequence[object]] = [("Tarih", "Saat", "kWh")]
    for at, kwh in READINGS:
        hour = f"{at.hour + 1}" if at.hour < 23 else last
        rows.append((at.replace(hour=0), hour, kwh))
    result = analyse(workbook(rows), "xlsx", timestamp_edge="end")
    assert [(row.starts_at.replace(tzinfo=None), row.value) for row in result.rows] == [
        (at - timedelta(hours=3), str(kwh)) for at, kwh in READINGS
    ]


def test_a_date_without_its_hour_is_refused_and_never_read_as_midnight() -> None:
    rows = [(at.replace(hour=0), at.hour if at.hour != 12 else None, k) for at, k in READINGS[:24]]
    result = analyse(workbook([("Tarih", "Saat", "kWh"), *rows]), "xlsx")
    assert result.review["refused_by_reason"] == {"unreadable_timestamp": 1}
    assert len(result.rows) == 23


@pytest.mark.parametrize(
    ("headings", "formulas"),
    [
        (["Fider 1 (kWh)", "Santral toplam\u0131 (kWh)"], ["=B{row}*2"]),
        (["Brüt (kWh)", "İç tüketim (kWh)", "Net (kWh)"], ["=B{row}*0.02", "=B{row}-C{row}"]),
        (["Trafo 1 (kWh)", "Trafo 2 (kWh)", "Toplam (kWh)"], ["=B{row}+C{row}"]),
    ],
)
def test_a_column_of_formulas_is_offered_and_refused_with_its_reason(
    headings: list[str], formulas: list[str]
) -> None:
    typed = len(headings) - len(formulas)
    rows: list[Sequence[object]] = [("Tarih", *headings)]
    for row, (at, kwh) in enumerate(READINGS, 2):
        values = [round(kwh / 2 / (1 + n)) for n in range(typed)]
        rows.append((at, *values, *(formula.format(row=row) for formula in formulas)))
    data = workbook(rows)
    review = analyse(data, "xlsx").review
    assert review["questions"] == ["column"]
    assert [option["column"] for option in review["column_options"]] == headings
    assert analyse(data, "xlsx", column=headings[-1]).review["refusal_code"] == "formula_column"
    assert len(analyse(data, "xlsx", column=headings[0]).rows) == 240


def test_a_time_column_of_formulas_is_refused_with_its_reason() -> None:
    first, *others = READINGS
    rows = [("Tarih", "kWh"), first, *((f"=A{i}+1/24", k) for i, (_, k) in enumerate(others, 2))]
    with pytest.raises(FileRefused, match="formula_column"):
        analyse(workbook(rows), "xlsx")


def test_an_hour_column_of_formulas_is_refused_with_its_reason() -> None:
    rows: list[Sequence[object]] = [("Tarih", "Saat", "kWh")]
    for i, (at, kwh) in enumerate(READINGS, 1):
        rows.append((at.replace(hour=0), "00:00" if i == 1 else f"=B{i}+1/24", kwh))
    with pytest.raises(FileRefused, match="formula_column"):
        analyse(workbook(rows), "xlsx")


def test_hourly_formulas_beside_typed_quarters_are_still_offered() -> None:
    rows: list[Sequence[object]] = [("Tarih", "Fider 1 (kWh)", "Saatlik toplam (kWh)")]
    for i in range(480):
        at = datetime(2026, 6, 1) + timedelta(minutes=15 * i)
        total = f"=SUM(B{i + 2}:B{i + 5})" if at.minute == 0 else None
        rows.append((at, round(1000 * share(at)), total))
    review = analyse(workbook(rows), "xlsx").review
    assert review["questions"] == ["column"]
    assert review["column_options"][1]["refusal_code"] == "formula_column"


def test_hourly_energy_beside_quarter_hour_power_is_offered_at_its_own_step() -> None:
    moments = [datetime(2026, 7, 1) + timedelta(minutes=15 * i) for i in range(288)]
    text = "Tarih,Üretim (kWh),Aktif güç (kW)\n" + "".join(
        f"{at},{f'{8000 * share(at):.1f}' if at.minute == 0 else ''},{8000 * share(at):.1f}\n"
        for at in moments
    )
    energy, power = analyse(text).review["column_options"]
    assert (energy["inferred_unit"], energy["unit_choices"]) == ("kWh", [])
    assert energy["example_producing_row"]["start"] == "12:00\u201313:00"
    assert (power["inferred_unit"], power["non_empty"]) == ("kW", 288)
    result = analyse(text, column=energy["column"])
    assert {row.length for row in result.rows} == {timedelta(hours=1)}
    truth = sum(8 * share(at) for at in moments if at.minute == 0)
    assert stored(result) == pytest.approx(truth, rel=0.001)


def test_a_column_with_a_single_reading_is_offered_at_the_step_of_the_file() -> None:
    readings = [f"{at},{kwh},{kwh if n == 12 else ''}" for n, (at, kwh) in enumerate(READINGS)]
    text = "\n".join(["Tarih,Sayaç (kWh),Kontrol (kWh)", *readings])
    _, control = analyse(text).review["column_options"]
    assert control["non_empty"] == 1
    assert control["example_producing_row"]["start"] == "12:00\u201313:00"


@pytest.mark.parametrize("unit", ["kW", "kWh"])
@pytest.mark.parametrize(
    ("other", "gap"),
    [
        ("Iş\u0131n\u0131m (W/m2)", ""),
        ("Ortam s\u0131cakl\u0131ğ\u0131", ""),
        ("Iş\u0131n\u0131m (W/m2)", "-"),
        ("Iş\u0131n\u0131m (W/m2)", "NaN"),
        ("Iş\u0131n\u0131m (W/m2)", "null"),
        ("Iş\u0131n\u0131m (W/m2)", "N/A"),
    ],
)
def test_hourly_production_beside_quarter_hours_stays_hourly(
    other: str, gap: str, unit: str
) -> None:
    production = f"Üretim ({unit})"
    moments = [datetime(2026, 7, 1) + timedelta(minutes=15 * i) for i in range(288)]
    text = f"Tarih,{production},{other}\n" + "".join(
        f"{at},{f'{8000 * share(at):.1f}' if at.minute == 0 else gap},{900 * share(at) + 15:.1f}\n"
        for at in moments
    )
    result = analyse(text, column=production, unit=unit)
    truth = sum(8 * share(at) for at in moments if at.minute == 0)
    assert stored(result) == pytest.approx(truth, rel=0.001)
    assert {row.length for row in result.rows} == {timedelta(hours=1)}


def test_a_gap_mark_is_a_missing_value_and_not_a_refused_row() -> None:
    text = csv_file("Tarih,Üretim (kWh)", "{at},{kwh}").replace("12:00:00,", "12:00:00,-;", 1)
    text = "\n".join(line.split(";")[0] for line in text.splitlines())
    review = analyse(text).review
    assert (review["refused"], review["gap_intervals"]) == (0, 1)


def with_hidden_sheet(first_day: int) -> bytes:
    book = Workbook()
    draft = book.create_sheet("Eski")
    draft.sheet_state = "hidden"
    for sheet, start, factor in ((book.worksheets[0], 0, 1), (draft, first_day, 0.5)):
        sheet.append(("Tarih", "kWh"))
        for at, kwh in READINGS[:120]:
            sheet.append((at + timedelta(days=start), kwh * factor))
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()


@pytest.mark.parametrize("first_day", [0, 5])
def test_a_hidden_sheet_is_left_out(first_day: int) -> None:
    result = analyse(with_hidden_sheet(first_day), "xlsx")
    assert (len(result.rows), result.refused) == (120, [])
    assert stored(result) == pytest.approx(sum(kwh for _, kwh in READINGS[:120]) / 1000)


def test_a_csv_of_turkish_excel_is_read_in_its_code_page() -> None:
    text = "Başlang\u0131ç;Bitiş;Üretim (kWh)\r\n" + "".join(
        f"{at:%d.%m.%Y %H:%M};{at + timedelta(hours=1):%d.%m.%Y %H:%M};{energy}\r\n"
        for at, energy in zip(HOURS[11:14], ("3905,5", "4320,25", "4489"), strict=True)
    )
    for encoding in ("utf-8", "utf-8-sig", "cp1254"):
        rows = analyse(text.encode(encoding)).rows
        assert [float(row.energy_mwh) for row in rows] == [3.9055, 4.32025, 4.489]

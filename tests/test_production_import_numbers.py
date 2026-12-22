from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from math import pi, sin

import pytest
from openpyxl import Workbook

from pyracast.plants.capacity import Row
from pyracast.plants.production_import_analysis import Analysis, analyse_file
from pyracast.plants.production_import_reader import read_file

PEAKS_KWH = (1340, 1290, 1180, 960, 1325, 1235, 870, 1310, 1275, 1150)
READINGS = [
    (
        datetime(2026, 5, 1) + timedelta(days=day, hours=hour),
        round(peak * sin(pi * (hour - 5.5) / 14)) if 6 <= hour < 20 else 0,
    )
    for day, peak in enumerate(PEAKS_KWH)
    for hour in range(24)
]
TRUTH_MWH = Decimal(sum(kwh for _, kwh in READINGS)) / 1000


def analyse(data: bytes, kind: str = "csv", **answers: str) -> Analysis:
    return analyse_file(
        read_file(data, kind),
        {"timestamp_edge": "start", **answers},
        zone="Europe/Istanbul",
        latitude=40,
        longitude=29,
        basis="net_export",
        capacities=(Row(1, date(2025, 1, 1), 1.4, 1.68),),
        cutoff=datetime(2026, 11, 9, tzinfo=UTC),
    )


def stored(result: Analysis) -> Decimal:
    return sum((row.energy_mwh for row in result.rows), Decimal())


def workbook(*rows: tuple[object, ...]) -> bytes:
    book = Workbook()
    for row in rows:
        book.worksheets[0].append(list(row))
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def layout(name: str) -> tuple[bytes, str]:
    grouped = [(str(at), f"{kwh:,}") for at, kwh in READINGS]
    if name == "workbook text 1,234":
        return workbook(("time", "kWh"), *grouped), "xlsx"
    if name == "semicolon 1,234":
        return "\n".join(["time;kWh", *(";".join(row) for row in grouped)]).encode(), "csv"
    dotted = [f"{at},{kwh.replace(',', '.')}" for at, kwh in grouped]
    return "\n".join(["time,kWh", *dotted]).encode(), "csv"


@pytest.mark.parametrize("name", ["workbook text 1,234", "semicolon 1,234", "comma 1.234"])
def test_a_number_that_may_be_a_thousand_is_refused(name: str) -> None:
    result = analyse(*layout(name))
    refused = {row.value for row in result.refused}
    assert result.review["refused_by_reason"] == {"unreadable_value": len(result.refused)}
    assert len(result.refused) == sum(kwh >= 1000 for _, kwh in READINGS)
    assert {len(value) for value in refused} == {5}


@pytest.mark.parametrize("mark", [",", "."])
def test_one_clear_cell_settles_the_decimal_mark_of_its_column(mark: str) -> None:
    lines = [f"{at};{f'{kwh / 1000:.3f}'.replace('.', mark)}" for at, kwh in READINGS]
    result = analyse("\n".join(["time;MWh", *lines]).encode())
    assert (result.refused, stored(result)) == ([], TRUTH_MWH)


@pytest.mark.parametrize(
    ("written", "kwh"),
    [
        (("1,234", "850.5"), (1234, 850.5)),
        (("1.234", "850,5"), (1234, 850.5)),
        (("1,234.5", "1,100"), (1234.5, 1100)),
        (("1.234", "850.5"), (1.234, 850.5)),
    ],
)
def test_the_other_cells_of_a_column_explain_an_unclear_one(
    written: tuple[str, str], kwh: tuple[float, float]
) -> None:
    lines = [f"2026-05-01 {11 + i}:00;{value}" for i, value in enumerate(written)]
    result = analyse("\n".join(["time;kWh", *lines]).encode(), unit="kWh")
    assert [float(row.energy_mwh) * 1000 for row in result.rows] == list(kwh)


def test_cells_that_contradict_each_other_settle_nothing() -> None:
    result = analyse(
        workbook(
            ("time", "kWh"),
            (datetime(2026, 5, 1, 10), 1234),
            (datetime(2026, 5, 1, 11), "850,5"),
            (datetime(2026, 5, 1, 12), "0.25"),
            (datetime(2026, 5, 1, 13), "1,234"),
        ),
        "xlsx",
    )
    assert [row.value for row in result.refused] == ["1,234"]
    assert [float(row.energy_mwh) for row in result.rows] == [1.234, 0.8505, 0.00025]


@pytest.mark.parametrize(
    ("heading", "scale"),
    [
        ("Üretim (kWh)", 1),
        ("Üretim (kW/h)", 1),
        ("Üretim (kW\u00b7h)", 1),
        ("Üretim kW-h", 1),
        ("Energy (kW h)", 1),
        ("Üretim kW/saat", 1),
        ("ENERJİ (KW/H)", 1),
        ("Üretim (MW/h)", 1000),
    ],
)
def test_energy_is_not_read_as_power_however_its_unit_is_written(heading: str, scale: int) -> None:
    quarters = [(at + timedelta(minutes=15 * i), kwh) for at, kwh in READINGS for i in range(4)]
    lines = [f"{at},{kwh / 4 / scale:.7f}" for at, kwh in quarters]
    result = analyse("\n".join([f"Tarih,{heading}", *lines]).encode())
    assert result.review["file_unit"] == ("kWh" if scale == 1 else "MWh")
    assert float(stored(result)) == pytest.approx(float(TRUTH_MWH))


@pytest.mark.parametrize("heading", ["Güç (kW)", "kW ham", "Power kW, hourly mean"])
def test_power_stays_power(heading: str) -> None:
    lines = [f"{at},{kwh}" for at, kwh in READINGS]
    result = analyse("\n".join(["Tarih," + f'"{heading}"', *lines]).encode())
    assert result.review["file_unit"] == "kW"


def test_a_reading_keeps_its_last_written_digit_and_whether_the_file_stated_a_status() -> None:
    plain = analyse(b"time;kW\n2026-05-01 11:00;1200\n2026-05-01 11:15;1100,5\n").rows
    assert [(r.last_digit_mwh, r.status_stated) for r in plain] == [
        (Decimal("0.00025"), False),
        (Decimal("0.000025"), False),
    ]
    (stated,) = analyse(b"Start,End,kWh,Status\n2026-05-01 11:00,2026-05-01 12:00,1200,OK\n").rows
    assert (stated.last_digit_mwh, stated.status_stated) == (Decimal("0.001"), True)

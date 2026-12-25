"""The hourly table behind a comparison mail, so its reader can count the figures again."""

from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from io import BytesIO
from typing import cast

from django.utils import translation
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from pyracast.outreach.departure import local
from pyracast.outreach.figures import Hour, LeftOut, Origin, Period
from pyracast.outreach.statement import coverage_text, span_name
from pyracast.plants.comparison_workbook import HEADER_FILL, HEADER_FONT
from pyracast.plants.models import ForecastSeries
from pyracast.plants.report_identity import safe_text, slug_part

type Cell = str | Decimal | int | datetime | None

_ENERGY = "0.000"
_MOMENT = "dd.mm.yyyy hh:mm"
_WRAP = Alignment(wrap_text=True, vertical="center")
_COLUMNS = (
    ("Saat başı", 18, _MOMENT),  # noqa: RUF001 -- Turkish copy.
    ("Üretim (MWh)", 12, _ENERGY),
    ("İlk KGÜP (MWh)", 12, _ENERGY),
    ("Pyracast (MWh)", 12, _ENERGY),
    ("KGÜP hatası (MWh)", 12, _ENERGY),  # noqa: RUF001 -- Turkish copy.
    ("Pyracast hatası (MWh)", 12, _ENERGY),  # noqa: RUF001 -- Turkish copy.
    ("Tahminin zamanı", 21, _MOMENT),  # noqa: RUF001 -- Turkish copy.
    ("Hesaba katılmadı", 24, ""),  # noqa: RUF001 -- Turkish copy.
    ("Devre dışı panel gücü (MWp)", 18, _ENERGY),  # noqa: RUF001 -- Turkish copy.
)
_LEFT_OUT = {
    LeftOut.NO_PRODUCTION: "Üretim verisi yok",
    LeftOut.WRONG_READING: "Üretim okuması yanlış",  # noqa: RUF001 -- Turkish copy.
    LeftOut.CLOCK: "Üretim saatleri güneşe uymuyor",
    LeftOut.NO_PLAN: "KGÜP yok",
    LeftOut.NO_FORECAST: "Tahmin yok",
}


def table_name(plant_name: str, period: Period) -> str:
    plant = slug_part(plant_name, fallback="santral")
    return f"pyracast-{plant}-{period.first:%Y-%m}-{period.last:%Y-%m}.xlsx"


def comparison_table(
    plant_name: str, periods: Sequence[Period], read_at: datetime, *, public: bool
) -> bytes:
    workbook = Workbook()
    workbook.properties.creator = workbook.properties.lastModifiedBy = "Pyracast"
    summary = cast(Worksheet, workbook.active)
    summary.title = "Özet"
    with translation.override("tr"):
        _summary(summary, plant_name, periods, read_at, public=public)
    _hours(workbook.create_sheet("Saatler"), periods)
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def _put(sheet: Worksheet, row: int, column: int, value: Cell, number_format: str = "") -> None:
    cell = sheet.cell(row, column)
    if isinstance(value, str):
        cell.value = safe_text(value)
        cell.data_type = "s"
        cell.alignment = _WRAP
    elif value is not None:
        cell.value = value
        cell.number_format = number_format or cell.number_format


def _wall_time(moment: datetime) -> datetime:
    return local(moment).replace(tzinfo=None)


def _method_name(version: str) -> str:
    return ForecastSeries(version).label if version in ForecastSeries else version


def _summary(
    sheet: Worksheet,
    plant_name: str,
    periods: Sequence[Period],
    read_at: datetime,
    *,
    public: bool,
) -> None:
    months = [month for period in periods for month in period.months]
    methods = sorted({name for month in months for name in month.methods})
    rows: list[tuple[str, Cell, str]] = [("Santral", plant_name, "")]
    for period in periods:
        span = span_name(period.first, period.last)
        rows += [
            ("Dönem", span, ""),
            ("Hesaba katılan", coverage_text(period), ""),  # noqa: RUF001 -- Turkish copy.
            ("Ortalama saatlik hata, ilk KGÜP (MWh)", period.mean_plan_error, _ENERGY),
            ("Ortalama saatlik hata, Pyracast (MWh)", period.mean_error, _ENERGY),
        ]
    rows += [
        ("Hata", "Saatlik üretim ile tahmin arasındaki farkın mutlak değeri", ""),  # noqa: RUF001 -- Turkish copy.
        (
            "Üretim",
            "EPİAŞ Şeffaflık Platformu, gerçek zamanlı üretim" if public else "Uzlaştırma sayacı",  # noqa: RUF001 -- Turkish copy.
            "",
        ),
        ("KGÜP", "EPİAŞ Şeffaflık Platformu, ilk sürüm", ""),  # noqa: RUF001 -- Turkish copy.
        ("Yöntem", ", ".join(map(_method_name, methods)), ""),
        ("Verinin okunduğu zaman", _wall_time(read_at), _MOMENT),
    ]
    sheet.column_dimensions["A"].width = 26
    sheet.column_dimensions["B"].width = 34
    for index, (label, value, number_format) in enumerate(rows, 1):
        _put(sheet, index, 1, label)
        sheet.cell(index, 1).font = Font(bold=True)
        _put(sheet, index, 2, value, number_format)
        sheet.cell(index, 2).alignment = Alignment(
            horizontal="left", wrap_text=True, vertical="center"
        )


def _hours(sheet: Worksheet, periods: Sequence[Period]) -> None:
    sheet.freeze_panes = "B2"
    for column, (title, width, _format) in enumerate(_COLUMNS, 1):
        _put(sheet, 1, column, title)
        header = sheet.cell(1, column)
        header.font, header.fill = HEADER_FONT, HEADER_FILL
        sheet.column_dimensions[get_column_letter(column)].width = width
    months = {month.first: month for period in periods for month in period.months}
    rows = (
        _row(hour, month.origin)
        for _, month in sorted(months.items(), key=lambda item: item[0])
        for hour in month.hours
    )
    last = 1
    for last, row in enumerate(rows, 2):
        for column, (value, (_title, _width, number_format)) in enumerate(
            zip(row, _COLUMNS, strict=True), 1
        ):
            _put(sheet, last, column, value, number_format)
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(_COLUMNS))}{last}"


def _row(hour: Hour, origin: Origin) -> tuple[Cell, ...]:
    errors, left_out = hour.errors, hour.left_out
    made: Cell = None
    if hour.issued_at is not None:
        made = _wall_time(hour.issued_at.astimezone(UTC))
    elif hour.forecast is not None and origin == Origin.RECALCULATED:
        made = "Sonradan hesaplandı"  # noqa: RUF001 -- Turkish copy.
    return (
        _wall_time(hour.start),
        hour.production,
        hour.plan,
        hour.forecast,
        errors.plan if errors else None,
        errors.ours if errors else None,
        made,
        _LEFT_OUT[left_out] if left_out else None,
        _power_out(hour),
    )


def _power_out(hour: Hour) -> Cell:
    if hour.power_out is None:
        return None
    return "Bilinmiyor" if hour.power_out.mwp is None else hour.power_out.mwp

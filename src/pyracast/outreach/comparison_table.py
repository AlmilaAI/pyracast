"""The hourly table behind a comparison mail, so its reader can count the figures again."""

from collections.abc import Sequence
from datetime import datetime

from django.utils import translation

from pyracast.outreach.departure import local
from pyracast.outreach.figures import Hour, LeftOut, Origin, Period
from pyracast.outreach.pack_copy import (
    FIRST_KGUP_PLAN_SOURCE,
    KGUP_METHOD,
    MODEL_FORECAST_METHOD,
)
from pyracast.outreach.statement import coverage_text, forecast_label, span_name
from pyracast.plants.report_identity import slug_part
from pyracast.xlsx import (
    CellValue,
    Column,
    ColumnKind,
    FactRow,
    FactsSheet,
    TableSheet,
    Workbook,
    moment,
    number,
    render,
    text,
)

_ENERGY_DECIMALS = 3
_COLUMNS = (
    Column("Saat başı", ColumnKind.MOMENT),  # noqa: RUF001 -- Turkish copy.
    Column("Üretim (MWh)", ColumnKind.NUMBER, decimals=_ENERGY_DECIMALS),
    Column("KGÜP (MWh)", ColumnKind.NUMBER, decimals=_ENERGY_DECIMALS),
    Column("KGÜP hatası (MWh)", ColumnKind.NUMBER, decimals=_ENERGY_DECIMALS),  # noqa: RUF001 -- Turkish copy.
    Column("Tahmin hatası (MWh)", ColumnKind.NUMBER, decimals=_ENERGY_DECIMALS),  # noqa: RUF001 -- Turkish copy.
    Column("Hesaba katılmadı", ColumnKind.TEXT),  # noqa: RUF001 -- Turkish copy.
    Column("Devre dışı panel gücü (MWp)", ColumnKind.NUMBER, decimals=_ENERGY_DECIMALS),  # noqa: RUF001 -- Turkish copy.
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
    with translation.override("tr"):
        summary = _summary_sheet(plant_name, periods, read_at, public=public)
    hours = _hours_sheet(periods)
    return render(Workbook(sheets=(summary, hours), constant_memory=True))


def _summary_sheet(
    plant_name: str,
    periods: Sequence[Period],
    read_at: datetime,
    *,
    public: bool,
) -> FactsSheet:
    facts: list[FactRow] = [FactRow("Santral", text(plant_name))]
    for period in periods:
        span = span_name(period.first, period.last)
        facts += [
            FactRow("Dönem", text(span)),
            FactRow("Hesaba katılan", text(coverage_text(period))),  # noqa: RUF001 -- Turkish copy.
            FactRow(
                "Ortalama saatlik hata, KGÜP (MWh)",
                number(period.mean_plan_error, decimals=_ENERGY_DECIMALS),
            ),
            FactRow(
                f"Ortalama saatlik hata, {forecast_label(period.origin)} (MWh)",
                number(period.mean_error, decimals=_ENERGY_DECIMALS),
            ),
        ]
    if any(period.origin == Origin.ISSUED for period in periods):
        facts.append(FactRow("Yöntem", text(KGUP_METHOD)))
    if any(period.origin == Origin.RECALCULATED for period in periods):
        facts.append(FactRow("Model tahmini", text(MODEL_FORECAST_METHOD)))
    facts += [
        FactRow(
            "Hata",
            text("Saatlik üretim ile tahmin arasındaki farkın mutlak değeri"),  # noqa: RUF001 -- Turkish copy.
        ),
        FactRow(
            "Üretim",
            text(
                "EPİAŞ Şeffaflık Platformu, gerçek zamanlı üretim"  # noqa: RUF001 -- Turkish copy.
                if public
                else "Uzlaştırma sayacı"  # noqa: RUF001 -- Turkish copy.
            ),
        ),
        FactRow("KGÜP", text(FIRST_KGUP_PLAN_SOURCE)),
        FactRow("Verinin okunduğu zaman", moment(local(read_at))),
    ]
    return FactsSheet(name="Özet", header=("Bilgi", "Değer"), facts=tuple(facts))


def _hours_sheet(periods: Sequence[Period]) -> TableSheet:
    months = {month.first: month for period in periods for month in period.months}
    origins = {month.origin for month in months.values()}
    mixed = len(origins) > 1
    label = "Tahmin" if mixed else forecast_label(next(iter(origins)))
    columns: tuple[Column, ...] = (
        *_COLUMNS[:3],
        Column(f"{label} (MWh)", ColumnKind.NUMBER, decimals=_ENERGY_DECIMALS),
        *_COLUMNS[3:],
    )
    if mixed:
        columns = (*columns, Column("Tahminin türü", ColumnKind.TEXT))
    rows = (
        (*_row(hour), text(forecast_label(month.origin))) if mixed else _row(hour)
        for _, month in sorted(months.items(), key=lambda item: item[0])
        for hour in month.hours
    )
    return TableSheet(
        name="Saatler",
        columns=columns,
        rows=rows,
        freeze_columns=1,
        auto_filter=True,
    )


def _row(hour: Hour) -> tuple[CellValue, ...]:
    errors, left_out = hour.errors, hour.left_out
    return (
        moment(local(hour.start)),
        number(hour.production, decimals=_ENERGY_DECIMALS),
        number(hour.plan, decimals=_ENERGY_DECIMALS),
        number(hour.forecast, decimals=_ENERGY_DECIMALS),
        number(errors.plan if errors else None, decimals=_ENERGY_DECIMALS),
        number(errors.ours if errors else None, decimals=_ENERGY_DECIMALS),
        text(_LEFT_OUT[left_out] if left_out else None),
        _power_out(hour),
    )


def _power_out(hour: Hour) -> CellValue:
    if hour.power_out is None:
        return number(None)
    if hour.power_out.mwp is None:
        return text("Bilinmiyor")
    return number(hour.power_out.mwp, decimals=_ENERGY_DECIMALS)

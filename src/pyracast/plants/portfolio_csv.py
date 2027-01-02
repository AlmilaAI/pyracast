from __future__ import annotations

import io
import unicodedata
from collections.abc import Iterator
from datetime import datetime
from decimal import Decimal
from math import isfinite
from zoneinfo import ZoneInfo

from pyracast.plants.portfolio_types import PortfolioDay, PortfolioFlatRow
from pyracast.plants.report_identity import clean_label, slug_part

CSV_MIME = "text/csv; charset=utf-8"
CSV_HEADERS = (
    "delivery_date",
    "start_time",
    "plant_id",
    "plant_name",
    "eic",
    "measurement_basis",
    "forecast_mwh",
    "status",
    "provisional",
    "outage_status",
    "outage_impact_mwh",
)
_FORMULA_LEADING_CHARS = frozenset({"=", "+", "-", "@", "\t", "\r", "\n"})
_CSV_QUOTE_CHARS = frozenset({",", '"', "\r", "\n"})


def portfolio_flat_rows(portfolio: PortfolioDay) -> Iterator[PortfolioFlatRow]:
    """Yield flat daylight-hour rows ordered by (delivery_date, start_time, plant_id)."""
    by_start: dict[datetime, list[PortfolioFlatRow]] = {}
    for plant in portfolio.plants:
        for start_utc in plant.daylight_hours:
            hour = plant.hours.get(start_utc)
            row = PortfolioFlatRow(
                delivery_date=portfolio.delivery_date,
                start_utc=start_utc,
                plant_id=plant.plant_id,
                plant_name=plant.display_name,
                eic=plant.eic,
                measurement_basis=plant.measurement_basis,
                forecast_mwh=None if hour is None else hour.forecast_mwh,
                status=plant.status,
                provisional_record_days=plant.provisional_record_days,
                outage_status=plant.outage_status if hour is None else hour.outage_status,
                outage_impact_mwh=None if hour is None else hour.outage_impact_mwh,
            )
            by_start.setdefault(start_utc, []).append(row)
    for start_utc in sorted(by_start):
        yield from sorted(by_start[start_utc], key=lambda item: item.plant_id)


def _strip_leading_ignorable(text: str) -> str:
    idx = 0
    length = len(text)
    while idx < length:
        ch = text[idx]
        if ch.isspace() or unicodedata.category(ch) in {"Cc", "Cf"}:
            idx += 1
        else:
            break
    return text[idx:]


def _prepare_csv_text(value: str) -> tuple[str, bool]:
    cleaned = clean_label(value)
    if not cleaned:
        return "", False
    normalized = unicodedata.normalize("NFKC", cleaned)
    stripped = _strip_leading_ignorable(normalized)
    if (stripped and stripped[0] in _FORMULA_LEADING_CHARS) or normalized[
        0
    ] in _FORMULA_LEADING_CHARS:
        return "\t" + cleaned, True
    return cleaned, False


def neutralize_csv_text(value: str) -> str:
    """Neutralize spreadsheet formula triggers in text fields for Excel/Calc ingestion.

    Leading whitespace, control/format characters and Unicode compatibility equivalents are
    inspected so values like ' =SUM(A1)', '\\u200b=1+1' or fullwidth equals (U+FF1D) cannot
    bypass the guard. Risky text is prefixed with a tab character and written quoted in CSV.
    """
    return _prepare_csv_text(value)[0]


def _encode_csv_field(value: str, *, force_quote: bool = False) -> str:
    if force_quote or any(ch in _CSV_QUOTE_CHARS for ch in value):
        return '"' + value.replace('"', '""') + '"'
    return value


def _format_mwh(value: float | None) -> str:
    if value is None or not isfinite(value):
        return ""
    # Preserve full source precision without scientific notation and normalize -0.0 to 0.
    rendered = format(Decimal(str(value + 0.0)), "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return rendered


def portfolio_csv_filename(portfolio: PortfolioDay) -> str:
    workspace = slug_part(portfolio.workspace_name, fallback="workspace")
    return f"pyracast-w{portfolio.tenant_id}-{workspace}-{portfolio.delivery_date}-portfolio.csv"


def render_portfolio_csv(portfolio: PortfolioDay) -> bytes:
    """Render the flat portfolio daylight-hour table as UTF-8 BOM RFC 4180 CSV."""
    zone = ZoneInfo(portfolio.timezone)
    buffer = io.StringIO()
    buffer.write(",".join(CSV_HEADERS) + "\r\n")
    for row in portfolio_flat_rows(portfolio):
        local_start = row.start_utc.astimezone(zone)
        name_text, name_quoted = _prepare_csv_text(row.plant_name)
        eic_text, eic_quoted = _prepare_csv_text(row.eic)
        fields = (
            _encode_csv_field(row.delivery_date.isoformat()),
            _encode_csv_field(f"{local_start:%H:%M}"),
            _encode_csv_field(str(row.plant_id)),
            _encode_csv_field(name_text, force_quote=name_quoted),
            _encode_csv_field(eic_text, force_quote=eic_quoted),
            _encode_csv_field(row.measurement_basis.value),
            _encode_csv_field(_format_mwh(row.forecast_mwh)),
            _encode_csv_field(row.status.value),
            _encode_csv_field("false" if row.provisional_record_days is None else "true"),
            _encode_csv_field(row.outage_status.value),
            _encode_csv_field(_format_mwh(row.outage_impact_mwh)),
        )
        buffer.write(",".join(fields) + "\r\n")
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")

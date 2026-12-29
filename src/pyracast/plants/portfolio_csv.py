from __future__ import annotations

import csv
import io
import unicodedata
from collections.abc import Iterator
from datetime import datetime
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
    "outage_status",
    "outage_impact_mwh",
)
_FORMULA_LEADING_CHARS = frozenset({"=", "+", "-", "@", "\t", "\r", "\n"})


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
                outage_status=plant.outage_status,
                outage_impact_mwh=None if hour is None else hour.outage_impact_mwh,
            )
            by_start.setdefault(start_utc, []).append(row)
    for start_utc in sorted(by_start):
        yield from sorted(by_start[start_utc], key=lambda item: item.plant_id)


def neutralize_csv_text(value: str) -> str:
    """Neutralize spreadsheet formula triggers in text fields for Excel/Calc ingestion.

    Leading whitespace and Unicode compatibility equivalents are inspected so values like
    ' =SUM(A1)' or fullwidth equals (U+FF1D) cannot bypass the check. Safe text is returned
    unchanged; risky text is prefixed with a tab character (quoted by RFC 4180 csv.writer).
    """
    cleaned = clean_label(value)
    if not cleaned:
        return ""
    normalized = unicodedata.normalize("NFKC", cleaned).lstrip()
    if normalized and normalized[0] in _FORMULA_LEADING_CHARS:
        return "\t" + cleaned
    return cleaned


def _format_mwh(value: float | None) -> str:
    if value is None or not isfinite(value):
        return ""
    # Normalize -0.0 to 0.0 and format with fixed 3-decimal MWh precision (dot decimal).
    return f"{value + 0.0:.3f}"


def portfolio_csv_filename(portfolio: PortfolioDay) -> str:
    workspace = slug_part(portfolio.workspace_name, fallback="workspace")
    return f"pyracast-w{portfolio.tenant_id}-{workspace}-{portfolio.delivery_date}-portfolio.csv"


def render_portfolio_csv(portfolio: PortfolioDay) -> bytes:
    """Render the flat portfolio daylight-hour table as UTF-8 BOM RFC 4180 CSV."""
    zone = ZoneInfo(portfolio.timezone)
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter=",", lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    writer.writerow(CSV_HEADERS)
    for row in portfolio_flat_rows(portfolio):
        local_start = row.start_utc.astimezone(zone)
        writer.writerow(
            (
                row.delivery_date.isoformat(),
                f"{local_start:%H:%M}",
                str(row.plant_id),
                neutralize_csv_text(row.plant_name),
                neutralize_csv_text(row.eic),
                row.measurement_basis.value,
                _format_mwh(row.forecast_mwh),
                row.status.value,
                row.outage_status.value,
                _format_mwh(row.outage_impact_mwh),
            )
        )
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")

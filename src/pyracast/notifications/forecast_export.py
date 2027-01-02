from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from math import fsum
from typing import Any, cast
from zoneinfo import ZoneInfo

from django.http import Http404
from django.utils.translation import gettext as _

from pyracast.errors import UNEXPECTED, ConflictError, DomainError, ErrorCode
from pyracast.incidents.evidence import IncidentEvidence
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.other_figure import OpenOutageItem
from pyracast.notifications.models import ForecastMailUpdateStatus
from pyracast.notifications.presentation import present_report
from pyracast.notifications.report_data import ReportContext, ReportDay, plant_back_at
from pyracast.notifications.workbook import (
    build_workbook,
    distinct_outage_labels,
    return_hour_choices,
)
from pyracast.plants.display_units import (
    DisplayUnits,
    DisplayUnitsPayload,
    round_energy_decimal,
)
from pyracast.plants.incident_forecasts import stands_for_price
from pyracast.plants.intervals import DEFAULT_FORECAST_INTERVAL_MINUTES
from pyracast.plants.models import Plant
from pyracast.plants.report_identity import export_stem, mail_plant_name
from pyracast.xlsx.hourly_offer import hourly_offer_workbook


def _needs_plant_id(tenant_id: int, region_id: int, plant_name: str) -> bool:
    others = (
        Plant.objects.active()
        .filter(region__tenant_id=tenant_id)
        .exclude(region_id=region_id)
        .values_list("name", flat=True)
    )
    label = mail_plant_name(plant_name, short=True).casefold()
    return any(mail_plant_name(other, short=True).casefold() == label for other in others)


def _update_status_for(outlook: Mapping[str, Any]) -> tuple[str, str | None]:
    update = cast(Mapping[str, Any] | None, outlook.get("forecast_update")) or {}
    state = update.get("state")
    if state == "updating":
        return ForecastMailUpdateStatus.UPDATING, None
    if state == "failed":
        as_of = update.get("updated_at")
        if as_of is None:
            issue = outlook.get("issue")
            moment = getattr(issue, "issued_at", None) or getattr(issue, "slot_at", None)
            as_of = moment.isoformat() if isinstance(moment, datetime) else None
        return ForecastMailUpdateStatus.FAILED, as_of if isinstance(as_of, str) else None
    return "", None


def forecast_workbook(
    outlook: Mapping[str, Any], *, offer: Decimal | None = None
) -> tuple[bytes, str]:
    """Build the forecast workbook for a single day using the same builder as the daily email."""
    normal = cast(dict[str, object] | None, outlook.get("result"))
    if normal is None:
        raise Http404
    target_date = date.fromisoformat(str(outlook["date"]))
    timezone_name = str(outlook["timezone"])
    meta = cast(Mapping[str, Any], outlook["export_meta"])
    now = cast(datetime, meta["now"])
    today = cast(date, meta["today"])
    display_units = cast(DisplayUnitsPayload, meta["display_units"])
    known_stops = cast(tuple[IncidentEvidence, ...], meta["known_stops"])

    issue = outlook.get("issue")
    slot_at = getattr(issue, "slot_at", None)
    scenario = cast(Mapping[str, Any] | None, outlook.get("outage_scenario"))
    update_status, update_as_of = _update_status_for(outlook)
    resolution_minutes = cast(
        int, normal.get("resolution_minutes", DEFAULT_FORECAST_INTERVAL_MINUTES)
    )
    row = ReportDay(
        date=target_date.isoformat(),
        slot_at=slot_at.isoformat() if isinstance(slot_at, datetime) else None,
        normal=normal,
        outage=cast(dict[str, object], scenario["result"]) if scenario is not None else None,
        outage_status=cast(str, scenario["status"]) if scenario is not None else None,
        incident_revision_ids=(
            list(cast(list[int], scenario.get("incident_revision_ids", [])))
            if scenario is not None
            else []
        ),
        issue_id=None,
        version_id=None,
        served_minutes=resolution_minutes,
        overlay_revision_ids=[],
        update_status=update_status,
        update_as_of=update_as_of,
        other=cast(dict[str, Any] | None, outlook.get("other_figure")),
    )
    sale = outlook.get("offer")
    if offer is not None and (
        not sale or not sale["upload"] or offer != Decimal(str(sale["minimum"]))
    ):
        raise ConflictError(ErrorCode.CONFLICT)
    if sale:
        row["offer"] = sale
    if scenario is not None and stands_for_price(scenario):
        row["price_stop"] = True
    row["grid_limits"] = [
        item
        for item in cast(list[dict[str, object]], outlook.get("day_outages") or [])
        if item.get("grid_limit_mw") is not None
    ]
    if (return_hours := outlook.get("return_hours")) is not None:
        row["return_hours"] = cast(dict[str, object], return_hours)

    tenant_id = cast(int, outlook["tenant_id"])
    region_id = cast(int, outlook["region_id"])
    plant_name = str(outlook["plant_name"])
    context = ReportContext(
        tenant_id=tenant_id,
        workspace_name=str(outlook["workspace_name"]),
        region_id=region_id,
        open_losses=[],
        plant_id=cast(int | None, outlook.get("plant_id")),
        plant_name=plant_name,
        show_plant_id=_needs_plant_id(tenant_id, region_id, plant_name),
        timezone=timezone_name,
        resolution_minutes=resolution_minutes,
        display_units=display_units,
        days=[row],
    )
    raw_context = cast(dict[str, object], context)
    if (record_days := outlook.get("provisional_record_days")) is not None:
        raw_context["provisional_record_days"] = record_days
    if (assumed := outlook.get("assumed_state")) is not None:
        raw_context["assumed_state"] = assumed
    update = cast(Mapping[str, Any] | None, outlook.get("forecast_update")) or {}
    if target_date >= today:
        back_at = plant_back_at(known_stops, now, local_day_bounds(target_date, timezone_name)[1])
        if back_at is not None:
            raw_context["plant_back_at"] = back_at.isoformat()

    report = present_report(
        raw_context,
        prepared_at=now,
        stale=outlook.get("freshness") == "stale",
    )
    made_at = _made_at(outlook, update)
    stamp = f"-{made_at.astimezone(ZoneInfo(timezone_name)):%Y%m%dT%H%M}" if made_at else ""
    stem = f"{export_stem(report)}-{target_date.isoformat()}{stamp}"
    if offer is not None and sale:
        return hourly_offer_workbook(sale["levels"], sale["lots"]), f"{stem}-gop.xlsx"
    filename = f"{stem}-{_('forecast')}.xlsx"
    return build_workbook(report), filename


def _made_at(outlook: Mapping[str, Any], update: Mapping[str, Any]) -> datetime | None:
    raw = update.get("updated_at")
    if isinstance(raw, str) and raw:
        return datetime.fromisoformat(raw)
    if isinstance(raw, datetime):
        return raw
    issue = outlook.get("issue")
    for attr in ("slot_at", "issued_at"):
        moment = getattr(issue, attr, None)
        if isinstance(moment, datetime):
            return moment
    return None


def forecast_return_hour_trial(
    outlook: Mapping[str, Any],
    return_at: tuple[int, ...] | None,
    language: str,
) -> dict[str, object] | None:
    """Evaluate one return-hour choice using the workbook's rules, labels, and rounding."""
    raw = cast(Mapping[str, Any] | None, outlook.get("return_hours"))
    normal = cast(Mapping[str, Any] | None, outlook.get("result"))
    if raw is None or normal is None:
        return None
    outages = tuple(
        OpenOutageItem(
            effect=str(row["effect"]),
            stations_out=tuple(int(n) for n in row.get("stations_out") or ()),
            grid_limit_mw=row.get("grid_limit_mw"),
            available_dc_mw=(
                None if row.get("available_dc_mw") is None else float(row["available_dc_mw"])
            ),
        )
        for row in cast(list[Mapping[str, Any]], raw["outages"])
    )
    hours = tuple(str(h) for h in cast(list[str], raw.get("hours") or ()))
    hourly_states = cast(list[dict[str, float]], raw["hourly_states"])
    quarter_states = cast(list[dict[str, float]], raw.get("quarter_states") or [])
    if not outages or not hours or len(hourly_states) != (1 << len(outages)):
        return None

    chosen = (0,) * len(outages) if return_at is None else return_at
    if len(chosen) != len(outages) or any(c < 0 or c > len(hours) for c in chosen):
        raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="return_at")

    zone = ZoneInfo(str(outlook["timezone"]))
    meta = cast(Mapping[str, Any], outlook["export_meta"])
    units = DisplayUnits.from_payload(cast(DisplayUnitsPayload, meta["display_units"]))
    labels = distinct_outage_labels(outages, units)
    hour_dts = tuple(datetime.fromisoformat(h).astimezone(UTC) for h in hours)
    choices = return_hour_choices(hour_dts, zone)
    thresholds = tuple(choices[c][1] for c in chosen)
    index_by_hour = {dt: idx for idx, dt in enumerate(hour_dts)}
    first_lit = hour_dts[0]

    def mask_for(instant: datetime) -> int:
        hour = instant.replace(minute=0, second=0, microsecond=0)
        idx = index_by_hour.get(hour)
        if idx is not None:
            return sum(1 << bit for bit, t in enumerate(thresholds) if t > idx)
        if hour < first_lit:
            return sum(1 << bit for bit, t in enumerate(thresholds) if t > 0)
        return 0

    resolution = int(normal.get("resolution_minutes", DEFAULT_FORECAST_INTERVAL_MINUTES))
    source = (
        quarter_states
        if resolution == 15 and len(quarter_states) == len(hourly_states)
        else hourly_states
    )
    factor = 60.0 / resolution
    intervals: list[dict[str, object]] = []
    for row in cast(list[Mapping[str, Any]], normal.get("intervals") or ()):
        start_iso = str(row["start"])
        start_dt = datetime.fromisoformat(start_iso).astimezone(UTC)
        energy = source[mask_for(start_dt)].get(start_dt.isoformat())
        intervals.append(
            {
                "start": start_iso,
                "end": str(row["end"]),
                "energy_mwh": energy,
                "mean_power_mw": None if energy is None else energy * factor,
                "complete": energy is not None,
            }
        )

    day_start, day_end = local_day_bounds(
        date.fromisoformat(str(outlook["date"])), str(outlook["timezone"])
    )
    daylight_sum = fsum(
        hourly_states[sum(1 << bit for bit, t in enumerate(thresholds) if t > idx)][h]
        for idx, h in enumerate(hours)
    )
    normal_daylight = cast(Mapping[str, Any], normal.get("daylight") or {})
    trial_result: dict[str, object] = {
        "start": normal.get("start", day_start.astimezone(UTC).isoformat()),
        "end": normal.get("end", day_end.astimezone(UTC).isoformat()),
        "resolution_minutes": resolution,
        "complete": True,
        "energy_mwh": daylight_sum,
        "daylight": {
            "status": normal_daylight.get("status", "normal"),
            "complete": True,
            "energy_mwh": daylight_sum,
            "windows": normal_daylight.get("windows", []),
        },
        "intervals": intervals,
    }

    decimals = units.hourly_decimals + (3 if units.scale == 1000 else 0)
    plan_lines: list[str] = []
    cursor = day_start
    while cursor < day_end:
        key = cursor.astimezone(UTC).isoformat()
        val = hourly_states[mask_for(cursor.astimezone(UTC))].get(key, 0.0)
        formatted = str(round_energy_decimal(val, scale=1, decimals=decimals))
        if language.startswith("tr"):
            formatted = formatted.replace(".", ",")
        plan_lines.append(formatted)
        cursor += timedelta(hours=1)

    return {
        "outages": [
            {"label": label, "choice": str(c)} for label, c in zip(labels, chosen, strict=True)
        ],
        "choices": [{"value": str(i), "label": label} for i, (label, _, _) in enumerate(choices)],
        "result": trial_result,
        "plan_column": "\n".join(plan_lines) if plan_lines else None,
    }

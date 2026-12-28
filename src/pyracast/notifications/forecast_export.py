from collections.abc import Mapping
from datetime import date, datetime
from typing import Any, cast
from zoneinfo import ZoneInfo

from django.http import Http404
from django.utils.translation import gettext as _

from pyracast.incidents.evidence import IncidentEvidence
from pyracast.local_time import local_day_bounds
from pyracast.notifications.models import ForecastMailUpdateStatus
from pyracast.notifications.presentation import present_report
from pyracast.notifications.report_data import ReportContext, ReportDay, _plant_back_at
from pyracast.notifications.workbook import build_workbook
from pyracast.plants.display_units import DisplayUnitsPayload
from pyracast.plants.intervals import DEFAULT_FORECAST_INTERVAL_MINUTES
from pyracast.plants.models import Plant
from pyracast.plants.report_identity import export_stem, mail_plant_name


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


def forecast_workbook(outlook: Mapping[str, Any]) -> tuple[bytes, str]:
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
    if (assumed := outlook.get("assumed_state")) is not None:
        raw_context["assumed_state"] = assumed
    update = cast(Mapping[str, Any] | None, outlook.get("forecast_update")) or {}
    if target_date >= today and not update.get("showing_as_issued"):
        back_at = _plant_back_at(known_stops, now, local_day_bounds(target_date, timezone_name)[1])
        if back_at is not None:
            raw_context["plant_back_at"] = back_at.isoformat()

    report = present_report(
        raw_context,
        prepared_at=now,
        stale=outlook.get("freshness") == "stale",
    )
    made_at = _made_at(outlook, update)
    stamp = f"-{made_at.astimezone(ZoneInfo(timezone_name)):%Y%m%dT%H%M}" if made_at else ""
    filename = f"{export_stem(report)}-{target_date.isoformat()}{stamp}-{_('forecast')}.xlsx"
    return build_workbook(report), filename


def _made_at(outlook: Mapping[str, Any], update: Mapping[str, Any]) -> datetime | None:
    if update.get("as_issued_available") and not update.get("showing_as_issued"):
        raw = update.get("updated_at")
        if isinstance(raw, str):
            return datetime.fromisoformat(raw)
        if isinstance(raw, datetime):
            return raw
    issue = outlook.get("issue")
    for attr in ("slot_at", "issued_at"):
        moment = getattr(issue, attr, None)
        if isinstance(moment, datetime):
            return moment
    return None

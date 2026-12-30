import hashlib
import json
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import cache
from typing import Any, Protocol, cast
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.utils import timezone

from pyracast.accounts.authorization import WorkspaceAccess, authorize
from pyracast.db import read_snapshot
from pyracast.errors import UNEXPECTED, UNKNOWN_FORECAST, ConflictError, DomainError, ErrorCode
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import with_latest_capacity
from pyracast.plants.display_units import plant_display_units
from pyracast.plants.forecast_selection import RequestedMode
from pyracast.plants.forecasting import missing_forecast, require_resolution
from pyracast.plants.incident_forecasts import KnownOutages
from pyracast.plants.intervals import DEFAULT_FORECAST_INTERVAL_MINUTES, plant_forecast_interval
from pyracast.plants.issue_choice import Chosen, chosen_days
from pyracast.plants.issued_forecasts import call_updates
from pyracast.plants.method_outlook import (
    DayOutagesReader,
    MorningForecast,
    OtherFigureReader,
    OutageReplay,
    ReturnHoursAvailableReader,
    ReturnHoursReader,
    display_changed,
    method_outlook,
    result_to_act_on,
)
from pyracast.plants.models import MethodIssueOrigin, MethodIssueStatus, Plant
from pyracast.plants.plan_source import OfficialPlanRead
from pyracast.plants.production import plant_today
from pyracast.plants.regime import with_latest_regime
from pyracast.regions.delivery import forecasts_off_since, last_shown_day
from pyracast.regions.models import Region, active_region
from pyracast.stored_data import DamagedStoredDataError, log_fault, stored_data

FORECAST_DAYS = range(-366, 3)
UPDATE_LATE_AFTER = timedelta(seconds=60)
NO_FORECAST_UPDATE: dict[str, object] = {
    "state": "none",
    "updated_at": None,
    "late": False,
}


type FailedReplacements = Callable[[Plant, datetime, set[int]], set[int]]


class PendingCallsReader(Protocol):
    def __call__(
        self,
        plant: Plant,
        now: datetime,
        *,
        target_dates: Iterable[date] | None = None,
    ) -> Collection[tuple[datetime, datetime, str]]: ...


def pending_for(
    plant: Plant, now: datetime, days: Sequence[date], reader: PendingCallsReader | None
) -> Callable[[], Collection[tuple[datetime, datetime, str]]]:
    @cache
    def read() -> Collection[tuple[datetime, datetime, str]]:
        if reader is None or plant.forecast_updates_dirty_since is None:
            return ()
        return reader(plant, now, target_dates=days)

    return read


@dataclass(frozen=True, slots=True)
class OutlookReadings:
    """What a forecast day tells from the plant's readings; `unavailable` while they cannot be
    read, which leaves the forecast itself as it is."""

    unavailable: bool = False
    latest_usable_day: date | None = None
    production_by_upload: bool = False
    has_confirmed_file: bool = False
    old_production_day: date | None = None
    forecast_reasons: Sequence[object] = ()


class OutlookReadingsReader(Protocol):
    def __call__(
        self, plant: Plant, now: datetime, target_date: date, shown: Chosen | None, *, coming: bool
    ) -> OutlookReadings: ...


def _forecast_update_payload(
    plant: Plant,
    chosen: Chosen,
    *,
    now: datetime,
    target_date: date,
    today: date,
    resolution_minutes: int,
    pending: Callable[[], Collection[tuple[datetime, datetime, str]]],
    failed_replacements: FailedReplacements | None,
    withheld: bool = False,
) -> dict[str, object]:
    if chosen.issue is None:
        return NO_FORECAST_UPDATE
    changed = display_changed(
        plant,
        chosen.version,
        chosen.issue,
        resolution_minutes=resolution_minutes,
        today=today,
    )
    updated = chosen.version is not None and changed
    updated_at = chosen.version.committed_at if updated and chosen.version is not None else None
    retry_at = None
    waiting_since: datetime | None = None
    if withheld and chosen.issue.origin == MethodIssueOrigin.RETROSPECTIVE:
        failed = failed_replacements and failed_replacements(plant, now, {chosen.issue.pk})
        state = "failed" if failed else "updating"
    elif target_date < today and not withheld:
        state = "updated" if updated else "none"
    else:
        update = call_updates(plant, [chosen.issue], pending())[chosen.issue.pk]
        retry_at = update.retry_at
        waiting_since = update.waiting_since
        if update.failed:
            state = "failed"
        elif withheld or waiting_since is not None:
            state = "updating"
        else:
            state = "updated" if updated else "none"
    if state == "failed":
        updated_at = chosen.version.committed_at if chosen.version else chosen.issue.issued_at
    late = (
        state == "updating"
        and waiting_since is not None
        and now - waiting_since >= UPDATE_LATE_AFTER
    )
    return {
        "state": state,
        "retry_at": retry_at,
        "updated_at": updated_at,
        "late": late,
    }


def plant_outlook(
    access: WorkspaceAccess,
    tenant_id: int,
    region_id: int,
    plant_id: int,
    *,
    target_date: date,
    resolution_minutes: int | None = None,
    forecast_id: int | None = None,
    mode: RequestedMode = "auto",
    comparison: Callable[
        [Plant, date, datetime, Mapping[str, Any] | None, Collection[int], MorningForecast | None],
        dict[str, object],
    ]
    | None = None,
    forecast_basis: Callable[[Chosen], dict[str, object] | None] | None = None,
    assumed_state: Callable[[Chosen], Mapping[str, object] | None] | None = None,
    readings: OutlookReadingsReader | None = None,
    replay: OutageReplay | None = None,
    pending_calls: PendingCallsReader | None = None,
    failed_replacements: FailedReplacements | None = None,
    official_plan_read: OfficialPlanRead | None = None,
    refresh_state: Callable[[Plant, date, datetime], str] | None = None,
    other_figure: OtherFigureReader | None = None,
    return_hours_available: ReturnHoursAvailableReader | None = None,
    day_outages: DayOutagesReader | None = None,
    return_hours: ReturnHoursReader | None = None,
    include_export_details: bool = False,
    expected_stamp: str | None = None,
) -> dict[str, object]:
    with read_snapshot():
        authorize(access, tenant_id)
        plants = with_latest_regime(
            with_latest_capacity(
                Plant.objects.filter(
                    active_region("region__"),
                    pk=plant_id,
                    region_id=region_id,
                    region__tenant_id=tenant_id,
                ).select_related("region__tenant", "current_configuration")
            )
        )
        try:
            plant = plants.get()
        except Plant.DoesNotExist:
            Region.objects.active().get(pk=region_id, tenant_id=tenant_id)
            raise
        region = plant.region
        now = timezone.now()
        today = now.astimezone(ZoneInfo(region.timezone)).date()
        if resolution_minutes is not None:
            require_resolution(resolution_minutes)
        requested = plant_forecast_interval(plant, resolution_minutes)
        if (target_date - today).days not in FORECAST_DAYS:
            raise DomainError(ErrorCode.DATE_OUT_OF_RANGE)
        if mode == "best" and target_date >= today:
            raise ValidationError({"selection_mode": [UNEXPECTED]})
        shown_through = last_shown_day(region, now)
        if shown_through is not None and target_date > shown_through:
            return _closed_day(plant, target_date, now, expected_stamp=expected_stamp)
        with stored_data("plant", plant.pk, target_date, "outlook"):
            lazy_pending = pending_for(plant, now, (target_date,), pending_calls)
            compare = comparison is not None and (target_date - today).days in (0, 1)
            selections = chosen_days(
                plant,
                target_date,
                target_date,
                now=now,
                mode=mode,
                forecast_id=forecast_id,
                official_plan_read=official_plan_read,
                extra_pending_calls=lazy_pending,
                replay=replay,
                include_retrospective=mode == "auto" and forecast_id is None,
                include_morning=compare,
            )
            chosen = selections[target_date]
            known = chosen.known
            day_bounds = local_day_bounds(target_date, region.timezone)
            try:
                outlook = day_outlook(
                    plant,
                    target_date,
                    now,
                    resolution_minutes=requested,
                    chosen=chosen,
                    replay=replay,
                )
            except DamagedStoredDataError as damage:
                if chosen.issue is None or chosen.issue.origin != MethodIssueOrigin.RETROSPECTIVE:
                    raise
                log_fault("plant", plant.pk, target_date, "retrospective", damage)
                chosen = Chosen(None, None)
                outlook = missing_forecast(plant, target_date, now)
            acted, outlook["figure_stamp"] = _display_figure(
                chosen, outlook, requested, expected_stamp
            )
            if comparison and compare and (target_date > today or acted):
                options = chosen.selection.options if chosen.selection else ()
                outlook.update(
                    comparison(
                        plant,
                        target_date,
                        now,
                        acted if outlook.get("provisional_record_days") is None else None,
                        [option.forecast_id for option in options],
                        chosen.morning,
                    )
                )
            flags = acted.get("quality_flags", ()) if acted else ()
            withheld = "outage_update_pending" in flags
            outlook["other_figure"] = (
                other_figure(chosen.issue, chosen.version, acted, known, now)
                if other_figure and chosen.issue is not None and acted is not None
                else None
            )
            outlook["return_hours_available"] = (
                return_hours_available(
                    chosen.issue,
                    chosen.version,
                    acted,
                    known,
                    cast(Mapping[str, Any] | None, outlook["other_figure"]),
                    now,
                )
                if return_hours_available
                and chosen.issue is not None
                and acted is not None
                and outlook["other_figure"] is not None
                else False
            )
            outlook["day_outages"] = (
                day_outages(
                    chosen.issue,
                    chosen.version,
                    known,
                    *day_bounds,
                    scenario=cast(Mapping[str, Any] | None, outlook["outage_scenario"]),
                )
                if day_outages
                and chosen.issue is not None
                and acted is not None
                and (known.stops or known.losses)
                else []
            )
            _add_export_extras(
                outlook,
                plant=plant,
                today=today,
                now=now,
                chosen=chosen,
                acted=acted,
                known=known,
                return_hours=return_hours,
                include_export_details=include_export_details,
            )
            outlook.update(
                _plant_identity(plant),
                forecast_basis=forecast_basis(chosen) if forecast_basis else None,
                forecast_update=_forecast_update_payload(
                    plant,
                    chosen,
                    now=now,
                    target_date=target_date,
                    today=today,
                    resolution_minutes=requested,
                    pending=lazy_pending,
                    withheld=withheld,
                    failed_replacements=failed_replacements,
                ),
                refresh_state="none",
            )
            state = assumed_state(chosen) if assumed_state else None
            outlook["assumed_state"] = None if withheld or "outage_adjusted" in flags else state
            outlook["retrospective"] = None
            shown = chosen if chosen.issue is not None else None
            if (
                chosen.issue is not None
                and chosen.issue.origin == MethodIssueOrigin.RETROSPECTIVE
                and acted is not None
            ):
                outlook["retrospective"] = {
                    **acted,
                    "forecast_basis": outlook["forecast_basis"],
                    "assumed_state": outlook["assumed_state"],
                }
                outlook["unavailable_reason"] = "forecast_unavailable"
                if not include_export_details:
                    absent = missing_forecast(plant, target_date, now)
                    outlook.update(
                        result=None,
                        issue=None,
                        selection=None,
                        forecast_basis=None,
                        assumed_state=None,
                        configuration_id=absent["configuration_id"],
                        freshness="missing",
                        as_of=absent["as_of"],
                    )
    if readings is not None:
        _add_readings(
            outlook, readings(plant, now, target_date, shown, coming=target_date >= today)
        )
    if (
        refresh_state
        and target_date >= today
        and chosen.issue is not None
        and not outlook.get("readings_unavailable")
    ):
        outlook["refresh_state"] = refresh_state(plant, target_date, now)
    return outlook


@dataclass(frozen=True, slots=True)
class CopiedProvenance:
    issue_id: int | None = None
    version_id: int | None = None
    incident_revision_ids: tuple[int, ...] = ()


def resolve_copied_figure_provenance(
    plant: Plant,
    target_date: date,
    *,
    forecast_id: int,
    figure_stamp: str,
    copied_at: datetime,
    official_plan_read: OfficialPlanRead | None,
    replay: OutageReplay | None,
) -> CopiedProvenance:
    with stored_data("plant", plant.pk, target_date, "filed_plan"):
        try:
            chosen = chosen_days(
                plant,
                target_date,
                target_date,
                now=copied_at,
                forecast_id=forecast_id,
                official_plan_read=official_plan_read,
                replay=replay,
            )[target_date]
        except ValidationError:
            chosen = Chosen(None, None)
        issue = chosen.issue
        if issue is None or (
            issue.pk,
            issue.plant_id,
            issue.target_date,
            issue.origin,
            issue.status,
        ) != (forecast_id, plant.pk, target_date, MethodIssueOrigin.LIVE, MethodIssueStatus.ISSUED):
            raise DomainError(
                ErrorCode.INVALID_REQUEST, UNKNOWN_FORECAST, field="copied_figure.forecast_id"
            )
        requested = plant_forecast_interval(plant)
        outlook = day_outlook(
            plant,
            target_date,
            copied_at,
            resolution_minutes=requested,
            chosen=chosen,
            replay=replay,
        )
        _, stamp = _display_figure(chosen, outlook, requested, None)
        if stamp != figure_stamp:
            return CopiedProvenance(issue.pk)
        known = chosen.known
        revisions = {r.revision_id for r in (*known.stops, *(known.losses or ()), *known.orders)}
        return CopiedProvenance(
            issue.pk, chosen.version.pk if chosen.version else None, tuple(sorted(revisions))
        )


def _display_figure(
    chosen: Chosen,
    outlook: Mapping[str, Any],
    requested: int,
    expected_stamp: str | None,
) -> tuple[Mapping[str, Any] | None, str | None]:
    result = outlook["result"]
    served = int(result["resolution_minutes"]) if isinstance(result, Mapping) else requested
    acted = result_to_act_on(result, outlook["outage_scenario"]) if chosen.issue else None
    return acted, _checked_figure_stamp(
        chosen, chosen.known, acted, resolution_minutes=served, expected_stamp=expected_stamp
    )


def _checked_figure_stamp(
    chosen: Chosen,
    known: KnownOutages,
    acted: Mapping[str, Any] | None,
    *,
    resolution_minutes: int,
    expected_stamp: str | None,
) -> str | None:
    """Capacity revisions can change replay without changing the issue or outage revisions."""
    stamp: str | None = None
    if chosen.issue is not None:
        payload = {
            "issue_id": chosen.issue.pk,
            "version_id": (chosen.version.pk if chosen.version is not None else None),
            "resolution_minutes": resolution_minutes,
            "energy": [r.get("energy_mwh") for r in acted["intervals"]] if acted else None,
            "daylight": acted.get("daylight", {}).get("energy_mwh") if acted else None,
            "stops": sorted(
                (
                    row.revision_id,
                    row.starts_at.isoformat(),
                    row.ends_at.isoformat() if row.ends_at else "",
                )
                for row in known.stops
            ),
            "losses": sorted(row.revision_id for row in (known.losses or ())),
        }
        stamp = hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()[:16]
    if expected_stamp is not None and stamp != expected_stamp:
        raise ConflictError(ErrorCode.CONFLICT)
    return stamp


def _add_export_extras(
    outlook: dict[str, object],
    *,
    plant: Plant,
    today: date,
    now: datetime,
    chosen: Chosen,
    acted: Mapping[str, Any] | None,
    known: KnownOutages,
    return_hours: ReturnHoursReader | None,
    include_export_details: bool,
) -> None:
    if return_hours is not None:
        other = outlook["other_figure"]
        outlook["return_hours"] = (
            return_hours(
                chosen.issue,
                chosen.version,
                acted,
                known,
                now,
                over_result=cast(Mapping[str, Any], other["result"]),
            )
            if chosen.issue is not None
            and acted is not None
            and isinstance(other, Mapping)
            and other.get("assumption") == "outage_over"
            else None
        )
    if include_export_details:
        outlook["export_meta"] = {
            "now": now,
            "today": today,
            "display_units": plant_display_units(plant, today=today).as_dict(),
            "known_stops": known.stops,
        }


def _closed_day(
    plant: Plant, target_date: date, now: datetime, *, expected_stamp: str | None = None
) -> dict[str, object]:
    """A coming day while the forecasts are off: the reader learns since when, and no hour of it."""
    if expected_stamp is not None:
        raise ConflictError(ErrorCode.CONFLICT)
    return {
        **missing_forecast(plant, target_date, now),
        **_plant_identity(plant),
        "forecasts_off_since": forecasts_off_since(plant.region, now),
        "forecast_basis": None,
        "forecast_update": NO_FORECAST_UPDATE,
        "refresh_state": "none",
        "forecast_reasons": (),
    }


def _plant_identity(plant: Plant) -> dict[str, object]:
    return {
        "tenant_id": plant.region.tenant_id,
        "workspace_name": plant.region.tenant.name,
        "region_id": plant.region_id,
        "plant_name": plant.name,
    }


def _add_readings(outlook: dict[str, Any], readings: OutlookReadings) -> None:
    outlook.update(
        readings_unavailable=readings.unavailable,
        production_by_upload=readings.production_by_upload,
        has_confirmed_file=readings.has_confirmed_file,
        old_production_day=readings.old_production_day,
        forecast_reasons=readings.forecast_reasons,
    )
    basis = (outlook["retrospective"] or outlook)["forecast_basis"]
    if basis is not None:
        basis["latest_usable_production_day"] = readings.latest_usable_day


def day_outlook(
    plant: Plant,
    target_date: date,
    now: datetime,
    *,
    resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES,
    chosen: Chosen,
    replay: OutageReplay | None = None,
) -> dict[str, object]:
    return method_outlook(
        plant,
        chosen.issue,
        target_date,
        now,
        resolution_minutes=resolution_minutes,
        past=target_date < plant_today(plant, now),
        selection=chosen.selection,
        version=chosen.version,
        replay=replay,
        losses=chosen.known.losses,
        overlays=chosen.known.during(*local_day_bounds(target_date, plant.region.timezone)).stops,
    )

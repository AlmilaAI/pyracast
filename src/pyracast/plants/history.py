import hashlib
import json
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Protocol, cast
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError
from django.db.models import QuerySet
from django.utils import timezone

from pyracast.accounts.authorization import WorkspaceAccess, authorize
from pyracast.db import read_snapshot
from pyracast.errors import UNEXPECTED, ConflictError, DomainError, ErrorCode
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import with_latest_capacity
from pyracast.plants.day_overlays import Overlays, past_day_overlays
from pyracast.plants.display_units import plant_display_units
from pyracast.plants.forecast_selection import RequestedMode
from pyracast.plants.forecasting import missing_forecast, require_resolution
from pyracast.plants.incident_forecasts import KnownOutages, known_outages
from pyracast.plants.intervals import DEFAULT_FORECAST_INTERVAL_MINUTES, plant_forecast_interval
from pyracast.plants.issue_choice import Chosen, chosen_days, chosen_retrospective_day
from pyracast.plants.issued_forecasts import (
    call_key_tuple,
    call_update_status,
)
from pyracast.plants.method_outlook import (
    DayOutagesReader,
    OtherFigureReader,
    ReturnHoursAvailableReader,
    ReturnHoursReader,
    display_changed,
    issued_overlays,
    method_outlook,
    result_to_act_on,
    retrospective_value,
)
from pyracast.plants.models import (
    ForecastUpdateStatus,
    Plant,
    PlantConfiguration,
    plant_is_update_eligible,
)
from pyracast.plants.plan_source import OfficialPlanRead
from pyracast.plants.production import plant_today
from pyracast.plants.regime import with_latest_regime
from pyracast.regions.delivery import forecasts_off_since, last_shown_day
from pyracast.regions.models import Region
from pyracast.stored_data import DamagedStoredDataError, log_fault, stored_data

FORECAST_DAYS = range(-366, 3)
UPDATE_LATE_AFTER = timedelta(seconds=60)
NO_FORECAST_UPDATE: dict[str, object] = {
    "state": "none",
    "updated_at": None,
    "as_issued_available": False,
    "showing_as_issued": False,
    "late": False,
}


class PendingCallsReader(Protocol):
    def __call__(
        self,
        plant: Plant,
        now: datetime,
        *,
        target_dates: Iterable[date] | None = None,
    ) -> Collection[tuple[datetime, datetime, str]]: ...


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


def _known_from_now_on(plant: Plant, target_date: date, now: datetime) -> KnownOutages:
    """Those of a day to come and those before it that may go on into it. A damaged record before
    the day leaves the day its own."""
    start, end = local_day_bounds(target_date, plant.region.timezone)
    if now < start:
        try:
            return known_outages(plant.pk, now, end, now)
        except DamagedStoredDataError as error:
            log_fault("plant", plant.pk, target_date, "other_figure", error)
    return known_outages(plant.pk, start, end, now)


def _forecast_update_payload(
    plant: Plant,
    chosen: Chosen,
    *,
    now: datetime,
    target_date: date,
    today: date,
    resolution_minutes: int,
    as_issued: bool,
    extra_pending: Collection[tuple[datetime, datetime, str]],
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
    as_issued_available = chosen.version is not None and changed
    updated_at = (
        chosen.version.committed_at if as_issued_available and chosen.version is not None else None
    )
    retry_at = None
    waiting_since: datetime | None = None
    if target_date < today:
        state = "updated" if as_issued_available else "none"
    else:
        zone = cast(PlantConfiguration, chosen.issue.configuration).timezone
        key = call_key_tuple(chosen.issue, zone)
        stored = call_update_status(plant.pk, key)
        status = stored[0] if stored else None
        suspended = not plant_is_update_eligible(plant)
        if isinstance(extra_pending, Mapping) and not suspended:
            status = extra_pending.get(key)
        if suspended and (status is not None or plant.forecast_updates_dirty_since is not None):
            state = "failed"
        elif status in (
            ForecastUpdateStatus.PENDING,
            ForecastUpdateStatus.RUNNING,
        ):
            state = "updating"
            waiting_since = max(
                (
                    value
                    for value in (
                        stored[2]
                        if stored
                        and stored[0]
                        in (ForecastUpdateStatus.PENDING, ForecastUpdateStatus.RUNNING)
                        else None,
                        plant.forecast_updates_dirty_since,
                    )
                    if value is not None
                ),
                default=None,
            )
        elif status == ForecastUpdateStatus.RETRY and stored:
            retry_at = stored[1]
            state = "failed"
        elif status in (
            ForecastUpdateStatus.FAILED,
            ForecastUpdateStatus.REFUSED,
            "unassessable",
        ):
            state = "failed"
        elif as_issued_available:
            state = "updated"
        else:
            state = "none"
    if state == "failed":
        updated_at = (
            chosen.version.committed_at
            if chosen.version and not as_issued
            else chosen.issue.issued_at
        )
    late = (
        state == "updating"
        and waiting_since is not None
        and now - waiting_since >= UPDATE_LATE_AFTER
    )
    return {
        "state": state,
        "retry_at": retry_at,
        "updated_at": updated_at,
        "as_issued_available": as_issued_available,
        "showing_as_issued": bool(as_issued),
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
    as_issued: bool = False,
    forecast_basis: Callable[[Chosen], dict[str, object] | None] | None = None,
    assumed_state: Callable[[Chosen], Mapping[str, object] | None] | None = None,
    readings: OutlookReadingsReader | None = None,
    pending_calls: PendingCallsReader | None = None,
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
        region = (
            Region.objects.active().select_related("tenant").get(pk=region_id, tenant_id=tenant_id)
        )
        now = timezone.now()
        today = now.astimezone(ZoneInfo(region.timezone)).date()
        plants: QuerySet[Plant] = Plant.objects.filter(pk=plant_id, region=region)
        if target_date < today or include_export_details:
            plants = with_latest_regime(
                with_latest_capacity(plants.select_related("current_configuration"))
            )
        plant = plants.get()
        plant.region = region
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
            extra_pending: Collection[tuple[datetime, datetime, str]] = (
                pending_calls(plant, now, target_dates=(target_date,))
                if target_date >= today
                and pending_calls is not None
                and plant.forecast_updates_dirty_since is not None
                else set()
            )
            lazy_pending: (
                Collection[tuple[datetime, datetime, str]]
                | Callable[[], Collection[tuple[datetime, datetime, str]]]
            ) = (
                extra_pending
                if target_date >= today
                or pending_calls is None
                or plant.forecast_updates_dirty_since is None
                else (lambda: pending_calls(plant, now, target_dates=(target_date,)))
            )
            has_incidents: list[bool] = []
            selections = chosen_days(
                plant,
                target_date,
                target_date,
                now=now,
                mode=mode,
                forecast_id=forecast_id,
                official_plan_read=official_plan_read,
                extra_pending_calls=lazy_pending,
                has_incidents_out=has_incidents,
            )
            chosen = selections[target_date]
            known = KnownOutages()
            if chosen.issue is None or (has_incidents and not has_incidents[0]):
                pass
            elif as_issued:
                known = KnownOutages(issued_overlays(chosen.issue))
            elif target_date < today:
                known = KnownOutages(past_day_overlays(plant, target_date, now))
            else:
                known = _known_from_now_on(plant, target_date, now)
            day_bounds = local_day_bounds(target_date, region.timezone)
            effective_chosen = Chosen(chosen.issue, chosen.selection, None) if as_issued else chosen
            outlook = day_outlook(
                plant,
                target_date,
                now,
                resolution_minutes=requested,
                chosen=chosen,
                as_issued=as_issued,
                overlays=tuple(row for row in known.stops if row.overlaps(*day_bounds)),
            )
            served_resolution = (
                int(outlook["result"]["resolution_minutes"])
                if isinstance(outlook["result"], Mapping)
                else requested
            )
            outlook["figure_stamp"] = _checked_figure_stamp(
                chosen,
                effective_chosen,
                known,
                as_issued=as_issued,
                resolution_minutes=served_resolution,
                expected_stamp=expected_stamp,
            )
            acted = (
                result_to_act_on(
                    cast(dict[str, Any], outlook["result"]),
                    cast(dict[str, Any] | None, outlook["outage_scenario"]),
                )
                if chosen.issue is not None
                else None
            )
            outlook["other_figure"] = (
                other_figure(chosen.issue, effective_chosen.version, acted, known, now)
                if other_figure and chosen.issue is not None and acted is not None
                else None
            )
            outlook["return_hours_available"] = (
                return_hours_available(
                    chosen.issue,
                    effective_chosen.version,
                    acted,
                    known,
                    cast(Mapping[str, Any] | None, outlook["other_figure"]),
                    now,
                    as_issued=as_issued,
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
                    effective_chosen.version,
                    known,
                    *day_bounds,
                    scenario=cast(Mapping[str, Any] | None, outlook["outage_scenario"]),
                )
                if day_outages
                and chosen.issue is not None
                and acted is not None
                and (not has_incidents or has_incidents[0])
                else []
            )
            _add_export_extras(
                outlook,
                plant=plant,
                today=today,
                now=now,
                chosen=chosen,
                effective_chosen=effective_chosen,
                acted=acted,
                known=known,
                as_issued=as_issued,
                return_hours=return_hours,
                include_export_details=include_export_details,
            )
            outlook.update(
                _plant_identity(plant),
                forecast_basis=forecast_basis(effective_chosen) if forecast_basis else None,
                forecast_update=_forecast_update_payload(
                    plant,
                    chosen,
                    now=now,
                    target_date=target_date,
                    today=today,
                    resolution_minutes=requested,
                    as_issued=as_issued,
                    extra_pending=extra_pending,
                ),
                refresh_state="none",
            )
            outlook["assumed_state"] = assumed_state(effective_chosen) if assumed_state else None
            outlook["retrospective"] = None
            shown = effective_chosen if chosen.issue is not None else None
            if (
                mode == "auto"
                and forecast_id is None
                and target_date < today
                and chosen.issue is None
            ):
                issue = chosen_retrospective_day(
                    plant,
                    target_date,
                    now=now,
                    official_plan_read=official_plan_read,
                )
                if issue is not None:
                    try:
                        value = retrospective_value(issue, requested)
                        selected = Chosen(issue, None)
                        outlook["retrospective"] = {
                            **value,
                            "forecast_basis": forecast_basis(selected) if forecast_basis else None,
                            "assumed_state": assumed_state(selected) if assumed_state else None,
                        }
                    except DamagedStoredDataError as damage:
                        log_fault("plant", plant.pk, target_date, "retrospective", damage)
                    else:
                        outlook["unavailable_reason"] = "forecast_unavailable"
                        shown = selected
    if readings is not None:
        _add_readings(
            outlook, readings(plant, now, target_date, shown, coming=target_date >= today)
        )
    if (
        refresh_state
        and target_date >= today
        and chosen.issue is not None
        and not as_issued
        and not outlook.get("readings_unavailable")
    ):
        outlook["refresh_state"] = refresh_state(plant, target_date, now)
    return outlook


def _checked_figure_stamp(
    chosen: Chosen,
    effective_chosen: Chosen,
    known: KnownOutages,
    *,
    as_issued: bool,
    resolution_minutes: int,
    expected_stamp: str | None,
) -> str | None:
    """Opaque digest binding the displayed forecast to its issue, version and outage revisions."""
    stamp: str | None = None
    if chosen.issue is not None:
        payload = {
            "issue_id": chosen.issue.pk,
            "version_id": (
                effective_chosen.version.pk if effective_chosen.version is not None else None
            ),
            "as_issued": as_issued,
            "resolution_minutes": resolution_minutes,
            "stops": sorted(row.revision_id for row in known.stops),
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
    effective_chosen: Chosen,
    acted: Mapping[str, Any] | None,
    known: KnownOutages,
    as_issued: bool,
    return_hours: ReturnHoursReader | None,
    include_export_details: bool,
) -> None:
    if return_hours is not None:
        other = outlook["other_figure"]
        outlook["return_hours"] = (
            return_hours(
                chosen.issue,
                effective_chosen.version,
                acted,
                known,
                now,
                over_result=cast(Mapping[str, Any], other["result"]),
            )
            if chosen.issue is not None
            and acted is not None
            and not as_issued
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
    as_issued: bool = False,
    overlays: Overlays | None = None,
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
        as_issued=as_issued,
        overlays=overlays,
    )

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from math import isfinite
from typing import Literal, cast
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.core.management.base import CommandError
from django.db import OperationalError, transaction
from django.db.models import Exists, F, OuterRef, QuerySet, Subquery, Value
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _
from psycopg.errors import LockNotAvailable

from pyracast.accounts.authorization import require_platform_admin
from pyracast.accounts.models import Tenant
from pyracast.background.failures import BACK_OFF, Deferrals, isolate
from pyracast.epias import TIMEZONE as MARKET_ZONE
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.hosted_weather.models import HostedRun
from pyracast.hosted_weather.points import coordinate_decimal, coordinate_decimal_sql
from pyracast.hosted_weather.selection import admissible_runs
from pyracast.openmeteo.access import Mode, configured_access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.plants.capacity import local_day
from pyracast.plants.layout import layout_filters, with_latest_capacity_id
from pyracast.plants.models import MethodFactsOrigin, Plant, PlantMethodFacts
from pyracast.plants.parameters import declaration
from pyracast.plants.production import plant_today, production_timezone
from pyracast.regions.models import Region, approved_at_current_revision
from pyracast.update_clock import QUALIFIED_ZONES, qualified_zone

from .background_admission import quiet_for_planning
from .inputs import facts_in_cell_queryset, latest_facts_in_cell, recorded_in_cell
from .weather_history_eligibility import method_served_at_approved_location

logger = logging.getLogger(__name__)
FACTS_DEFERRED = Deferrals(BACK_OFF)

ALTITUDE_REQUIRED = _("Enter the altitude in metres.")
FORECAST_DETAILS_CHANGED = _(
    "This plant changed after you opened this page. Reload it to see the current details."
)


def _refuse(message: str) -> CommandError:
    return CommandError(message, returncode=2)


def require_market_zone(plant: Plant) -> None:
    if {plant.region.timezone, production_timezone(plant)} != {MARKET_ZONE.key}:
        raise _refuse(
            f"The day-ahead decision time is defined only for plants in {MARKET_ZONE.key}."
        )


def require_span(first: date, last: date, *, max_days: int) -> None:
    if first > last:
        raise _refuse("--from must not be after --to.")
    if (last - first).days + 1 > max_days:
        raise _refuse(f"The span must be between 1 and {max_days} days.")


def require_past_days(last: date, plant: Plant, now: datetime) -> None:
    if last >= plant_today(plant, now):
        raise _refuse("Choose days before today.")


@dataclass(frozen=True)
class ProposedFacts:
    revision: int
    altitude_m: float | None
    history_from: date
    altitude_recorded_here: bool
    source_run_id: int | None = None
    current_facts: PlantMethodFacts | None = None


@dataclass(frozen=True, slots=True)
class PersonOrigin:
    actor: str
    recorded_at: datetime
    initial: bool


type ValueOrigin = Literal["system"] | PersonOrigin


@dataclass(frozen=True, slots=True)
class FactsProvenance:
    altitude: ValueOrigin | None
    history_from: ValueOrigin


def _cell(latitude: float, longitude: float) -> tuple[Decimal, Decimal]:
    return coordinate_decimal(latitude), coordinate_decimal(longitude)


def latest_recorded_facts(plant: Plant) -> PlantMethodFacts | None:
    return PlantMethodFacts.objects.filter(plant=plant).order_by("-revision").first()


def _configured_facts_mode() -> Mode | None:
    try:
        return configured_access().mode
    except OpenMeteoError:
        return None


def _facts_sources(as_of: datetime, mode: Mode | None) -> QuerySet[HostedRun]:
    if mode is None:
        return HostedRun.objects.none()
    return admissible_runs(mode, as_of).order_by("availability__available_at", "pk")


def proposed_facts(
    plant: Plant, today: date, *, as_of: datetime | None = None, mode: Mode | None = None
) -> ProposedFacts:
    region = plant.region
    last = latest_recorded_facts(plant)
    current = (
        None
        if last is None
        else last
        if recorded_in_cell(last, region.latitude, region.longitude)
        else latest_facts_in_cell(
            plant.pk, region.latitude, region.longitude, max_revision=last.revision
        )
    )
    if current is not None:
        return ProposedFacts(
            cast(PlantMethodFacts, last).revision,
            current.altitude_m,
            current.history_from,
            True,
            current.source_run_id,
            current,
        )
    latitude, longitude = _cell(region.latitude, region.longitude)
    source = (
        _facts_sources(as_of or timezone.now(), mode or _configured_facts_mode())
        .filter(latitude=latitude, longitude=longitude)
        .values_list("pk", "elevation_m")
        .first()
    )
    source_run_id = None if source is None else source[0]
    altitude = None if source is None else source[1]
    record = declaration(plant)
    if record is None:
        raise DomainError(ErrorCode.CONFIGURATION_UNAVAILABLE)
    if last is not None:
        history_from = min(max(last.history_from, record.production_start), today)
        return ProposedFacts(last.revision, altitude, history_from, False, source_run_id, None)
    return ProposedFacts(
        0,
        altitude,
        max(record.production_start, today - timedelta(days=365)),
        False,
        source_run_id,
        None,
    )


def _value_origin_revision[T](
    revisions: Sequence[PlantMethodFacts], read: Callable[[PlantMethodFacts], T]
) -> PlantMethodFacts:
    target = read(revisions[-1])
    origin = revisions[-1]
    for revision in reversed(revisions[:-1]):
        if read(revision) != target:
            break
        origin = revision
    return origin


def _revision_origin(revision: PlantMethodFacts, *, initial: bool) -> ValueOrigin:
    if revision.origin == MethodFactsOrigin.SYSTEM:
        return "system"
    return PersonOrigin(cast(User, revision.actor).username, revision.recorded_at, initial=initial)


def facts_provenance(plant: Plant, region: Region, details: ProposedFacts) -> FactsProvenance:
    revisions = list(
        PlantMethodFacts.objects.filter(plant=plant, revision__lte=details.revision)
        .select_related("actor")
        .order_by("revision")
    )
    current = details.current_facts
    altitude: ValueOrigin | None = None
    if current is not None:
        cell_revisions = [
            row
            for row in revisions
            if row.revision <= current.revision
            and recorded_in_cell(row, region.latitude, region.longitude)
        ]
        origin_rev = _value_origin_revision(cell_revisions, lambda row: row.altitude_m)
        altitude = _revision_origin(origin_rev, initial=origin_rev.pk == cell_revisions[0].pk)
    active = current or revisions[-1]
    if details.history_from != active.history_from:
        return FactsProvenance(altitude, "system")
    up_to_active = [row for row in revisions if row.revision <= active.revision]
    history_rev = _value_origin_revision(up_to_active, lambda row: row.history_from)
    history = _revision_origin(history_rev, initial=history_rev.pk == revisions[0].pk)
    return FactsProvenance(altitude, history)


def _valid_altitude(altitude_m: float) -> bool:
    return isfinite(altitude_m) and -12_000 <= altitude_m < 44_331


def _lock_facts_plant(tenant_id: int, region_id: int, plant_id: int) -> Plant:
    Tenant.objects.select_for_update(nowait=True).get(pk=tenant_id)
    region = (
        Region.objects.active()
        .select_for_update(nowait=True)
        .get(pk=region_id, tenant_id=tenant_id)
    )
    plant = (
        Plant.objects.select_for_update(nowait=True, of=("self",))
        .select_related("current_configuration")
        .get(pk=plant_id, region=region)
    )
    plant.region = region
    return plant


def store_facts(
    actor: User,
    plant: Plant,
    altitude_m: float,
    history_from: date,
    reason: str,
    *,
    expected_revision: int,
    region_revision: int,
) -> PlantMethodFacts:
    require_platform_admin(actor)
    if not _valid_altitude(altitude_m):
        raise DomainError(ErrorCode.INVALID_REQUEST, ALTITUDE_REQUIRED, field="altitude_m")
    reason = reason.strip()
    if not reason:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, _("Enter a reason for this revision."), field="reason"
        )
    try:
        with transaction.atomic():
            require_platform_admin(User.objects.select_for_update(no_key=True).get(pk=actor.pk))
            plant = _lock_facts_plant(plant.region.tenant_id, plant.region_id, plant.pk)
            region = plant.region
            if not qualified_zone(region.timezone):
                raise DomainError(
                    ErrorCode.INVALID_REQUEST,
                    _("Forecasts are not yet available for plants at this location."),
                )
            last = latest_recorded_facts(plant)
            revision = 0 if last is None else last.revision
            if revision != expected_revision or region.revision != region_revision:
                raise ConflictError(ErrorCode.CONFLICT, FORECAST_DETAILS_CHANGED)
            record = plant.current_configuration
            if record is None or not method_served_at_approved_location(plant, region):
                raise ConflictError(ErrorCode.CONFLICT, FORECAST_DETAILS_CHANGED)
            recorded_at = timezone.now()
            today = recorded_at.astimezone(ZoneInfo(region.timezone)).date()
            if not record.production_start <= history_from <= today:
                raise DomainError(
                    ErrorCode.INVALID_REQUEST,
                    gettext("Choose %(date)s or a later day, no later than today.")
                    % {"date": date_format(record.production_start, "j F Y")},
                    field="history_from",
                )
            return PlantMethodFacts.objects.create(
                plant=plant,
                revision=revision + 1,
                altitude_m=altitude_m,
                latitude=region.latitude,
                longitude=region.longitude,
                history_from=history_from,
                recorded_at=recorded_at,
                origin=MethodFactsOrigin.PERSON,
                source_run=None,
                actor=actor,
                reason=reason,
            )
    except (Tenant.DoesNotExist, Region.DoesNotExist, Plant.DoesNotExist) as missing:
        raise DomainError(ErrorCode.NOT_FOUND, _("The plant is no longer active.")) from missing
    except OperationalError as error:
        if not isinstance(error.__cause__, LockNotAvailable):
            raise
        raise DomainError(ErrorCode.BUSY) from None


@dataclass(frozen=True, slots=True)
class _FactsCandidate:
    plant_id: int
    region_id: int
    tenant_id: int
    region_revision: int
    expected_revision: int
    mode: Mode


def _facts_candidates(now: datetime) -> list[_FactsCandidate]:
    mode = _configured_facts_mode()
    if mode is None:
        return []
    held_run = _facts_sources(now, mode).filter(
        latitude=OuterRef("cell_latitude"),
        longitude=OuterRef("cell_longitude"),
    )
    in_cell_facts = facts_in_cell_queryset(
        OuterRef("cell_latitude"), OuterRef("cell_longitude")
    ).filter(plant_id=OuterRef("pk"))
    latest_revision = (
        PlantMethodFacts.objects.filter(plant_id=OuterRef("pk"))
        .order_by("-revision")
        .values("revision")[:1]
    )
    rows = (
        with_latest_capacity_id(Plant.objects.active())
        .alias(
            cell_latitude=coordinate_decimal_sql("region__latitude"),
            cell_longitude=coordinate_decimal_sql("region__longitude"),
        )
        .filter(
            approved_at_current_revision("region__"),
            layout_filters().computable,
            Exists(held_run),
            ~Exists(in_cell_facts),
            region__timezone__in=QUALIFIED_ZONES,
            current_configuration__region_revision=F("region__revision"),
        )
        .exclude(pk__in=FACTS_DEFERRED.active(now))
        .annotate(expected_revision=Coalesce(Subquery(latest_revision), Value(0)))
        .order_by("pk")
        .values_list(
            "pk",
            "region_id",
            "region__tenant_id",
            "region__revision",
            "expected_revision",
        )
    )
    return [_FactsCandidate(*row, mode) for row in rows]


def _record_candidate_facts(candidate: _FactsCandidate, now: datetime) -> PlantMethodFacts | None:
    if not quiet_for_planning(max(now, timezone.now())):
        return None
    try:
        with transaction.atomic():
            try:
                plant = _lock_facts_plant(
                    candidate.tenant_id, candidate.region_id, candidate.plant_id
                )
            except Tenant.DoesNotExist, Region.DoesNotExist, Plant.DoesNotExist:
                return None
            region = plant.region
            record = plant.current_configuration
            if (
                region.revision != candidate.region_revision
                or not qualified_zone(region.timezone)
                or record is None
                or not method_served_at_approved_location(plant, region)
            ):
                return None
            latest = latest_recorded_facts(plant)
            revision = 0 if latest is None else latest.revision
            if revision != candidate.expected_revision:
                return None
            recorded_at = timezone.now()
            today = local_day(recorded_at, region.timezone)
            proposal = proposed_facts(plant, today, as_of=recorded_at, mode=candidate.mode)
            if (
                proposal.altitude_recorded_here
                or proposal.source_run_id is None
                or proposal.altitude_m is None
            ):
                return None
            if not _valid_altitude(proposal.altitude_m):
                raise ValueError("Hosted run elevation is outside the valid altitude range.")
            if not record.production_start <= proposal.history_from <= today:
                raise ValueError("Derived history start is outside the allowed date bounds.")
            return PlantMethodFacts.objects.create(
                plant=plant,
                revision=revision + 1,
                altitude_m=proposal.altitude_m,
                latitude=region.latitude,
                longitude=region.longitude,
                history_from=proposal.history_from,
                recorded_at=recorded_at,
                origin=MethodFactsOrigin.SYSTEM,
                source_run_id=proposal.source_run_id,
                actor=None,
                reason="",
            )
    except OperationalError as error:
        if not isinstance(error.__cause__, LockNotAvailable):
            raise
        return None


def reconcile_method_facts(now: datetime) -> list[PlantMethodFacts]:
    now = max(now, timezone.now())
    if not quiet_for_planning(now):
        return []
    written: list[PlantMethodFacts] = []

    def record(candidate: _FactsCandidate) -> None:
        if (created := _record_candidate_facts(candidate, now)) is not None:
            written.append(created)

    isolate(
        _facts_candidates(now),
        record,
        logger=logger,
        event="method_facts_reconcile_failed",
        name=lambda candidate: str(candidate.plant_id),
        back_off=lambda candidate: FACTS_DEFERRED.defer(candidate.plant_id, now),
    )
    return written

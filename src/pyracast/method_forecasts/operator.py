import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from math import isfinite
from typing import Literal, cast
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.core.management.base import CommandError
from django.db import OperationalError, transaction
from django.db.models import Exists, F, OuterRef, Q, QuerySet, Subquery, Value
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
from pyracast.forecast_method.contract import Site
from pyracast.forecast_method.weather_selection import HOUR, daylight_starts
from pyracast.hosted_weather.contracts import CONTRACT_VERSION, contract_sha256
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunAvailability,
    HostedRunEvidence,
)
from pyracast.hosted_weather.plan import KINDS
from pyracast.hosted_weather.points import coordinate_decimal_sql, rounded_point
from pyracast.hosted_weather.selection import (
    MAX_ELEVATION_M,
    MIN_ELEVATION_M,
    REQUIRED_MASKS,
    admissible_runs,
    at_point,
    usable_hours,
)
from pyracast.metering.subscriptions import begun_later
from pyracast.openmeteo.access import Mode, configured_access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.series import Model, Point
from pyracast.plants.capacity import local_day
from pyracast.plants.layout import layout_filters, with_latest_capacity_id
from pyracast.plants.models import (
    MethodFactsOrigin,
    Plant,
    PlantCapacity,
    PlantCapacityRow,
    PlantConfiguration,
    PlantFactsValidity,
    PlantMethodFacts,
)
from pyracast.plants.parameters import declaration
from pyracast.plants.past_start import (
    back_to_learning,
    earliest_learning_start,
    learning_start,
)
from pyracast.plants.production import plant_today, production_timezone
from pyracast.regions.models import Region, approved_at_current_revision
from pyracast.regions.review import update_start
from pyracast.update_clock import QUALIFIED_ZONES, qualified_zone

from .background_admission import CycleAdmission, quiet_for_planning
from .inputs import (
    current_site_location_change_id,
    latest_site_facts,
    site_epoch_facts_queryset,
    valid_site_facts_queryset,
)
from .weather_extension_discovery import admit_plant
from .weather_history_eligibility import (
    ANNUAL_WINDOW,
    history_capacity,
    method_served_at_approved_location,
)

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


def tolerance_percent(raw: str) -> Decimal:
    try:
        value = Decimal(raw)
    except InvalidOperation:
        value = Decimal("NaN")
    if not value.is_finite() or not 0 <= value <= 100:
        raise _refuse("--tolerance-percent must be a finite number between 0 and 100.")
    return value


def require_past_days(last: date, plant: Plant, now: datetime) -> None:
    if last >= plant_today(plant, now):
        raise _refuse("Choose days before today.")


@dataclass(frozen=True)
class ProposedFacts:
    revision: int
    altitude_m: float | None
    history_from: date | None
    altitude_recorded_here: bool
    source_run_id: int | None = None
    current_facts: PlantMethodFacts | None = None

    @property
    def pending_recording(self) -> bool:
        return (
            not self.altitude_recorded_here
            and self.source_run_id is not None
            and self.altitude_m is not None
            and self.history_from is not None
        )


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


def latest_recorded_facts(plant: Plant) -> PlantMethodFacts | None:
    return PlantMethodFacts.objects.filter(plant=plant).order_by("-revision").first()


def configured_facts_mode() -> Mode | None:
    try:
        return configured_access().mode
    except OpenMeteoError:
        return None


VALID_CELL = Q(
    cell_latitude__range=(-90, 90),
    cell_longitude__range=(-180, 180),
    elevation_m__gte=MIN_ELEVATION_M,
    elevation_m__lt=MAX_ELEVATION_M,
)


def _facts_sources(as_of: datetime, mode: Mode) -> QuerySet[HostedRun]:
    # Legacy metadata is allowed on replay but must pass validation for new altitudes.
    return (
        admissible_runs(mode, as_of)
        .filter(
            *(~Q(**{f"evidence__{name}__regex": r"^0+$"}) for name in REQUIRED_MASKS), VALID_CELL
        )
        .order_by("availability__available_at", "pk")
    )


def _usable_for_altitude(point: Point, run: HostedRun, usable: int) -> bool:
    starts = tuple(run.first_hour + index * HOUR for index in range(run.hour_count))
    daylight = daylight_starts(Site(point.latitude, point.longitude, run.elevation_m), starts)
    return not daylight or any(
        start in daylight and usable >> index & 1 for index, start in enumerate(starts)
    )


def _select_facts_source(
    point: Point, *, as_of: datetime, mode: Mode | None, exclude: int | None = None
) -> tuple[int, float] | None:
    if mode is None:
        return None
    # A planner that still believes a freshly loaded table is empty joins it by comparing every pair
    # of rows. Each statement reads one table; only a run with usable daylight is joined, alone.
    at_site = at_point(HostedRun.objects.filter(VALID_CELL, mode=mode), point)
    if exclude is not None:
        at_site = at_site.exclude(pk=exclude)
    runs = at_site.only("first_hour", "hour_count", "elevation_m").in_bulk()
    evidence = HostedRunEvidence.objects.filter(
        run_id__in=list(runs),
        contract_version=CONTRACT_VERSION,
        contract_sha256__in={
            contract_sha256(mode, model, kind) for model in Model for kind in KINDS
        },
    ).values_list("run_id", *REQUIRED_MASKS)
    usable = {run_id: hours for run_id, *masks in evidence if (hours := usable_hours(masks))}
    oldest_first = (
        HostedRunAvailability.objects.filter(run_id__in=list(usable), available_at__lte=as_of)
        .order_by("available_at", "run_id")
        .values_list("run_id", flat=True)
    )
    for run_id in oldest_first:
        if (
            _usable_for_altitude(point, runs[run_id], usable[run_id])
            and _facts_sources(as_of, mode).filter(pk=run_id).exists()
        ):
            return run_id, runs[run_id].elevation_m
    return None


def _initial_history_from(plant: Plant, today: date) -> date | None:
    region = plant.region
    start = update_start(region)
    record = plant.current_configuration
    if (
        start is None
        or record is None
        or record.region_revision != region.revision
        or record.timezone != region.timezone
    ):
        return None
    capacity = history_capacity(plant, today, record)
    if capacity is None:
        return None
    _, rows = capacity
    approved = local_day(max(start, plant.created_at), region.timezone)
    return max(
        back_to_learning(approved - ANNUAL_WINDOW), record.production_start, rows[0].first_day
    )


def proposed_facts(
    plant: Plant, today: date, *, as_of: datetime, mode: Mode | None
) -> ProposedFacts:
    region = plant.region
    last = latest_recorded_facts(plant)
    current = (
        latest_site_facts(plant.pk, region, as_of=as_of, max_revision=last.revision)
        if last
        else None
    )
    if current is not None:
        return ProposedFacts(
            cast(PlantMethodFacts, last).revision,
            current.altitude_m,
            current.history_from,
            True,
            active_facts_source(current, as_of),
            current,
        )
    source = _select_facts_source(
        rounded_point(region.latitude, region.longitude),
        as_of=as_of,
        mode=mode,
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
        _initial_history_from(plant, today),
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
        site_revisions = [
            row
            for row in revisions
            if row.revision <= current.revision
            and row.site_location_change_id == current.site_location_change_id
            and (row.latitude, row.longitude) == (region.latitude, region.longitude)
        ]
        origin_rev = _value_origin_revision(site_revisions, lambda row: row.altitude_m)
        altitude = _revision_origin(origin_rev, initial=origin_rev.pk == site_revisions[0].pk)
    active = current or revisions[-1]
    if details.history_from != active.history_from:
        return FactsProvenance(altitude, "system")
    up_to_active = [row for row in revisions if row.revision <= active.revision]
    history_rev = _value_origin_revision(up_to_active, lambda row: row.history_from)
    history = _revision_origin(history_rev, initial=history_rev.pk == revisions[0].pk)
    return FactsProvenance(altitude, history)


def _valid_altitude(altitude_m: float) -> bool:
    return isfinite(altitude_m) and MIN_ELEVATION_M <= altitude_m < MAX_ELEVATION_M


def _lock_facts_plant(tenant_id: int, region_id: int, plant_id: int) -> Plant:
    tenant = Tenant.objects.select_for_update(nowait=True).get(pk=tenant_id)
    region = (
        Region.objects.active()
        .select_for_update(nowait=True)
        .get(pk=region_id, tenant_id=tenant_id)
    )
    region.tenant = tenant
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
            facts = PlantMethodFacts.objects.create(
                plant=plant,
                site_location_change_id=current_site_location_change_id(region.pk),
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
            admit_plant(plant, recorded_at)
            return facts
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


def facts_that_begin_too_late(learning_from: date) -> QuerySet[PlantMethodFacts]:
    """Facts whose history begins at a production start or first capacity day that a person has
    since corrected to an earlier one, or that no record explains and that is after the day from
    which past days learn. Neither an added earlier capacity nor a history start that a person set
    is such a correction."""
    newest = valid_site_facts_queryset().filter(plant_id=OuterRef("plant_id")).order_by("-revision")
    set_by_person = PlantMethodFacts.objects.filter(
        plant_id=OuterRef("plant_id"),
        history_from=OuterRef("history_from"),
        origin=MethodFactsOrigin.PERSON,
    )
    typed_start = PlantConfiguration.objects.filter(
        plant_id=OuterRef("plant_id"), production_start=OuterRef("history_from")
    )
    capacity = PlantCapacity.objects.filter(plant_id=OuterRef("plant_id")).order_by("-revision")
    typed_day = PlantCapacityRow.objects.filter(
        capacity__plant_id=OuterRef("capacity__plant_id"),
        entry=OuterRef("entry"),
        first_day=OuterRef(OuterRef("history_from")),
    )
    recorded_day = PlantCapacityRow.objects.filter(
        capacity__plant_id=OuterRef("plant_id"), first_day=OuterRef("history_from")
    )
    earlier_rows = PlantCapacityRow.objects.filter(
        capacity_id=OuterRef("capacity_id"), first_day__lt=OuterRef("history_from")
    )
    return PlantMethodFacts.objects.alias(
        newest_id=Subquery(newest.values("pk")[:1]),
        capacity_id=Subquery(capacity.values("pk")[:1]),
    ).filter(
        Exists(earlier_rows),
        Exists(typed_start)
        | Exists(earlier_rows.filter(Exists(typed_day)))
        | Q(~Exists(recorded_day), history_from__gt=learning_from),
        ~Exists(set_by_person),
        pk=F("newest_id"),
        origin=MethodFactsOrigin.SYSTEM,
        plant__current_configuration__production_start__lt=F("history_from"),
    )


def _facts_candidates(now: datetime) -> list[_FactsCandidate]:
    mode = configured_facts_mode()
    if mode is None:
        return []
    earliest = earliest_learning_start()
    found = _candidates_learning_from(earliest, now, mode)
    # The setting is read only where it can count.
    if found and (learning_from := learning_start()) > earliest:
        return _candidates_learning_from(learning_from, now, mode)
    return found


def _candidates_learning_from(
    learning_from: date, now: datetime, mode: Mode
) -> list[_FactsCandidate]:
    held_run = _facts_sources(now, mode).filter(
        latitude=OuterRef("cell_latitude"),
        longitude=OuterRef("cell_longitude"),
    )
    site_facts = valid_site_facts_queryset().filter(plant_id=OuterRef("pk"))
    too_late = facts_that_begin_too_late(learning_from).filter(plant_id=OuterRef("pk"))
    # Learning from a day whose settled production is not even asked for would not wait for it.
    not_asked_for = begun_later(learning_from).filter(plant_id=OuterRef("pk"))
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
            ~Exists(site_facts) | Q(Exists(too_late), ~Exists(not_asked_for)),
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


def active_facts_source(facts: PlantMethodFacts, at: datetime) -> int | None:
    if facts.source_run_id is None:
        return None
    return (
        facts.validities.filter(confirmed_at__lte=at)
        .order_by("-confirmed_at", "-pk")
        .values_list("source_run_id", flat=True)
        .first()
        or facts.source_run_id
    )


def reassess_system_facts(
    facts: PlantMethodFacts, source_id: int, altitude: float, at: datetime
) -> PlantMethodFacts | None:
    withdrawn_id = active_facts_source(facts, at)
    if altitude == facts.altitude_m:
        PlantFactsValidity.objects.create(
            plant_id=facts.plant_id,
            facts=facts,
            withdrawal_id=withdrawn_id,
            source_run_id=source_id,
            confirmed_at=at,
        )
        return None
    return PlantMethodFacts.objects.create(
        plant_id=facts.plant_id,
        latitude=facts.latitude,
        longitude=facts.longitude,
        revision=facts.revision + 1,
        site_location_change_id=facts.site_location_change_id,
        history_from=facts.history_from,
        altitude_m=altitude,
        origin=MethodFactsOrigin.SYSTEM,
        source_run_id=source_id,
        reassessed_for_withdrawal_id=withdrawn_id,
        effective_from=at,
        recorded_at=at,
    )


def _record_earlier_start(
    plant: Plant, facts: PlantMethodFacts, revision: int, today: date, at: datetime
) -> PlantMethodFacts | None:
    history_from = _initial_history_from(plant, today)
    if (
        history_from is None
        or history_from >= facts.history_from
        or not facts_that_begin_too_late(learning_start()).filter(pk=facts.pk).exists()
    ):
        return None
    earlier = PlantMethodFacts.objects.create(
        plant=plant,
        site_location_change_id=facts.site_location_change_id,
        revision=revision,
        altitude_m=facts.altitude_m,
        latitude=facts.latitude,
        longitude=facts.longitude,
        history_from=history_from,
        recorded_at=at,
        origin=MethodFactsOrigin.SYSTEM,
        source_run_id=active_facts_source(facts, at),
    )
    # Past days wait for its weather from now on.
    admit_plant(plant, at, nowait=True)
    return earlier


def _record_candidate_facts(candidate: _FactsCandidate, now: datetime) -> PlantMethodFacts | None:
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
            if proposal.current_facts is not None:
                return _record_earlier_start(
                    plant, proposal.current_facts, revision + 1, today, recorded_at
                )
            if (
                proposal.source_run_id is None
                or proposal.altitude_m is None
                or proposal.history_from is None
            ):
                return None
            if not _valid_altitude(proposal.altitude_m):
                raise ValueError("Hosted run elevation is outside the valid altitude range.")
            if not record.production_start <= proposal.history_from <= today:
                raise ValueError("Derived history start is outside the allowed date bounds.")
            existing = site_epoch_facts_queryset().filter(plant=plant).order_by("-revision").first()
            if existing:
                return reassess_system_facts(
                    existing, proposal.source_run_id, proposal.altitude_m, recorded_at
                )
            return PlantMethodFacts.objects.create(
                plant=plant,
                site_location_change_id=current_site_location_change_id(region.pk),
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


def reconcile_method_facts(
    now: datetime,
    *,
    admission: CycleAdmission | None = None,
) -> list[PlantMethodFacts]:
    now = max(now, timezone.now())
    is_quiet = quiet_for_planning if admission is None else admission.quiet_for_planning
    if not is_quiet(now):
        return []
    written: list[PlantMethodFacts] = []

    def record(candidate: _FactsCandidate) -> None:
        if (
            is_quiet(max(now, timezone.now()))
            and (created := _record_candidate_facts(candidate, now)) is not None
        ):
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

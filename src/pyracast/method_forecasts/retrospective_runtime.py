import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from typing import Literal, cast
from uuid import UUID

from django.db import DatabaseError, IntegrityError, OperationalError, transaction
from django.utils import timezone

from pyracast.accounts.fairness import advance_turn, band
from pyracast.background.admission import lock_admission
from pyracast.background.claims import claim_unless_contended, is_lock_contention
from pyracast.background.deadlines import (
    DATABASE_LOCK_SECONDS,
    DATABASE_STATEMENT_SECONDS,
    LEASE,
    TIME_LIMIT,
)
from pyracast.background.failures import log_failure
from pyracast.background.lease import held, owns, release, take
from pyracast.background.retry_policy import RETROSPECTIVE_UNIT
from pyracast.forecast_method.contract import MethodInput
from pyracast.hosted_weather.models import HostedRunWithdrawal
from pyracast.openmeteo.access import Mode, configured_access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.plants import past_start, present_version
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    PlantMethodFacts,
)
from pyracast.plants.past_start import first_past_day
from pyracast.plants.plan_source import MarketGate, gate_window
from pyracast.provider_retry import next_retry_at
from pyracast.regions.models import RegionStatus
from pyracast.stored_data import DamagedStoredDataError
from pyracast.update_clock import past_days_rest

from . import intraday, issue
from .archived_weather import ArchiveAnswer, archive_is_cut
from .background_admission import (
    BackgroundKind,
    Resource,
    mark_background_served,
    may_claim_background,
    may_start,
)
from .gate import horizons
from .inputs import SharedWork, WeatherSite, closing_at, prepare, valid_site_facts_queryset
from .models import (
    RequestOrigin,
    RequestStatus,
    RetrospectiveRefusalReason,
    RetrospectiveRequest,
    RetrospectiveUnit,
    UnitOutcome,
    UnitStatus,
)
from .pass_work import PassWork
from .plan_replay import verified_plan_replays
from .retrospective import (
    KEEPS_THE_DAY,
    classify_withdrawal_slots,
    finish_if_complete,
    latest_inputs,
    too_early,
)
from .retrospective_freshness import (
    Slot,
    SlotAssessment,
    SlotState,
    classify_slot,
    replacement_stop,
)
from .retrospective_swap import ForgetMails, discard, no_mails, other_rows, rows_in_the_way
from .runtime import lock_plant_for_forecast, plant_facts, refusal

logger = logging.getLogger(__name__)
_FINISH_RETRY_DELAYS = (0.25, 1.0)


@dataclass(frozen=True)
class RetrospectiveResult:
    rows: list[MethodIssue]
    inputs: MethodInput | None
    reason: MethodIssueStatus | RetrospectiveRefusalReason | None

    @property
    def is_fault(self) -> bool:
        """Of the calculation, which may pass. Inputs that cannot be read leave no row."""
        return bool(self.rows) and self.reason == MethodIssueStatus.METHOD_ERROR


@dataclass(frozen=True)
class PastConfiguration:
    configuration: PlantConfiguration
    assumed: bool


def _configuration_at(
    configurations: Sequence[PlantConfiguration], slot_at: datetime
) -> PlantConfiguration:
    """The settings in force at the slot; the first ones stand in for the days before them.

    A new meter point corrects the whole past: customers see no estimate made for another.
    """
    basis = configurations[-1].measurement_basis
    same_point = [row for row in configurations if row.measurement_basis == basis]
    in_force = [row for row in same_point if row.created_at <= slot_at]
    return in_force[-1] if in_force else same_point[0]


def past_configuration(
    plant: Plant,
    facts: PlantMethodFacts,
    capacity: PlantCapacity,
    slot_at: datetime,
    known_by: datetime,
) -> PastConfiguration | MethodIssueStatus:
    configurations = list(
        PlantConfiguration.objects.filter(plant=plant, created_at__lte=known_by).order_by(
            "revision"
        )
    )
    configuration = _configuration_at(configurations, slot_at) if configurations else None
    assumed = configuration is None or configuration.created_at > slot_at
    day = horizons(slot_at, plant.region.timezone)[0]
    reason = refusal(configuration, capacity, facts, plant.region, day)
    if reason is not None:
        return reason
    return PastConfiguration(cast(PlantConfiguration, configuration), assumed)


def past_weather_site(
    plant: Plant,
    facts: PlantMethodFacts,
    capacity: PlantCapacity,
    slot_at: datetime,
    mode: Mode,
    measurement_basis: str | None,
) -> WeatherSite:
    facts.plant = plant
    return WeatherSite(
        plant_facts(plant.region, facts), facts, capacity, slot_at, mode, measurement_basis
    )


def _unreadable_inputs(plant_id: int, error: ValueError) -> RetrospectiveResult:
    log_failure(logger, "method_inputs_failed", error, plant_id=plant_id)
    if isinstance(error, DamagedStoredDataError) and error.kind == "incident_revision":
        return RetrospectiveResult([], None, RetrospectiveRefusalReason.INVALID_EVIDENCE)
    return RetrospectiveResult([], None, MethodIssueStatus.METHOD_ERROR)


def compute_retrospective(
    plant: Plant,
    facts: PlantMethodFacts,
    capacity: PlantCapacity,
    slot_at: datetime,
    known_by: datetime,
    elapsed: Callable[[], float],
    shared: SharedWork | None = None,
    *,
    weather_until: datetime | None = None,
) -> RetrospectiveResult:
    """`weather_until` is the market closing that the day is calculated for, itself too late."""
    chosen = past_configuration(plant, facts, capacity, slot_at, known_by)
    if isinstance(chosen, MethodIssueStatus):
        return RetrospectiveResult([], None, chosen)
    site = past_weather_site(
        plant,
        facts,
        capacity,
        slot_at,
        configured_access().mode,
        chosen.configuration.measurement_basis,
    )
    day = horizons(slot_at, plant.region.timezone)[0]
    try:
        prepared = prepare(
            site,
            known_by,
            {},
            meter_known_by=known_by,
            target_days=(day,),
            closing=None if weather_until is None else closing_at(weather_until),
            shared=shared,
        )
    except ValueError as error:
        return _unreadable_inputs(plant.pk, error)
    rows = issue.compute_rows(
        site,
        chosen.configuration,
        prepared,
        elapsed,
        retry_database_errors=True,
        origin=MethodIssueOrigin.RETROSPECTIVE,
    )
    reason = None
    for row in rows:
        row.cutoff_at = issue.site_cutoff(row.target_date, site.plant)
        row.diagnostics["configuration_assumed"] = chosen.assumed
        if row.status != MethodIssueStatus.ISSUED:
            reason = MethodIssueStatus(row.status)
    return RetrospectiveResult(rows, prepared.inputs, reason)


@dataclass(frozen=True)
class UnitScope:
    unit_id: int
    request_id: int
    plant_id: int
    region_id: int
    tenant_id: int
    forget_mails: ForgetMails = no_mails
    # Goes on with the following days of the job.
    archive: ArchiveAnswer = field(default_factory=ArchiveAnswer, compare=False)

    def lock(self, *, nowait: bool = False) -> RetrospectiveUnit | None:
        plant = lock_plant_for_forecast(
            self.tenant_id, self.region_id, self.plant_id, nowait=nowait
        )
        if plant is None or plant.region.status != RegionStatus.APPROVED:
            return None
        unit = (
            RetrospectiveUnit.objects.select_for_update(nowait=nowait)
            .filter(pk=self.unit_id)
            .first()
        )
        if unit is None:
            return None
        request = RetrospectiveRequest.objects.select_for_update(nowait=nowait).get(
            pk=self.request_id
        )
        if request.status != RequestStatus.OPEN:
            return None
        request.plant = plant
        unit.request = request
        return unit


@dataclass(frozen=True)
class UnitLease:
    unit: RetrospectiveUnit
    token: UUID
    region_revision: int
    expires_at: datetime
    look_only: bool = False


def _present(unit: RetrospectiveUnit) -> SlotAssessment:
    request = unit.request
    return classify_slot(
        request.plant,
        request.facts,
        request.capacity,
        Slot(unit.target_date, unit.slot_at),
        timezone.now(),
    )


def _replacement(
    unit: RetrospectiveUnit, now: datetime, archive: ArchiveAnswer
) -> SlotAssessment | None:
    request = unit.request
    plant = request.plant
    inputs = latest_inputs(
        plant,
        now,
        automatic=request.origin == RequestOrigin.AUTOMATIC,
        retained_id=request.facts_id,
    )
    if inputs is None:
        return None
    facts, capacity = inputs
    if (facts.pk, capacity.pk) != (request.facts_id, request.capacity_id):
        return None
    slot = Slot(unit.target_date, unit.slot_at)
    if request.withdrawal_id is not None:
        work = classify_withdrawal_slots(
            plant, facts, capacity, (slot,), now, request.withdrawal_id
        )
        return work[0] if work else None
    return classify_slot(plant, facts, capacity, slot, now, archive)


def _done(
    unit: RetrospectiveUnit,
    now: datetime,
    outcome: UnitOutcome,
    reason: MethodIssueStatus | str = "",
) -> None:
    unit.status = UnitStatus.DONE
    unit.outcome = outcome
    unit.reason = reason
    unit.finished_at = now
    unit.dispatched_at = None
    release(unit)
    unit.save(
        update_fields=(
            "status",
            "outcome",
            "reason",
            "replacement_key",
            "finished_at",
            "dispatched_at",
            "lease_token",
            "lease_expires_at",
        )
    )
    finish_if_complete(unit.request, now)


def _discard_others(unit: RetrospectiveUnit, forget_mails: ForgetMails) -> None:
    discard(other_rows(unit.request.plant, unit.target_date), forget_mails)


def _clear_day(unit: RetrospectiveUnit, forget_mails: ForgetMails) -> None:
    discard(rows_in_the_way(unit.request.plant, Slot(unit.target_date, unit.slot_at)), forget_mails)


def _stop(
    unit: RetrospectiveUnit,
    now: datetime,
    assessment: SlotAssessment | None,
    stop: tuple[UnitOutcome, str],
    forget_mails: ForgetMails,
) -> None:
    if assessment is not None and assessment.only_to_clear:
        _discard_others(unit, forget_mails)
        # Without them readers may show the day's live forecast.
        stop = _present(unit).ending or stop
    _done(unit, now, *stop)


def _day_was_filled(present: SlotAssessment) -> tuple[UnitOutcome, str] | None:
    if present.state == SlotState.ABSENT:
        return None
    if present.ending is None and present.has_other_rows:
        return UnitOutcome.NOT_COMPUTED, RetrospectiveRefusalReason.SUPERSEDED_INPUTS
    return present.ending or (UnitOutcome.ALREADY_THERE, "")


def _stop_before_lease(
    unit: RetrospectiveUnit, now: datetime, scope: UnitScope
) -> SlotAssessment | None:
    assessment: SlotAssessment | None
    if unit.replaces_issue_id is None:
        assessment = present = _present(unit)
        stop = _day_was_filled(present)
        if stop is None and unit.target_date < first_past_day():
            # The first day moved later. No refusal is kept, so the day counts again if it returns.
            stop = UnitOutcome.NOT_COMPUTED, RetrospectiveRefusalReason.SUPERSEDED_INPUTS
    else:
        assessment = _replacement(unit, now, scope.archive)
        stop = replacement_stop(unit, assessment)
    if stop is None:
        return assessment
    try:
        with transaction.atomic():
            _stop(unit, now, assessment, stop, scope.forget_mails)
    except IntegrityError as error:
        # Something still names a row to be taken away. No lease was taken that would count the try.
        log_failure(logger, "past_day_not_cleared", error, plant_id=unit.request.plant_id)
        unit.attempts += 1
        _retry(unit, next_retry_at(now, unit.attempts))
    return None


def _claim(scope: UnitScope) -> UnitLease | None:
    with transaction.atomic():
        lock_admission()
        now = timezone.now()
        if past_days_rest(now) or not may_start(
            now, Resource.COMPUTATION, exclude=(BackgroundKind.PAST_DAY, scope.unit_id)
        ):
            RetrospectiveUnit.objects.filter(pk=scope.unit_id, dispatched_at__isnull=False).update(
                dispatched_at=None
            )
            return None
        unit = scope.lock()
        now = timezone.now()
        if unit is None:
            RetrospectiveUnit.objects.filter(pk=scope.unit_id).update(dispatched_at=None)
            return None
        if unit.status == UnitStatus.DONE:
            return None
        unit.dispatched_at = None
        if not may_claim_background(now, BackgroundKind.PAST_DAY, unit.pk):
            unit.save(update_fields=("dispatched_at",))
            return None
        if held(unit, UnitStatus.RUNNING, now) or (
            unit.status != UnitStatus.RUNNING and unit.available_at > now
        ):
            return None
        if RETROSPECTIVE_UNIT.exhausted(unit.attempts):
            _done(unit, now, UnitOutcome.NOT_COMPUTED, MethodIssueStatus.ATTEMPTS_EXHAUSTED)
            return None
        if (assessment := _stop_before_lease(unit, now, scope)) is None:
            return None
        admitted = may_claim_background(timezone.now(), BackgroundKind.PAST_DAY, unit.pk)
        now = timezone.now()
        if not admitted or past_days_rest(now):
            unit.save(update_fields=("dispatched_at",))
            return None
        token = take(unit, UnitStatus.RUNNING, now, LEASE)
        mark_background_served(unit.request.plant_id, now)
        unit.save(
            update_fields=("status", "attempts", "lease_token", "lease_expires_at", "dispatched_at")
        )
        tenant = unit.request.plant.region.tenant
        advance_turn(
            band(BackgroundKind.PAST_DAY, tenant.is_internal),
            workspace_id=tenant.pk,
            item_id=scope.plant_id,
            is_internal=tenant.is_internal,
            now=now,
        )
        return UnitLease(
            unit,
            token,
            unit.request.plant.region.revision,
            cast(datetime, unit.lease_expires_at),
            assessment.needs_look,
        )


def _retry(unit: RetrospectiveUnit, at: datetime) -> None:
    unit.status = UnitStatus.RETRY
    unit.available_at = at
    release(unit)
    unit.save(
        update_fields=(
            "status",
            "attempts",
            "available_at",
            "lease_token",
            "lease_expires_at",
            "dispatched_at",
        )
    )


def _swap(
    unit: RetrospectiveUnit, new: MethodIssue, forget_mails: ForgetMails
) -> MethodIssueStatus | None:
    plant = unit.request.plant
    with transaction.atomic():
        _clear_day(unit, forget_mails)
        MethodIssue.objects.bulk_create([new])
        if (
            unit.replaces_issue_id is not None
            and new.mode == Mode.PAID
            and new.pk not in verified_plan_replays(plant.pk, {new.pk})
        ):
            transaction.set_rollback(True)
            return MethodIssueStatus.METHOD_ERROR
    return None


def _loses_its_calculation(
    unit: RetrospectiveUnit, assessment: SlotAssessment | None, reason: str
) -> bool:
    """Whether the day's calculation goes without a new one: its data cannot make one of the
    present version, and that of another version was to be renewed."""
    if reason in KEEPS_THE_DAY or assessment is None:
        return False
    request = unit.request
    asked = request.origin == RequestOrigin.MANUAL and request.withdrawal_id is None
    return assessment.state == SlotState.OTHER_VERSION or (
        asked and assessment.by_an_earlier_method
    )


def _finish_replacement(
    unit: RetrospectiveUnit,
    lease: UnitLease,
    now: datetime,
    result: RetrospectiveResult,
    scope: UnitScope,
) -> None:
    plant, forget_mails = unit.request.plant, scope.forget_mails
    # FOR UPDATE conflicts with the FK check of a delivery committing during the swap.
    list(
        MethodIssue.objects.select_for_update()
        .filter(pk__in=[unit.replaces_issue_id])
        .values_list("pk", flat=True)
    )
    assessment = _replacement(unit, now, scope.archive)
    stop = replacement_stop(unit, assessment)
    if stop is not None:
        _stop(unit, now, assessment, stop, forget_mails)
        return
    if result.reason is not None or len(result.rows) != 1:
        refused = result.reason or MethodIssueStatus.METHOD_ERROR
        if _loses_its_calculation(unit, assessment, refused):
            _clear_day(unit, forget_mails)
        _done(unit, now, UnitOutcome.NOT_COMPUTED, refused)
        return
    new = result.rows[0]
    if (
        assessment is None
        or plant.region.revision != lease.region_revision
        or new.inputs.get("incident_revision_ids") != list(assessment.current_incident_ids)
    ):
        _done(unit, now, UnitOutcome.NOT_COMPUTED, RetrospectiveRefusalReason.SUPERSEDED_INPUTS)
        return
    if (
        new.origin != MethodIssueOrigin.RETROSPECTIVE
        or new.version != present_version.PRESENT_VERSION
        or new.status != MethodIssueStatus.ISSUED
        or new.plant_id != plant.pk
        or new.slot_at != unit.slot_at
        or new.target_date != unit.target_date
        or new.capacity_id != unit.request.capacity_id
        or new.facts_id != unit.request.facts_id
        or not isinstance(new.diagnostics.get("configuration_assumed"), bool)
        or "target_runs" not in new.inputs
        or (assessment.source_mode == Mode.PAID and new.mode != Mode.PAID)
    ):
        _done(unit, now, UnitOutcome.NOT_COMPUTED, MethodIssueStatus.METHOD_ERROR)
    elif lease.look_only:
        intraday.store(new)
        _done(unit, now, UnitOutcome.REPLACED)
    elif reason := _swap(unit, new, forget_mails):
        _done(unit, now, UnitOutcome.NOT_COMPUTED, reason)
    else:
        _done(unit, now, UnitOutcome.REPLACED)


def _withdrawn_inputs(unit: RetrospectiveUnit, row: MethodIssue, now: datetime) -> bool:
    # Only weather used by the new calculation can invalidate it.
    look = row.diagnostics.get("intraday")
    inputs = row.inputs if look is None else look.get("inputs", {})
    if HostedRunWithdrawal.objects.filter(
        run_id__in=inputs.get("weather_ids", ()),
        withdrawn_at__lte=now,
    ).exists():
        return True
    # Replacements validate their own historical or prospective facts under the swap lock.
    return (
        unit.replaces_issue_id is None
        and not valid_site_facts_queryset(now).filter(pk=unit.request.facts_id).exists()
    )


@dataclass(frozen=True, slots=True)
class _Contended:
    error_type: str


def _finish_locked(
    unit: RetrospectiveUnit,
    lease: UnitLease,
    result: RetrospectiveResult | OpenMeteoError | OperationalError,
    now: datetime,
    scope: UnitScope,
) -> None:
    forget_mails = scope.forget_mails
    creating = unit.replaces_issue_id is None
    exhausted = RETROSPECTIVE_UNIT.exhausted(unit.attempts)
    if creating and (filled := _day_was_filled(present := _present(unit))) is not None:
        _stop(unit, now, present, filled, forget_mails)
    elif creating and unit.request.plant.region.revision != lease.region_revision:
        # A location change voids the result without spending the attempt.
        unit.attempts -= 1
        _retry(unit, now)
    elif isinstance(result, RetrospectiveResult) and (exhausted or not result.is_fault):
        if result.reason is None and result.rows and _withdrawn_inputs(unit, result.rows[0], now):
            _done(
                unit,
                now,
                UnitOutcome.NOT_COMPUTED,
                RetrospectiveRefusalReason.SUPERSEDED_INPUTS,
            )
        elif not creating:
            _finish_replacement(unit, lease, now, result, scope)
        elif (
            result.reason is None
            and len(result.rows) == 1
            and result.rows[0].version == present_version.PRESENT_VERSION
        ):
            _swap(unit, result.rows[0], forget_mails)
            _done(unit, now, UnitOutcome.COMPUTED)
        else:
            refused = result.reason or MethodIssueStatus.METHOD_ERROR
            if refused not in KEEPS_THE_DAY:
                _discard_others(unit, forget_mails)
            _done(unit, now, UnitOutcome.NOT_COMPUTED, refused)
    elif exhausted:
        _done(unit, now, UnitOutcome.NOT_COMPUTED, MethodIssueStatus.ATTEMPTS_EXHAUSTED)
    else:
        retry_after = result.retry_after_seconds if isinstance(result, OpenMeteoError) else None
        _retry(unit, next_retry_at(now, unit.attempts, retry_after))


def _finish_once(
    scope: UnitScope,
    lease: UnitLease,
    result: RetrospectiveResult | OpenMeteoError | OperationalError,
    *,
    nowait: bool,
) -> Literal["finished", "ownership_lost"] | _Contended:
    acquired = False
    try:
        with transaction.atomic():
            unit = scope.lock(nowait=nowait)
            acquired = True
            now = timezone.now()
            if unit is None or not owns(unit, lease.token, UnitStatus.RUNNING, now):
                return "ownership_lost"
            _finish_locked(unit, lease, result, now, scope)
            return "finished"
    except DatabaseError as error:
        if acquired or not is_lock_contention(error):
            raise
        return _Contended(type(error.__cause__).__name__)


def _finish_budget_seconds(
    lease: UnitLease,
    *,
    monotonic: Callable[[], float],
    deadline: float,
) -> float:
    actor_left = deadline - monotonic()
    lease_left = (lease.expires_at - timezone.now()).total_seconds()
    return min(actor_left, lease_left)


def _refunds_attempt(
    result: RetrospectiveResult | OpenMeteoError | OperationalError,
    *,
    exhausted: bool,
) -> bool:
    return isinstance(result, RetrospectiveResult) and (exhausted or not result.is_fault)


def _defer_contended(
    scope: UnitScope,
    lease: UnitLease,
    result: RetrospectiveResult | OpenMeteoError | OperationalError,
) -> Literal["deferred", "ownership_lost", "lease_fallback"]:
    try:
        with transaction.atomic():
            unit = (
                RetrospectiveUnit.objects.select_for_update(skip_locked=True)
                .filter(pk=scope.unit_id)
                .first()
            )
            if unit is None:
                return (
                    "lease_fallback"
                    if RetrospectiveUnit.objects.filter(pk=scope.unit_id).exists()
                    else "ownership_lost"
                )
            now = timezone.now()
            if not owns(unit, lease.token, UnitStatus.RUNNING, now):
                return "ownership_lost"
            exhausted = RETROSPECTIVE_UNIT.exhausted(unit.attempts)
            if _refunds_attempt(result, exhausted=exhausted):
                unit.attempts = max(0, unit.attempts - 1)
                retry_at = next_retry_at(now, 0)
            elif exhausted:
                retry_at = next_retry_at(now, 0)
            else:
                retry_after = (
                    result.retry_after_seconds if isinstance(result, OpenMeteoError) else None
                )
                retry_at = next_retry_at(now, unit.attempts, retry_after)
            _retry(unit, retry_at)
            return "deferred"
    except DatabaseError as error:
        if is_lock_contention(error):
            return "lease_fallback"
        raise


def _finish_fallback(
    scope: UnitScope,
    lease: UnitLease,
    result: RetrospectiveResult | OpenMeteoError | OperationalError,
    *,
    monotonic: Callable[[], float],
    deadline: float,
) -> Literal["deferred", "ownership_lost", "lease_fallback"]:
    if lease.expires_at <= timezone.now():
        return "ownership_lost"
    if (
        _finish_budget_seconds(lease, monotonic=monotonic, deadline=deadline)
        <= DATABASE_LOCK_SECONDS
    ):
        return "lease_fallback"
    return _defer_contended(scope, lease, result)


def finish_unit(
    scope: UnitScope,
    lease: UnitLease,
    result: RetrospectiveResult | OpenMeteoError | OperationalError,
    *,
    monotonic: Callable[[], float] = time.monotonic,
    wait: Callable[[float], None] = time.sleep,
    deadline: float,
) -> None:
    outcome = _finish_once(scope, lease, result, nowait=False)
    if not isinstance(outcome, _Contended):
        return
    last_error = outcome.error_type
    retries = 0
    for delay in _FINISH_RETRY_DELAYS:
        if (
            _finish_budget_seconds(lease, monotonic=monotonic, deadline=deadline)
            <= delay + DATABASE_STATEMENT_SECONDS
        ):
            break
        wait(delay)
        if (
            _finish_budget_seconds(lease, monotonic=monotonic, deadline=deadline)
            <= DATABASE_STATEMENT_SECONDS
        ):
            break
        retries += 1
        outcome = _finish_once(scope, lease, result, nowait=True)
        if outcome == "finished":
            logger.info(
                "job_finish_recovered kind=retrospective job_id=%s error_type=%s retries=%s",
                scope.unit_id,
                last_error,
                retries,
            )
            return
        if outcome == "ownership_lost":
            logger.warning(
                "job_finish_contended kind=retrospective job_id=%s error_type=%s "
                "retries=%s outcome=ownership_lost",
                scope.unit_id,
                last_error,
                retries,
            )
            return
        last_error = outcome.error_type
    deferred = _finish_fallback(scope, lease, result, monotonic=monotonic, deadline=deadline)
    logger.warning(
        "job_finish_contended kind=retrospective job_id=%s error_type=%s retries=%s outcome=%s",
        scope.unit_id,
        last_error,
        retries,
        deferred,
    )


def unit_scope(unit_id: int, forget_mails: ForgetMails = no_mails) -> UnitScope | None:
    identity = (
        RetrospectiveUnit.objects.filter(pk=unit_id)
        .values_list(
            "request_id",
            "request__plant_id",
            "request__plant__region_id",
            "request__plant__region__tenant_id",
        )
        .first()
    )
    return None if identity is None else UnitScope(unit_id, *identity, forget_mails=forget_mails)


def claim_unit(scope: UnitScope) -> UnitLease | None:
    return claim_unless_contended("retrospective", scope.unit_id, partial(_claim, scope))


def _add_look(
    unit: RetrospectiveUnit, elapsed: Callable[[], float], shared: PassWork | None
) -> RetrospectiveResult:
    request = unit.request
    parent = (
        MethodIssue.objects.select_related("configuration")
        .filter(
            pk__in=[unit.replaces_issue_id],
            plant=request.plant,
            origin=MethodIssueOrigin.RETROSPECTIVE,
        )
        .first()
    )
    if parent is None or parent.configuration is None:
        return RetrospectiveResult([], None, RetrospectiveRefusalReason.SUPERSEDED_INPUTS)
    site = past_weather_site(
        request.plant,
        request.facts,
        request.capacity if shared is None else shared.capacity(request.capacity),
        unit.slot_at,
        Mode(parent.mode),
        parent.configuration.measurement_basis,
    )
    try:
        look = intraday.calculate(parent, site, request.created_at, elapsed, shared)
    except ValueError as error:
        return _unreadable_inputs(request.plant_id, error)
    if look is None:
        return RetrospectiveResult([parent], None, MethodIssueStatus.METHOD_ERROR)
    parent.diagnostics["intraday"] = look
    return RetrospectiveResult([parent], None, None)


def compute_unit(
    lease: UnitLease, monotonic: Callable[[], float], shared: PassWork | None = None
) -> RetrospectiveResult | OpenMeteoError | OperationalError:
    unit = lease.unit
    request = unit.request
    plant = request.plant
    started = monotonic()
    try:
        if horizons(unit.slot_at, plant.region.timezone)[0] != unit.target_date:
            return RetrospectiveResult([], None, MethodIssueStatus.METHOD_ERROR)
        if reason := too_early(
            request.facts,
            request.capacity,
            unit.target_date,
            renewing=unit.replaces_issue_id is not None,
        ):
            return RetrospectiveResult([], None, reason)
        if shared is not None:
            shared.next_day()
        if lease.look_only:
            return _add_look(unit, lambda: monotonic() - started, shared)
        until_closing = (archive_is_cut if shared is None else shared.archive_is_cut)(
            plant.region, request.created_at
        )
        if not until_closing and unit.target_date < past_start.FIRST_DAY_WITH_WEATHER:
            return RetrospectiveResult([], None, MethodIssueStatus.TOO_FEW_MEMBERS)
        # One past forecast serves both decisions, the sale until 12:30 and the plan until 15:30:
        # with weather published between the two it would flatter the sale.
        return compute_retrospective(
            plant,
            request.facts,
            request.capacity if shared is None else shared.capacity(request.capacity),
            unit.slot_at,
            request.created_at,
            lambda: monotonic() - started,
            shared,
            weather_until=gate_window(MarketGate.SALE, unit.target_date).deadline
            if until_closing
            else None,
        )
    except (OpenMeteoError, OperationalError) as error:
        return error


def deliver_retrospective_unit(
    unit_id: int,
    *,
    monotonic: Callable[[], float] = time.monotonic,
    wait: Callable[[float], None] = time.sleep,
    forget_mails: ForgetMails = no_mails,
) -> None:
    """One day by itself; the worker takes many through `past_days_pass`."""
    deadline = monotonic() + TIME_LIMIT.total_seconds()
    scope = unit_scope(unit_id, forget_mails)
    if scope is None or (lease := claim_unit(scope)) is None:
        return
    result = compute_unit(lease, monotonic)
    finish_unit(scope, lease, result, monotonic=monotonic, wait=wait, deadline=deadline)

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import cast
from uuid import UUID

from django.db import OperationalError, transaction
from django.utils import timezone

from pyracast.background.admission import lock_admission
from pyracast.background.claims import claim_unless_contended
from pyracast.background.deadlines import LEASE
from pyracast.background.failures import log_failure
from pyracast.background.lease import held, owns, release, take
from pyracast.background.retry_policy import RETROSPECTIVE_UNIT
from pyracast.forecast_method.contract import MethodInput
from pyracast.openmeteo.access import Mode, configured_access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    PlantMethodFacts,
)
from pyracast.provider_retry import next_retry_at
from pyracast.regions.models import RegionStatus
from pyracast.update_clock import in_update_window

from . import issue
from .assemble import horizons
from .background_admission import (
    BackgroundKind,
    mark_background_served,
    may_claim_background,
    unit_in_flight,
)
from .inputs import WeatherSite, prepare
from .models import RequestStatus, RetrospectiveRequest, RetrospectiveUnit, UnitOutcome, UnitStatus
from .retrospective import issue_keys
from .retrospective_throttle import live_priority
from .runtime import lock_plant_for_forecast, plant_facts, refusal

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RetrospectiveResult:
    rows: list[MethodIssue]
    inputs: MethodInput | None
    reason: MethodIssueStatus | None


@dataclass(frozen=True)
class PastConfiguration:
    configuration: PlantConfiguration
    assumed: bool


def past_configuration(
    plant: Plant,
    facts: PlantMethodFacts,
    capacity: PlantCapacity,
    slot_at: datetime,
    known_by: datetime,
) -> PastConfiguration | MethodIssueStatus:
    configurations = PlantConfiguration.objects.filter(plant=plant, created_at__lte=known_by)
    configuration = configurations.filter(created_at__lte=slot_at).order_by("-revision").first()
    assumed = configuration is None
    if assumed:
        configuration = configurations.order_by("revision").first()
    reason = refusal(configuration, capacity, facts, plant.region)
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


def compute_retrospective(
    plant: Plant,
    facts: PlantMethodFacts,
    capacity: PlantCapacity,
    slot_at: datetime,
    known_by: datetime,
    elapsed: Callable[[], float],
) -> RetrospectiveResult:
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
        prepared = prepare(site, known_by, {}, meter_known_by=known_by, target_days=(day,))
    except ValueError as error:
        log_failure(logger, "method_inputs_failed", error, plant_id=plant.pk)
        return RetrospectiveResult([], None, MethodIssueStatus.METHOD_ERROR)
    rows = issue.compute_rows(
        site, chosen.configuration, prepared, elapsed, retry_database_errors=True
    )
    reason = None
    for row in rows:
        row.origin = MethodIssueOrigin.RETROSPECTIVE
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

    def lock(self) -> RetrospectiveUnit | None:
        plant = lock_plant_for_forecast(self.tenant_id, self.region_id, self.plant_id)
        if plant is None or plant.region.status != RegionStatus.APPROVED:
            return None
        unit = RetrospectiveUnit.objects.select_for_update().get(pk=self.unit_id)
        request = RetrospectiveRequest.objects.select_for_update().get(pk=self.request_id)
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


def _key_held(unit: RetrospectiveUnit) -> bool:
    return (
        issue_keys(unit.request.plant)
        .filter(slot_at=unit.slot_at, target_date=unit.target_date)
        .exists()
    )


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
            "finished_at",
            "dispatched_at",
            "lease_token",
            "lease_expires_at",
        )
    )
    request = unit.request
    if not request.units.exclude(status=UnitStatus.DONE).exists():
        request.status = RequestStatus.FINISHED
        request.finished_at = now
        request.save(update_fields=("status", "finished_at"))


def _claim(scope: UnitScope) -> UnitLease | None:
    with transaction.atomic():
        lock_admission()
        now = timezone.now()
        if live_priority(now) or unit_in_flight(
            now, exclude=(BackgroundKind.PAST_DAY, scope.unit_id)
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
        if _key_held(unit):
            _done(unit, now, UnitOutcome.ALREADY_THERE)
            return None
        admitted = may_claim_background(timezone.now(), BackgroundKind.PAST_DAY, unit.pk)
        now = timezone.now()
        if not admitted or in_update_window(now):
            unit.save(update_fields=("dispatched_at",))
            return None
        token = take(unit, UnitStatus.RUNNING, now, LEASE)
        mark_background_served(unit.request.plant_id, now)
        unit.save(
            update_fields=("status", "attempts", "lease_token", "lease_expires_at", "dispatched_at")
        )
        return UnitLease(unit, token, unit.request.plant.region.revision)


def _retry(unit: RetrospectiveUnit, at: datetime) -> None:
    unit.status = UnitStatus.RETRY
    unit.available_at = at
    release(unit)
    unit.save(
        update_fields=("status", "attempts", "available_at", "lease_token", "lease_expires_at")
    )


def _finish(
    scope: UnitScope,
    lease: UnitLease,
    result: RetrospectiveResult | OpenMeteoError | OperationalError,
) -> None:
    with transaction.atomic():
        unit = scope.lock()
        now = timezone.now()
        if unit is None or not owns(unit, lease.token, UnitStatus.RUNNING, now):
            return
        if _key_held(unit):
            _done(unit, now, UnitOutcome.ALREADY_THERE)
        elif unit.request.plant.region.revision != lease.region_revision:
            # A location change voids the result without spending the attempt.
            unit.attempts -= 1
            _retry(unit, now)
        elif isinstance(result, RetrospectiveResult):
            if result.reason is None:
                MethodIssue.objects.bulk_create(result.rows)
                _done(unit, now, UnitOutcome.COMPUTED)
            else:
                _done(unit, now, UnitOutcome.NOT_COMPUTED, result.reason)
        elif RETROSPECTIVE_UNIT.exhausted(unit.attempts):
            _done(unit, now, UnitOutcome.NOT_COMPUTED, MethodIssueStatus.ATTEMPTS_EXHAUSTED)
        else:
            retry_after = result.retry_after_seconds if isinstance(result, OpenMeteoError) else None
            _retry(unit, next_retry_at(now, unit.attempts, retry_after))


def deliver_retrospective_unit(
    unit_id: int, *, monotonic: Callable[[], float] = time.monotonic
) -> None:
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
    if identity is None:
        return
    scope = UnitScope(unit_id, *identity)
    lease = claim_unless_contended("retrospective", unit_id, partial(_claim, scope))
    if lease is None:
        return
    unit = lease.unit
    request = unit.request
    plant = request.plant
    started = monotonic()
    result: RetrospectiveResult | OpenMeteoError | OperationalError
    try:
        if horizons(unit.slot_at, plant.region.timezone)[0] != unit.target_date:
            result = RetrospectiveResult([], None, MethodIssueStatus.METHOD_ERROR)
        else:
            result = compute_retrospective(
                plant,
                request.facts,
                request.capacity,
                unit.slot_at,
                request.created_at,
                lambda: monotonic() - started,
            )
    except (OpenMeteoError, OperationalError) as error:
        result = error
    _finish(scope, lease, result)

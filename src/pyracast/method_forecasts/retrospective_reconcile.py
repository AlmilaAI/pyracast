import logging
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import chain
from zoneinfo import ZoneInfo

from django.db import IntegrityError, OperationalError, transaction
from django.db.models import Exists, F, Max, OuterRef, Q, Subquery
from django.utils import timezone
from psycopg.errors import LockNotAvailable

from pyracast.background.failures import BACK_OFF, Deferrals, isolate
from pyracast.db import violated_constraint
from pyracast.incidents.models import IncidentRevision
from pyracast.metering.official_schedules import OFFICIAL_PLAN_READ
from pyracast.plants.capacity import capacity_rows, local_day
from pyracast.plants.issue_choice import PlanDays
from pyracast.plants.layout import forecast_rows, method_serves_rows
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    Plant,
    PlantCapacity,
    PlantConfiguration,
    PlantMethodFacts,
    ProductionObservation,
    active_plant,
)
from pyracast.regions.models import approved_at_current_revision
from pyracast.regions.review import update_start
from pyracast.update_clock import QUALIFIED_ZONES
from pyracast.weather_centres.country_runs import ready_for_intraday

from . import retrospective
from .background_admission import CycleAdmission, QuietCheck, quiet_for_planning
from .gate import horizons
from .inputs import automatic_retrospective_facts_queryset, site_epoch_facts_queryset
from .models import (
    RequestOrigin,
    RequestStatus,
    RetrospectiveRequest,
    RetrospectiveUnit,
    UnitOutcome,
    UnitStatus,
)
from .renewal_inputs import waiting_for_earlier_weather
from .retrospective_freshness import (
    Slot,
    SlotAssessment,
    SlotState,
    classify_slots,
    replacement_stop,
)
from .runtime import lock_plant_for_forecast

logger = logging.getLogger(__name__)
WAITING = (UnitStatus.PENDING, UnitStatus.RETRY)
RECORDS_REST = timedelta(hours=1)


@dataclass(frozen=True, slots=True)
class _Candidate:
    plant_id: int
    region_id: int
    tenant_id: int
    request_id: int | None = None
    watermark: tuple[object, ...] = ()


def _dirty_requests(now: datetime, deferred: list[int]) -> list[_Candidate]:
    capacity = PlantCapacity.objects.filter(
        plant_id=OuterRef("plant_id"), recorded_at__lte=now
    ).order_by("-revision")
    facts = (
        automatic_retrospective_facts_queryset(now, retained_id=OuterRef("facts_id"))
        .filter(plant_id=OuterRef("plant_id"))
        .order_by("-revision")
    )
    revisions = IncidentRevision.objects.filter(
        incident__plant_id=OuterRef("plant_id"), created_at__lte=now
    )
    configurations = PlantConfiguration.objects.filter(plant_id=OuterRef("plant_id"))
    waiting = RetrospectiveUnit.objects.filter(request_id=OuterRef("pk"), status__in=WAITING)
    # An estimate learns from the days before the one its slot is on.
    production = ProductionObservation.objects.filter(
        plant_id=OuterRef("plant_id"),
        is_current=True,
        starts_at__lt=OuterRef("newest_waiting_slot"),
        created_at__gt=OuterRef("created_at"),
        created_at__lte=now,
    ).order_by()
    dirty = (
        RetrospectiveRequest.objects.filter(
            active_plant("plant__"),
            Exists(waiting),
            status=RequestStatus.OPEN,
            origin=RequestOrigin.AUTOMATIC,
        )
        .exclude(plant_id__in=deferred)
        .annotate(
            latest_capacity=Subquery(capacity.values("pk")[:1]),
            latest_facts=Subquery(facts.values("pk")[:1]),
            latest_incident=Subquery(revisions.order_by("-pk").values("pk")[:1]),
            newest_waiting_slot=Subquery(waiting.order_by("-slot_at").values("slot_at")[:1]),
            latest_production=Subquery(
                production.values("plant_id").annotate(latest=Max("created_at")).values("latest")
            ),
        )
        .filter(
            Q(latest_capacity__isnull=True)
            | ~Q(latest_capacity=F("capacity_id"))
            | Q(latest_facts__isnull=True)
            | ~Q(latest_facts=F("facts_id"))
            | Exists(revisions.filter(created_at__gt=OuterRef("created_at")))
            | Q(latest_production__isnull=False)
            | Exists(configurations.filter(created_at__gt=OuterRef("created_at")))
            | ~approved_at_current_revision("plant__region__")
            | Q(plant__current_configuration__isnull=True)
        )
        .order_by("plant_id")
        .values_list(
            "plant_id",
            "plant__region_id",
            "plant__region__tenant_id",
            "pk",
            "latest_capacity",
            "latest_facts",
            "latest_incident",
            "latest_production",
            "plant__current_configuration_id",
            "plant__region__revision",
            "plant__region__status",
        )
    )
    return [
        _Candidate(plant, region, tenant, request, tuple(mark))
        for plant, region, tenant, request, *mark in dirty
    ]


def _sweep(plant: Plant, request_id: int, now: datetime) -> bool:
    waiting = list(
        RetrospectiveUnit.objects.select_for_update(nowait=True)
        .filter(request_id=request_id, status__in=WAITING)
        .order_by("pk")
    )
    if not waiting:
        return False
    request = RetrospectiveRequest.objects.select_for_update(nowait=True).get(pk=request_id)
    assessments: dict[Slot, SlotAssessment] = {}
    slots = tuple(Slot(unit.target_date, unit.slot_at) for unit in waiting)
    inputs = retrospective.latest_inputs(plant, now, automatic=True, retained_id=request.facts_id)
    if inputs and update_start(plant.region) and plant.current_configuration_id:
        assessments = {a.slot: a for a in classify_slots(plant, *inputs, slots, now)}
    changes: dict[tuple[UnitOutcome, str], list[int]] = {}
    changed_keys = []
    for unit, slot in zip(waiting, slots, strict=True):
        assessment = assessments.get(slot)
        if assessment is not None and assessment.only_to_clear:
            # Changed records leave its work as it is, and only its delivery does it.
            continue
        planned_key = unit.replacement_key
        if stop := replacement_stop(unit, assessment):
            changes.setdefault(stop, []).append(unit.pk)
            if planned_key != unit.replacement_key:
                changed_keys.append(unit)
    if changed_keys:
        request.units.bulk_update(changed_keys, ["replacement_key"])
    for (outcome, reason), ids in changes.items():
        request.units.filter(pk__in=ids).update(
            status=UnitStatus.DONE,
            finished_at=now,
            dispatched_at=None,
            outcome=outcome,
            reason=reason,
        )
    retrospective.finish_if_complete(request, now)
    return request.status == RequestStatus.OPEN


def _stored_slots(
    plant: Plant, facts: PlantMethodFacts, now: datetime, *, issue_ids: set[int] | None = None
) -> dict[PlantMethodFacts, list[Slot]]:
    zone = plant.region.timezone
    rows = MethodIssue.objects.filter(
        plant=plant,
        origin=MethodIssueOrigin.RETROSPECTIVE,
        target_date__lt=now.astimezone(ZoneInfo(zone)).date(),
    )
    if issue_ids is not None:
        rows = rows.filter(pk__in=issue_ids)
    # A manual range can adopt a newer altitude for just the days it computed.
    newer = (
        site_epoch_facts_queryset()
        .filter(plant=plant, recorded_at__lte=now, revision__gt=facts.revision)
        .in_bulk()
    )
    groups: dict[PlantMethodFacts, list[Slot]] = {}
    for day, at, pk in rows.order_by("-target_date", "-slot_at", "pk").values_list(
        "target_date", "slot_at", "facts_id"
    ):
        if horizons(at, zone)[0] == day:
            groups.setdefault(newer.get(pk, facts), []).append(Slot(day, at))
    return groups


def failed_replacements(plant: Plant, now: datetime, issue_ids: set[int]) -> set[int]:
    """Only a refusal for the inputs the planner would use today still blocks replacement."""
    active = RetrospectiveUnit.objects.filter(
        request__plant=plant, replacement_key=OuterRef("replacement_key")
    ).exclude(status=UnitStatus.DONE)
    found = retrospective.refusals(plant, now, Q(~Exists(active), replaces_issue_id__in=issue_ids))
    refused = {
        row.replacement_key: row.replaces_issue_id
        for row, again in found.items()
        if now < again and row.replaces_issue_id is not None
    }
    if not refused or (inputs := retrospective.latest_inputs(plant, now, automatic=True)) is None:
        return set()
    default, capacity = inputs
    groups = _stored_slots(plant, default, now, issue_ids=set(refused.values()))
    return {
        refused[row.replacement_key]
        for facts, slots in groups.items()
        for row in classify_slots(plant, facts, capacity, slots, now)
        if row.replacement_key in refused
    }


def _replacement_work(
    plant: Plant, facts: PlantMethodFacts, capacity: PlantCapacity, slots: list[Slot], now: datetime
) -> tuple[SlotAssessment, ...]:
    candidates = [
        a
        for a in classify_slots(plant, facts, capacity, slots, now)
        if a.needs_look or a.state in (SlotState.STALE, SlotState.INVALID_EVIDENCE)
    ]
    keys = Q(replacement_key__in=[a.replacement_key for a in candidates])
    found = retrospective.refusals(plant, now, keys)
    refused = {row.replacement_key for row, again in found.items() if now < again}
    return tuple(a for a in candidates if a.replacement_key not in refused)


def _records_have_rested(estimates: Iterable[SlotAssessment], now: datetime) -> bool:
    corrections = [item.corrected_at for item in estimates if item.corrected_at is not None]
    return all(now - at >= RECORDS_REST for at in corrections)


def _next_work(
    plant: Plant, default_facts: PlantMethodFacts, capacity: PlantCapacity, now: datetime
) -> retrospective.PlannedWork | None:
    outdated = [
        (
            retrospective.Selection(plant, facts, capacity, None, now),
            _replacement_work(plant, facts, capacity, slots, now),
        )
        for facts, slots in _stored_slots(plant, default_facts, now).items()
    ]
    if not _records_have_rested(chain.from_iterable(stale for _, stale in outdated), now):
        return None
    for selection, stale in outdated:
        # A changed outage renews a corrected estimate too, however short its record became.
        edited = tuple(
            item
            for item in stale
            if not item.needs_look and (item.corrected_at is None or item.shown_with_other_outages)
        )
        if work := retrospective.edited_work(selection, edited):
            return work
    if missing := retrospective.missing_work(plant, now):
        return missing
    for selection, stale in outdated:
        corrected = tuple(item for item in stale if item.corrected_at is not None)
        if work := retrospective.corrected_work(selection, corrected):
            return work
    plans = PlanDays(plant, now, OFFICIAL_PLAN_READ)
    for selection, stale in outdated:
        looks = [a for a in stale if a.needs_look and plans.filed(a.slot.target_date)]
        ready = ready_for_intraday([a.slot.target_date for a in looks], now)
        pending = tuple(
            replace(a, state=SlotState.STALE) for a in looks if a.slot.target_date in ready
        )
        if work := retrospective.edited_work(selection, pending):
            return work
    return None


def _plan(plant: Plant, now: datetime, is_quiet: QuietCheck) -> None:
    if (
        update_start(plant.region) is None
        or RetrospectiveRequest.objects.filter(plant=plant, status=RequestStatus.OPEN).exists()
    ):
        return
    configuration = plant.current_configuration
    inputs = retrospective.latest_inputs(plant, now, automatic=True)
    if inputs is None or configuration is None:
        return
    default_facts, capacity = inputs
    rows = forecast_rows(capacity_rows(capacity), local_day(now, plant.region.timezone))
    if not method_serves_rows(rows, configuration.measurement_basis):
        return
    planned = _next_work(plant, default_facts, capacity, now)
    # Nothing renews a forecast again for weather that came after it.
    if planned is None or waiting_for_earlier_weather((plant.pk,), now):
        return
    if not is_quiet(max(now, timezone.now())):
        return
    work = planned.assessments
    zone = ZoneInfo(plant.region.timezone)
    request = RetrospectiveRequest(
        plant=plant,
        facts=planned.facts,
        capacity=planned.capacity,
        origin=RequestOrigin.AUTOMATIC,
        first_day=work[-1].slot.target_date,
        last_day=work[0].slot.target_date,
        times=sorted({a.slot.slot_at.astimezone(zone).strftime("%H:%M") for a in work}),
        created_at=now,
    )
    retrospective.create_locked_request(request, work)


class _Planner:
    def __init__(self) -> None:
        self.last_plant_id = 0
        self.last_sweep_plant_id = 0
        self.checked_open: dict[int, tuple[object, ...]] = {}
        self.failures = Deferrals(BACK_OFF)

    def candidates(self, now: datetime) -> Iterator[_Candidate]:
        dirty = _dirty_requests(now, self.failures.active(now))
        self.checked_open = {
            row.request_id: row.watermark
            for row in dirty
            if row.request_id is not None and self.checked_open.get(row.request_id) == row.watermark
        }
        unchecked = [row for row in dirty if row.request_id not in self.checked_open]
        if unchecked:
            sweep = next(
                (row for row in unchecked if row.plant_id > self.last_sweep_plant_id), unchecked[0]
            )
            self.last_sweep_plant_id = sweep.plant_id
            yield sweep

        opened = RetrospectiveRequest.objects.filter(
            plant_id=OuterRef("pk"), status=RequestStatus.OPEN
        )
        plant = (
            Plant.objects.active()
            .filter(
                approved_at_current_revision("region__"),
                ~Exists(opened),
                region__timezone__in=QUALIFIED_ZONES,
            )
            .exclude(pk__in=self.failures.active(now))
            .alias(after_cursor=Q(pk__gt=self.last_plant_id))
            .order_by("-after_cursor", "pk")
            .values_list("pk", "region_id", "region__tenant_id")
            .first()
        )
        if plant:
            self.last_plant_id = plant[0]
            yield _Candidate(*plant)

    def reconcile(
        self, row: _Candidate, now: datetime, is_quiet: QuietCheck = quiet_for_planning
    ) -> None:
        try:
            with transaction.atomic():
                plant = lock_plant_for_forecast(
                    row.tenant_id, row.region_id, row.plant_id, nowait=True
                )
                now = max(now, timezone.now())
                if plant is None or not is_quiet(now):
                    return
                if row.request_id is None:
                    _plan(plant, now, is_quiet)
                    return
                still_open = _sweep(plant, row.request_id, now)
            if still_open:
                self.checked_open[row.request_id] = row.watermark
        except OperationalError as error:
            if not isinstance(error.__cause__, LockNotAvailable):
                raise
        except IntegrityError as error:
            if violated_constraint(error) != retrospective.OPEN_REQUEST_CONSTRAINT:
                raise


_planner = _Planner()


def reconcile_retrospective(
    now: datetime,
    *,
    admission: CycleAdmission | None = None,
) -> None:
    now = max(now, timezone.now())
    is_quiet = quiet_for_planning if admission is None else admission.quiet_for_planning
    if is_quiet(now):
        isolate(
            _planner.candidates(now),
            lambda row: _planner.reconcile(row, now, is_quiet),
            logger=logger,
            event="retrospective_plan_failed",
            name=lambda row: str(row.plant_id),
            back_off=lambda row: _planner.failures.defer(row.plant_id, now),
        )

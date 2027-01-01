from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from hashlib import sha256
from typing import TYPE_CHECKING, NamedTuple, TypedDict
from zoneinfo import ZoneInfo

from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.db.models import Case, Count, Exists, F, Max, Min, OuterRef, Q, QuerySet, Value, When
from django.db.models.functions import Coalesce, ExtractHour, ExtractMinute

from pyracast.accounts.authorization import require_platform_admin
from pyracast.accounts.models import ServiceCursor
from pyracast.background.lease import claimable
from pyracast.db import violated_constraint
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.forecast_method.levels import METER_LAG_DAYS, MIN_METER_DAYS
from pyracast.incidents.models import IncidentRevision
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import EpiasConnection
from pyracast.metering.subscriptions import expected_meter_delivery_days
from pyracast.plants import past_start
from pyracast.plants.capacity import capacity_rows, history_start, latest_capacity
from pyracast.plants.layout import forecast_rows, method_serves_rows
from pyracast.plants.measurements import (
    meter_configuration_snapshot,
    select_configuration_meter,
)
from pyracast.plants.models import (
    CONFIRMED_IMPORT_STATUSES,
    OPEN_IMPORT_STATUSES,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    PlantCapacity,
    PlantMethodFacts,
    ProductionImportJob,
    WithdrawalIssueImpact,
    active_plant,
)
from pyracast.plants.morning_work import morning_phase
from pyracast.plants.past_start import PRODUCTION_DAYS_NEEDED, first_past_day
from pyracast.plants.present_version import (
    at_the_morning,
    holding,
    of_a_later_version,
    of_another_version,
)
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.review import update_start
from pyracast.update_clock import MORNING_UTC, morning_clock, past_days_rest

from .archived_weather import archive_is_cut
from .deleted_days import deleted_days
from .gate import DAY
from .inputs import automatic_retrospective_facts_queryset, latest_site_facts
from .models import (
    DELETIONS,
    MethodSlotJob,
    RequestOrigin,
    RequestStatus,
    RetrospectiveRefusalReason,
    RetrospectiveRequest,
    RetrospectiveUnit,
    UnitOutcome,
    UnitStatus,
)
from .renewal_inputs import earliest_weather_is_in, region_point, weather_points
from .retrospective_freshness import Slot as Slot
from .retrospective_freshness import SlotAssessment, SlotState, classify_slots
from .runtime import lock_plant_for_forecast
from .weather_authority import lock_weather_operator
from .weather_history_eligibility import method_served_at_approved_location

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations

MAX_UNITS = 1000
RESULT_PAGE = 50
# Days from the first refusal of a past day to the next try, from the second and so on; the last
# one stays. Time alone decides: no date tells reliably that what a day lacked has come since.
TRIED_AGAIN_AFTER = (1, 2, 4, 8, 16, 30)
FAULTS = (MethodIssueStatus.METHOD_ERROR, MethodIssueStatus.ATTEMPTS_EXHAUSTED)
# A fault, or records that moved on, says nothing about the day: what it shows stays.
KEEPS_THE_DAY = frozenset(
    (
        *FAULTS,
        RetrospectiveRefusalReason.INVALID_EVIDENCE,
        RetrospectiveRefusalReason.SUPERSEDED_INPUTS,
    )
)
OPEN_REQUEST_CONSTRAINT = "retrospectiverequest_open_plant_uniq"


@dataclass(frozen=True)
class Period:
    first: date
    last: date
    times: tuple[str, ...]


@dataclass(frozen=True)
class Selection:
    plant: Plant
    facts: PlantMethodFacts
    capacity: PlantCapacity
    period: Period | None
    as_of: datetime


def latest_facts(plant: Plant, as_of: datetime) -> PlantMethodFacts | None:
    return latest_site_facts(plant.pk, plant.region, as_of=as_of)


def day_ahead_slot(day: date) -> Slot:
    return Slot(day, datetime.combine(day - DAY, MORNING_UTC))


def first_morning_at(plant: Plant) -> datetime | None:
    return (
        MethodSlotJob.objects.filter(morning_phase(), at_the_morning("slot_at"), plant=plant)
        .order_by("slot_at")
        .values_list("slot_at", flat=True)
        .first()
    )


def first_live_issue_day(plant: Plant) -> date | None:
    """The first day that a live forecast of the present version holds."""
    return (
        holding(MethodIssue.objects.filter(plant=plant))
        .order_by("target_date")
        .values_list("target_date", flat=True)
        .first()
    )


def first_day_with_history(
    facts: PlantMethodFacts, capacity: PlantCapacity, *, renewing: bool = False
) -> date:
    """A day that already shows a forecast is renewed on the short record that forecast had."""
    needed = MIN_METER_DAYS + METER_LAG_DAYS - 1 if renewing else PRODUCTION_DAYS_NEEDED
    return history_start(facts.history_from, capacity) + needed * DAY


def _has_weather(facts: PlantMethodFacts, capacity: PlantCapacity, day: date) -> bool:
    """The days before named runs wait for their whole weather, as each is calculated once."""
    return day >= past_start.FIRST_DAY_WITH_WEATHER or (
        day >= past_start.first_day_with_weather()
        and earliest_weather_is_in(facts, history_start(facts.history_from, capacity))
    )


def _first_reachable_day(facts: PlantMethodFacts, capacity: PlantCapacity) -> date:
    first = max(past_start.first_day_with_weather(), first_day_with_history(facts, capacity))
    return first if _has_weather(facts, capacity, first) else past_start.FIRST_DAY_WITH_WEATHER


def _first_calculable_day(facts: PlantMethodFacts, capacity: PlantCapacity) -> date:
    return max(first_past_day(), _first_reachable_day(facts, capacity))


def too_early(
    facts: PlantMethodFacts, capacity: PlantCapacity, day: date, *, renewing: bool
) -> MethodIssueStatus | None:
    """Why nothing can be calculated for a day so early, whatever is stored of it."""
    if day < first_day_with_history(facts, capacity, renewing=renewing):
        return MethodIssueStatus.SHORT_METER_HISTORY
    return None if _has_weather(facts, capacity, day) else MethodIssueStatus.TOO_FEW_MEMBERS


def _first_day_to_renew(plant: Plant, today: date) -> date:
    first: date | None = (
        MethodIssue.objects.replaceable()
        .filter(of_another_version(), plant=plant)
        .order_by("target_date")
        .values_list("target_date", flat=True)
        .first()
    )
    return today if first is None else first


def _first_kept_day(plant: Plant, reachable: date, first: date) -> date:
    """Days calculated while the setting was earlier stay, and are renewed like the others."""
    kept: date | None = (
        MethodIssue.objects.filter(
            plant=plant,
            origin=MethodIssueOrigin.RETROSPECTIVE,
            target_date__gte=reachable,
            target_date__lt=first,
        )
        .order_by("target_date")
        .values_list("target_date", flat=True)
        .first()
        if reachable < first
        else None
    )
    return first if kept is None else kept


def _period(
    plant: Plant, now: datetime, facts: PlantMethodFacts, capacity: PlantCapacity
) -> Period | None:
    configuration = plant.current_configuration
    region = plant.region
    zone = ZoneInfo(region.timezone)
    today = now.astimezone(zone).date()
    if configuration is None or not method_serves_rows(
        forecast_rows(capacity_rows(capacity), today), configuration.measurement_basis
    ):
        return None
    if update_start(region) is None:
        return None

    last = today - DAY
    reachable = _first_reachable_day(facts, capacity)
    first = _first_kept_day(plant, reachable, max(first_past_day(), reachable))
    # A day that is too early to calculate can still show a forecast of another version.
    first = min(first, _first_day_to_renew(plant, today))
    if last < first:
        return None
    return Period(first, last, (morning_clock(today, region.timezone),))


def computable_period(plant: Plant, now: datetime) -> Period | None:
    if not Plant.objects.active().filter(pk=plant.pk).exists():
        return None
    selection = read_selection(plant, now)
    return selection.period if selection is not None else None


def stored_period(plant: Plant, now: datetime) -> Period | None:
    # Saved days stay readable after a move; only a new calculation needs facts of the cell.
    capacity = latest_capacity(plant.pk, as_of=now)
    facts = latest_facts(plant, now) or (
        PlantMethodFacts.objects.filter(plant=plant, recorded_at__lte=now)
        .order_by("-revision")
        .first()
    )
    if capacity is None or facts is None:
        return None
    return _period(plant, now, facts, capacity)


def requested_slots(
    plant: Plant,
    first: date,
    last: date,
    times: tuple[str, ...] | None,
    now: datetime,
    *,
    stored: bool = False,
) -> tuple[Slot, ...]:
    period = stored_period(plant, now) if stored else computable_period(plant, now)
    return _requested_slots(period, first, last, times)


def _requested_slots(
    period: Period | None,
    first: date,
    last: date,
    times: tuple[str, ...] | None,
) -> tuple[Slot, ...]:
    if period is None or first < period.first:
        raise DomainError(ErrorCode.DATE_OUT_OF_RANGE, field="first_day")
    if first > last or last > period.last:
        raise DomainError(ErrorCode.DATE_OUT_OF_RANGE, field="last_day")
    if times is not None and times != period.times:
        raise DomainError(ErrorCode.INVALID_REQUEST, field="times")
    days = (last - first).days + 1
    if days > MAX_UNITS:
        raise DomainError(ErrorCode.INVALID_REQUEST, field="last_day")
    return tuple(day_ahead_slot(first + offset * DAY) for offset in range(days))


def issue_keys(plant: Plant) -> QuerySet[MethodIssue]:
    return MethodIssue.objects.customer_visible().filter(plant=plant)


def _new_unit(request: RetrospectiveRequest, assessment: SlotAssessment) -> RetrospectiveUnit:
    unit = RetrospectiveUnit(
        request=request,
        target_date=assessment.slot.target_date,
        slot_at=assessment.slot.slot_at,
        available_at=request.created_at,
    )
    if assessment.settled and assessment.ending is not None:
        unit.outcome, unit.reason = assessment.ending
    else:
        unit.replaces_issue_id = assessment.source_issue_id
        unit.replacement_key = assessment.replacement_key
        if assessment.state == SlotState.INVALID_EVIDENCE:
            unit.outcome = UnitOutcome.NOT_COMPUTED
            unit.reason = RetrospectiveRefusalReason.INVALID_EVIDENCE
    if unit.outcome:
        unit.status = UnitStatus.DONE
        unit.finished_at = request.created_at
    return unit


def _open_request_conflict() -> ConflictError:
    return ConflictError(
        ErrorCode.PENDING_REQUEST_LIMIT, "A retrospective request is already open for this plant."
    )


def create_locked_request(
    request: RetrospectiveRequest, assessments: tuple[SlotAssessment, ...]
) -> RetrospectiveRequest:
    units = [_new_unit(request, assessment) for assessment in assessments]
    if all(unit.status == UnitStatus.DONE for unit in units):
        if RetrospectiveRequest.objects.filter(
            plant=request.plant, status=RequestStatus.OPEN
        ).exists():
            raise _open_request_conflict()
        request.status = RequestStatus.FINISHED
        request.finished_at = request.created_at
    request.save(force_insert=True)
    RetrospectiveUnit.objects.bulk_create(units)
    return request


def finish_if_complete(request: RetrospectiveRequest, now: datetime) -> None:
    if not request.units.exclude(status=UnitStatus.DONE).exists():
        request.status = RequestStatus.FINISHED
        request.finished_at = now
        request.save(update_fields=("status", "finished_at"))


def classify_withdrawal_slots(
    plant: Plant,
    facts: PlantMethodFacts,
    capacity: PlantCapacity,
    slots: tuple[Slot, ...],
    now: datetime,
    withdrawal_id: int,
) -> tuple[SlotAssessment, ...]:
    impacts = WithdrawalIssueImpact.objects.filter(
        plant=plant,
        withdrawal_id=withdrawal_id,
        issue_origin=MethodIssueOrigin.RETROSPECTIVE,
        withdrawal__withdrawn_at__lte=now,
    )
    listed = set(impacts.values_list("recorded_issue_id", flat=True))
    result = []
    for assessment in classify_slots(plant, facts, capacity, slots, now):
        if assessment.source_issue_id not in listed:
            continue
        if assessment.state == SlotState.CURRENT:
            key = sha256(f"{withdrawal_id}:{assessment.replacement_key}".encode()).hexdigest()
            assessment = replace(assessment, state=SlotState.STALE, replacement_key=key)
        result.append(assessment)
    return tuple(result)


@transaction.atomic
def start_withdrawal_replacement(
    actor: User,
    withdrawal_id: int,
    region_id: int,
    *,
    expected_facts: int,
    expected_capacity: int,
    now: datetime,
) -> RetrospectiveRequest:
    actor = lock_weather_operator(actor, now)
    identity = (
        Plant.objects.active()
        .filter(region_id=region_id)
        .values_list("region__tenant_id", "pk")
        .first()
    )
    if not identity:
        raise DomainError(ErrorCode.NOT_FOUND, status=404)
    plant = lock_plant_for_forecast(identity[0], region_id, identity[1])
    if not plant or not update_start(plant.region) or not (inputs := latest_inputs(plant, now)):
        raise ConflictError(ErrorCode.CONFLICT)
    facts, capacity = inputs
    if (facts.pk, capacity.pk) != (expected_facts, expected_capacity):
        raise ConflictError(ErrorCode.CONFLICT)
    if RetrospectiveRequest.objects.filter(plant=plant, status=RequestStatus.OPEN).exists():
        raise _open_request_conflict()
    rows = plant.withdrawal_impacts.filter(
        withdrawal_id=withdrawal_id, issue_origin=MethodIssueOrigin.RETROSPECTIVE
    )
    slots = tuple(
        Slot(day, at)
        for day, at in rows.order_by("-target_date", "-slot_at").values_list(
            "target_date", "slot_at"
        )
    )
    work = classify_withdrawal_slots(plant, facts, capacity, slots, now, withdrawal_id)[:MAX_UNITS]
    if not work:
        raise ConflictError(ErrorCode.CONFLICT)
    zone = ZoneInfo(plant.region.timezone)
    request = RetrospectiveRequest(
        plant=plant,
        actor=actor,
        facts=facts,
        capacity=capacity,
        withdrawal_id=withdrawal_id,
        origin=RequestOrigin.MANUAL,
        first_day=work[-1].slot.target_date,
        last_day=work[0].slot.target_date,
        times=sorted({a.slot.slot_at.astimezone(zone).strftime("%H:%M") for a in work}),
        created_at=now,
    )
    return create_locked_request(request, work)


def start_retrospective(
    actor: User,
    region_id: int,
    first: date,
    last: date,
    times: tuple[str, ...],
    *,
    expected_facts: int,
    expected_capacity: int,
    now: datetime,
    only: Collection[date] | None = None,
) -> RetrospectiveRequest:
    """`only` are the days to calculate where not all from `first` to `last` are. Only a request
    without it, for the days themselves, calculates days whose forecasts were deleted."""
    require_platform_admin(actor)
    identity = (
        Plant.objects.active()
        .filter(region_id=region_id)
        .values_list("region__tenant_id", "pk")
        .first()
    )
    if identity is None:
        raise DomainError(ErrorCode.NOT_FOUND, status=404)
    tenant_id, plant_id = identity
    try:
        with transaction.atomic():
            plant = lock_plant_for_forecast(tenant_id, region_id, plant_id, nowait=True)
            if plant is None:
                raise DomainError(ErrorCode.NOT_FOUND, status=404)
            selection = read_selection(plant, now)
            if selection is None:
                raise DomainError(ErrorCode.DATE_OUT_OF_RANGE, field="first_day")
            facts, capacity = selection.facts, selection.capacity
            if (facts.pk, capacity.pk) != (expected_facts, expected_capacity):
                raise ConflictError(
                    ErrorCode.CONFLICT,
                    details={"expected_facts": facts.pk, "expected_capacity": capacity.pk},
                )
            slots = _requested_slots(selection.period, first, last, times)
            if only is not None:
                wanted = set(only) - deleted_days([plant.pk])[plant.pk]
                slots = tuple(slot for slot in slots if slot.target_date in wanted)
                if not slots:
                    raise ConflictError(ErrorCode.CONFLICT)
            request = RetrospectiveRequest(
                plant=plant,
                facts=facts,
                capacity=capacity,
                actor=actor,
                origin=RequestOrigin.MANUAL,
                first_day=first,
                last_day=last,
                times=list(times),
                created_at=now,
            )
            return create_locked_request(
                request, classify_slots(plant, facts, capacity, slots, now)
            )
    except IntegrityError as error:
        if violated_constraint(error) == OPEN_REQUEST_CONSTRAINT:
            raise _open_request_conflict() from error
        raise


@dataclass(frozen=True)
class RequestProgress:
    id: int
    origin: str
    actor_name: str | None
    first_day: date
    last_day: date
    created_at: datetime
    status: str
    finished_at: datetime | None
    total: int
    computed: int
    replaced: int
    already_there: int
    not_computed_count: int
    saved_at_start: int
    # Of a request that only deleted: what it deleted.
    deletion: str | None

    @property
    def completed(self) -> int:
        return self.computed + self.replaced + self.already_there + self.not_computed_count

    @property
    def work_total(self) -> int:
        return self.total - self.saved_at_start

    @property
    def work_done(self) -> int:
        return self.completed - self.saved_at_start


@dataclass(frozen=True)
class CalculationSummary:
    progress: RequestProgress
    clocks: tuple[str, ...]


@dataclass(frozen=True)
class RetrospectivePage:
    selection: Selection | None
    default_days: tuple[date, date] | None
    open_request_id: int | None
    other_calculations: tuple[CalculationSummary, ...]

    @property
    def period(self) -> Period | None:
        return self.selection.period if self.selection is not None else None

    @property
    def expected_facts(self) -> int | None:
        return self.selection.facts.pk if self.selection is not None else None

    @property
    def expected_capacity(self) -> int | None:
        return self.selection.capacity.pk if self.selection is not None else None


class Refusal(NamedTuple):
    target_date: date
    slot_at: datetime
    replacement_key: str
    replaces_issue_id: int | None


def refusals(plant: Plant, now: datetime, *which: Q) -> dict[Refusal, datetime]:
    """From when on each refused day is tried again. An outage before it that was entered or
    changed since starts the count anew, as other facts or another replacement key do."""
    outage_changed = IncidentRevision.objects.filter(
        incident__plant=plant,
        incident__starts_at__lt=OuterRef("slot_at"),
        created_at__gt=OuterRef("request__created_at"),
    )
    rows = (
        RetrospectiveUnit.objects.filter(
            *which, ~Exists(outage_changed), request__plant=plant, outcome=UnitOutcome.NOT_COMPUTED
        )
        .exclude(reason__in=(RetrospectiveRefusalReason.SUPERSEDED_INPUTS, *DELETIONS))
        .values_list(*Refusal._fields)
        .annotate(times=Count("pk"), last=Max(Coalesce("request__finished_at", Value(now))))
    )
    return {
        Refusal(*refusal): last + TRIED_AGAIN_AFTER[min(times, len(TRIED_AGAIN_AFTER)) - 1] * DAY
        for *refusal, times, last in rows
    }


def _refused(
    selection: Selection, missing: list[SlotAssessment], *, faults: bool = True
) -> dict[Slot, datetime]:
    asked = Q(
        request__facts=selection.facts,
        request__capacity=selection.capacity,
        slot_at__in=[a.slot.slot_at for a in missing if not a.replacement_key],
    ) | Q(replacement_key__in=[a.replacement_key for a in missing if a.replacement_key])
    fault = Q(reason__in=FAULTS)
    # A refused calculation does not keep a day's leftovers; a clearing that failed does.
    counts = fault | ~Q(slot_at__in=[a.slot.slot_at for a in missing if a.only_to_clear])
    found = refusals(selection.plant, selection.as_of, asked, counts if faults else counts & ~fault)
    refused: dict[Slot, datetime] = {}
    # A renewal that was refused can have taken the day's forecast away.
    for row, again in found.items():
        slot = Slot(row.target_date, row.slot_at)
        refused[slot] = max(again, refused.get(slot, again))
    return refused


def _work(selection: Selection, slots: tuple[Slot, ...]) -> list[SlotAssessment]:
    assessments = classify_slots(
        selection.plant, selection.facts, selection.capacity, slots, selection.as_of
    )
    return [assessment for assessment in assessments if not assessment.settled]


def _period_slots(period: Period) -> tuple[Slot, ...]:
    days = (period.last - period.first).days + 1
    return tuple(day_ahead_slot(period.first + offset * DAY) for offset in range(days))


def _estimated_days(selection: Selection, period: Period) -> set[date]:
    """The days with an estimate from any morning time."""
    return set(
        MethodIssue.objects.filter(
            plant=selection.plant,
            origin=MethodIssueOrigin.RETROSPECTIVE,
            target_date__range=(period.first, period.last),
        ).values_list("target_date", flat=True)
    )


def _default_days(selection: Selection, period: Period) -> tuple[date, date] | None:
    estimated = _estimated_days(selection, period)
    first = first_past_day()
    missing = [
        item.slot.target_date
        for item in _work(selection, _period_slots(period))
        if item.state != SlotState.ABSENT
        or (item.slot.target_date >= first and item.slot.target_date not in estimated)
    ]
    if not missing:
        return None
    last = max(missing)
    return max(min(missing), last - (MAX_UNITS - 1) * DAY), last


def selection_plant(region_id: int) -> Plant | None:
    return (
        Plant.objects.active()
        .filter(region_id=region_id)
        .select_related("region", "current_configuration")
        .first()
    )


def latest_inputs(
    plant: Plant, now: datetime, *, automatic: bool = False, retained_id: int | None = None
) -> tuple[PlantMethodFacts, PlantCapacity] | None:
    capacity = latest_capacity(plant.pk, as_of=now)
    facts = (
        automatic_retrospective_facts_queryset(now, retained_id=retained_id)
        .filter(plant=plant)
        .order_by("-revision")
        .first()
        if automatic
        else latest_facts(plant, now)
    )
    return (facts, capacity) if capacity is not None and facts is not None else None


def read_selection(plant: Plant | None, now: datetime) -> Selection | None:
    if plant is None or (inputs := latest_inputs(plant, now)) is None:
        return None
    facts, capacity = inputs
    return Selection(plant, facts, capacity, _period(plant, now, facts, capacity), now)


@dataclass(frozen=True)
class PlannedWork:
    facts: PlantMethodFacts
    capacity: PlantCapacity
    assessments: tuple[SlotAssessment, ...]


def missing_work(plant: Plant, now: datetime) -> PlannedWork | None:
    """The past days automatic work may add or renew now, newest first: those without a forecast,
    then those that another version forecast since the plant's first day of the present one."""
    if plant.region.tenant.is_internal or not method_served_at_approved_location(
        plant, plant.region
    ):
        return None
    selection = read_selection(plant, now)
    if selection is None or selection.period is None:
        return None
    facts, capacity = selection.facts, selection.capacity
    # A day calculated with withdrawn details is discarded without a refusal, so it would be
    # planned again for ever.
    if latest_inputs(plant, now, automatic=True) != (facts, capacity):
        return None
    if not (days := _days_to_calculate(selection, selection.period)) or not _weather_is_in(
        plant.region, now
    ):
        return None
    missing = [item for item in days if item.state == SlotState.ABSENT]
    if (
        missing
        and missing[-1].slot.target_date < past_start.FIRST_DAY_WITH_WEATHER
        and not archive_is_cut(plant.region, now)
    ):
        missing = [
            item for item in missing if item.slot.target_date >= past_start.FIRST_DAY_WITH_WEATHER
        ]
    if missing:
        if _production_is_arriving(selection, missing[0].slot.target_date):
            return None
        if work := _with_enough_production(selection, missing)[:MAX_UNITS]:
            return PlannedWork(facts, capacity, work)
    return edited_work(selection, tuple(_days_to_renew(plant, days)))


def edited_work(selection: Selection, estimates: tuple[SlotAssessment, ...]) -> PlannedWork | None:
    """Days that show a forecast to be calculated again now, on whatever record they have."""
    if not estimates or _production_is_arriving(selection, estimates[0].slot.target_date):
        return None
    return PlannedWork(selection.facts, selection.capacity, estimates[:MAX_UNITS])


def corrected_work(
    selection: Selection, estimates: tuple[SlotAssessment, ...]
) -> PlannedWork | None:
    """Estimates older than a person's correction that can be calculated again now."""
    if not estimates or _production_is_arriving(selection, estimates[0].slot.target_date):
        return None
    work = _with_enough_production(selection, estimates)[:MAX_UNITS]
    return PlannedWork(selection.facts, selection.capacity, work) if work else None


def _days_to_calculate(
    selection: Selection, period: Period, *, after_a_fault: bool = False
) -> list[SlotAssessment]:
    estimated = _estimated_days(selection, period)
    deleted = deleted_days([selection.plant.pk])[selection.plant.pk]
    first = _first_calculable_day(selection.facts, selection.capacity)
    days = [
        item
        for item in _work(selection, tuple(reversed(_period_slots(period))))
        if item.slot.target_date not in deleted
        and (
            item.state != SlotState.ABSENT
            or (item.slot.target_date >= first and item.slot.target_date not in estimated)
        )
    ]
    refused = _refused(selection, days, faults=not after_a_fault) if days else {}
    return [item for item in days if refused.get(item.slot, selection.as_of) <= selection.as_of]


def missing_days(selection: Selection) -> frozenset[date]:
    """The days without a forecast that a person can have calculated: all but those that the same
    records refused a short while ago. A fault is tried again."""
    if selection.period is None:
        return frozenset()
    return frozenset(
        item.slot.target_date
        for item in _days_to_calculate(selection, selection.period, after_a_fault=True)
        if item.state == SlotState.ABSENT
    )


def days_left_empty(selection: Selection, days: Collection[date]) -> dict[date, MethodIssueStatus]:
    """Of the days to renew, those that only lose their old forecast, and why."""
    facts, capacity = selection.facts, selection.capacity
    first = _first_calculable_day(facts, capacity)
    early = tuple(day_ahead_slot(day) for day in sorted(days) if day < first)
    if not early:
        return {}
    return {
        item.slot.target_date: reason
        for item in classify_slots(selection.plant, facts, capacity, early, selection.as_of)
        if (item.state == SlotState.ABSENT or item.by_an_earlier_method)
        and (
            reason := too_early(
                facts,
                capacity,
                item.slot.target_date,
                renewing=item.source_issue_id is not None,
            )
        )
    }


def _days_to_renew(plant: Plant, days: list[SlotAssessment]) -> list[SlotAssessment]:
    """Days before the first of the present version, and those of a version that was turned back
    from, wait for a platform administrator."""
    first = first_live_issue_day(plant)
    if first is None:
        return []
    of_later = set(
        MethodIssue.objects.replaceable()
        .filter(of_a_later_version(), plant=plant)
        .values_list("target_date", flat=True)
    )
    return [
        item
        for item in days
        if (item.state == SlotState.OTHER_VERSION or item.ending is not None)
        and item.slot.target_date not in of_later
        and item.slot.target_date >= first
    ]


def _weather_is_in(region: Region, now: datetime) -> bool:
    point = region_point(region)
    return weather_points(now, point=point).get(point, False)


def _production_is_arriving(selection: Selection, newest: date) -> bool:
    """Later market readings do not renew an estimate, so they have to come first."""
    plant = selection.plant
    if ProductionImportJob.objects.filter(
        Q(status__in=CONFIRMED_IMPORT_STATUSES)
        | Q(status__in=OPEN_IMPORT_STATUSES, confirmed_at__isnull=False),
        plant=plant,
    ).exists():
        return True
    configuration = plant.current_configuration
    connection = EpiasConnection.objects.filter(plant=plant, enabled=True).first()
    if configuration is None or connection is None:
        return False
    first = history_start(selection.facts.history_from, selection.capacity)
    last = newest - METER_LAG_DAYS * DAY
    return bool(
        expected_meter_delivery_days(connection, configuration, first, last, selection.as_of)
    )


def _with_enough_production(
    selection: Selection, days: Sequence[SlotAssessment]
) -> tuple[SlotAssessment, ...]:
    first = _first_day_with_production(selection, days[0].slot.target_date)
    if first is None:
        return ()
    return tuple(item for item in days if item.slot.target_date >= first)


def _first_day_with_production(selection: Selection, newest: date) -> date | None:
    """Counts the hours a calculation would read, oldest first, and stops at the last day needed."""
    zone = selection.plant.region.timezone
    now = selection.as_of
    configurations, evidence_id = meter_configuration_snapshot(selection.plant, now)
    first = history_start(selection.facts.history_from, selection.capacity)
    span = PRODUCTION_DAYS_NEEDED
    days: set[date] = set()
    while first < newest:
        end = min(first + span * DAY, newest)
        rows, _ = select_configuration_meter(
            configurations,
            local_day_bounds(first, zone)[0],
            local_day_bounds(end, zone)[0],
            now,
            evidence_id_cutoff=evidence_id,
            capacity=selection.capacity,
        )
        days.update(row.starts_at.astimezone(ZoneInfo(zone)).date() for row in rows)
        if len(days) >= PRODUCTION_DAYS_NEEDED:
            return sorted(days)[PRODUCTION_DAYS_NEEDED - 1] + DAY
        first, span = end, span * 2
    return None


@dataclass(frozen=True)
class SelectionPreview:
    to_calculate: int
    saved: int
    refused_before: int
    deleted_before: int
    # Days whose live forecast cannot be shown and leaves no place for a calculated one.
    stay_empty: int


def selection_preview(selection: Selection, first: date, last: date) -> SelectionPreview:
    assessments = classify_slots(
        selection.plant,
        selection.facts,
        selection.capacity,
        _requested_slots(selection.period, first, last, None),
        selection.as_of,
    )
    work = [item for item in assessments if not item.settled]
    saved = sum(item.settled and item.stands for item in assessments)
    refused = _refused(selection, work) if work else {}
    deleted = deleted_days([selection.plant.pk])[selection.plant.pk]
    return SelectionPreview(
        len(work),
        saved,
        sum(slot.target_date not in deleted for slot in refused),
        sum(item.slot.target_date in deleted for item in work),
        stay_empty=len(assessments) - len(work) - saved,
    )


class ProgressCounts(TypedDict):
    total: int
    computed: int
    replaced: int
    already_there: int
    not_computed_count: int
    saved_at_start: int
    deletion: str | None


def _requests(region_id: int) -> QuerySet[RetrospectiveRequest]:
    return RetrospectiveRequest.objects.filter(
        plant__in=Plant.objects.active().filter(region_id=region_id)
    ).order_by("-created_at", "-pk")


_OPENED = "opened_past_forecast"


def prioritize_opened_day(tenant_id: int, plant_id: int, day: date, now: datetime) -> None:
    # A visit can precede the arrival of the weather and hence the automatic request.
    parent = (
        MethodIssue.objects.filter(
            plant_id=plant_id,
            plant__region__tenant_id=tenant_id,
            target_date=day,
            origin=MethodIssueOrigin.RETROSPECTIVE,
            inputs__has_key="weather_until",
        )
        .exclude(diagnostics__has_key="intraday")
        .order_by("-issued_at")
        .values_list("pk", flat=True)
        .first()
    )
    if parent is not None:
        ServiceCursor.objects.update_or_create(
            scope=_OPENED,
            workspace_id=tenant_id,
            defaults={"last_item_id": parent, "updated_at": now},
        )


def due_units(now: datetime) -> QuerySet[RetrospectiveUnit]:
    if past_days_rest(now):
        return RetrospectiveUnit.objects.none()
    return (
        RetrospectiveUnit.objects.filter(
            active_plant("request__plant__"),
            Q(status__in=(UnitStatus.PENDING, UnitStatus.RETRY), available_at__lte=now)
            | claimable(UnitStatus.RUNNING, now),
            request__status=RequestStatus.OPEN,
            request__plant__region__status=RegionStatus.APPROVED,
        )
        .alias(
            opened=Exists(
                ServiceCursor.objects.filter(
                    scope=_OPENED,
                    workspace_id=OuterRef("request__plant__region__tenant_id"),
                    last_item_id=OuterRef("replaces_issue_id"),
                )
            )
        )
        .order_by("request__created_at", "request_id", "-opened", "-target_date", "-slot_at", "pk")
    )


def _with_counts(
    requests: QuerySet[RetrospectiveRequest],
) -> QuerySet[WithAnnotations[RetrospectiveRequest, ProgressCounts]]:
    return requests.select_related("actor", "plant__region").annotate(
        total=Count("units"),
        replaced=Count("units", filter=Q(units__outcome=UnitOutcome.REPLACED)),
        computed=Count("units", filter=Q(units__outcome=UnitOutcome.COMPUTED)),
        already_there=Count("units", filter=Q(units__outcome=UnitOutcome.ALREADY_THERE)),
        not_computed_count=Count("units", filter=Q(units__outcome=UnitOutcome.NOT_COMPUTED)),
        saved_at_start=Count(
            "units",
            filter=Q(units__outcome=UnitOutcome.ALREADY_THERE, units__finished_at=F("created_at")),
        ),
        deletion=Min("units__reason", filter=Q(units__reason__in=DELETIONS)),
    )


def _progress(request: WithAnnotations[RetrospectiveRequest, ProgressCounts]) -> RequestProgress:
    return RequestProgress(
        request.pk,
        request.origin,
        request.actor.username if request.actor is not None else None,
        request.first_day,
        request.last_day,
        request.created_at,
        request.status,
        request.finished_at,
        request.total,
        request.computed,
        request.replaced,
        request.already_there,
        request.not_computed_count,
        request.saved_at_start,
        request.deletion,
    )


def _clocks(request_ids: list[int], zone: ZoneInfo) -> dict[int, tuple[str, ...]]:
    rows = (
        RetrospectiveUnit.objects.filter(request_id__in=request_ids)
        .annotate(
            hour=ExtractHour("slot_at", tzinfo=zone), minute=ExtractMinute("slot_at", tzinfo=zone)
        )
        .values("request_id", "hour", "minute")
        .annotate(unit_count=Count("pk"))
        .order_by("request_id", "hour", "minute")
        .values_list("request_id", "hour", "minute")
    )
    clocks: defaultdict[int, list[str]] = defaultdict(list)
    for request_id, hour, minute in rows:
        clocks[request_id].append(f"{hour:02}:{minute:02}")
    return {request_id: tuple(values) for request_id, values in clocks.items()}


def retrospective_page(
    region_id: int, now: datetime, *, shown: int | None = None
) -> RetrospectivePage | None:
    plant = selection_plant(region_id)
    if plant is None:
        return None
    selection = read_selection(plant, now)
    requests = _requests(region_id)
    open_id = requests.filter(status=RequestStatus.OPEN).values_list("pk", flat=True).first()
    other = requests.exclude(pk=shown) if shown is not None else requests
    recent = list(_with_counts(other.filter(pk__in=other.values("pk")[:10])))
    clocks = _clocks([request.pk for request in recent], ZoneInfo(plant.region.timezone))
    return RetrospectivePage(
        selection,
        (
            _default_days(selection, selection.period)
            if selection is not None and selection.period is not None and open_id is None
            else None
        ),
        open_id,
        tuple(
            CalculationSummary(_progress(request), clocks.get(request.pk, ())) for request in recent
        ),
    )


def _selected_request(
    region_id: int, request_id: int | None
) -> WithAnnotations[RetrospectiveRequest, ProgressCounts] | None:
    requests = _requests(region_id)
    if request_id is None:
        preferred = requests.order_by(
            Case(When(status=RequestStatus.OPEN, then=0), default=1), "-created_at", "-pk"
        )
        requests = requests.filter(pk__in=preferred.values("pk")[:1])
    else:
        requests = requests.filter(pk=request_id)
    return _with_counts(requests).first()

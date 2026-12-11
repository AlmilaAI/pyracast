import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Literal, TypedDict, cast

from django.db.models import Count, Exists, OuterRef, Q, QuerySet, Subquery
from dramatiq import Actor

from pyracast.background.deadlines import PUBLISH_BATCH
from pyracast.background.failures import (
    BACK_OFF,
    Deferrals,
    ItemsFailedError,
    PhaseOutcome,
    isolate,
    publish_after,
)
from pyracast.background.lease import claimable, holding
from pyracast.forecast_method.contract import Member
from pyracast.forecasts.jobs.ready import slot_bound_jobs
from pyracast.hosted_weather.models import OPEN_WEATHER_HISTORY_STATUSES, WeatherHistoryLoad
from pyracast.hosted_weather.points import coordinate_decimal_sql
from pyracast.plants.capacity import Row, plant_capacity, with_latest_capacity
from pyracast.plants.issued_forecasts import issue_at_current_location
from pyracast.plants.layout import (
    LAYOUT_REFUSALS,
    layout_filters,
    layout_refusal,
    with_latest_capacity_id,
)
from pyracast.plants.models import (
    METHOD_SERIES,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    PlantConfiguration,
    PlantMethodFacts,
    active_plant,
)
from pyracast.regions.models import RegionStatus, approved_at_current_revision
from pyracast.update_clock import (
    MORNING_UTC,
    QUALIFIED_ZONES,
    catch_up_checks,
    morning_of,
    window_checks,
)

from .assemble import slot_day
from .fetching import LATE, RunOutcome
from .gate import gate_run
from .models import MethodCheck, MethodSlotJob, SlotPhase, SlotStatus
from .slots import WAITING, claimable_slots, issuable, morning_to_open

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations

logger = logging.getLogger(__name__)
DEFERRED = Deferrals(BACK_OFF)
TOMORROW_DUE_AFTER = timedelta(minutes=20)
LATE_MORNINGS_DAYS = 14
LATE_MORNINGS_MINIMUM = 3


def _schedule(facts: PlantMethodFacts, now: datetime) -> None:
    plant = facts.plant
    reference = morning_to_open(facts, now)
    if reference is None:
        return
    MethodSlotJob.objects.filter(
        plant=plant, slot_at__lt=reference, slot_at__time=MORNING_UTC.replace(tzinfo=None)
    ).filter(Q(status__in=WAITING) | claimable(SlotStatus.RUNNING, now)).update(
        status=SlotStatus.STALE,
        last_error="superseded",
        finished_at=now,
        lease_token=None,
        lease_expires_at=None,
        check_retry=None,
    )
    MethodSlotJob.objects.get_or_create(
        plant=plant, slot_at=reference, defaults={"available_at": window_checks(reference)[0]}
    )


def _schedule_enrolled(now: datetime) -> None:
    opened = MethodSlotJob.objects.filter(plant_id=OuterRef("plant_id"), slot_at=morning_of(now))
    enrolled = (
        PlantMethodFacts.objects.filter(active_plant("plant__"), ~Exists(opened))
        .exclude(plant_id__in=DEFERRED.active(now))
        .select_related("plant__region")
        .order_by("plant_id", "recorded_at", "pk")
        .distinct("plant_id")
    )
    isolate(
        enrolled.iterator(),
        partial(_schedule, now=now),
        logger=logger,
        event="method_plant_failed",
        name=lambda facts: str(facts.plant_id),
        back_off=lambda facts: DEFERRED.defer(facts.plant_id, now),
    )


def awaiting_method_issue(now: datetime) -> Q:
    reference = morning_of(now)
    if now >= catch_up_checks(reference)[0]:
        return Q(pk__in=[])
    last = window_checks(reference)[-1]
    unfinished = MethodSlotJob.objects.filter(
        issuable(),
        Q(status=SlotStatus.PENDING)
        | Q(status=SlotStatus.RETRY, available_at__lte=last)
        | holding(SlotStatus.RUNNING, now),
        plant__region_id=OuterRef("binding__region_id"),
        plant__region__approved_binding_id=OuterRef("binding_id"),
        slot_at=reference,
        phase=SlotPhase.WINDOW,
    )
    return slot_bound_jobs() & Q(Exists(unfinished), scheduled_for__range=(reference, last))


def missing_tomorrow_reference(now: datetime) -> datetime:
    return morning_of(now - TOMORROW_DUE_AFTER)


def _ever_issued_live_paid(now: datetime) -> QuerySet[MethodIssue]:
    return MethodIssue.objects.filter(
        issue_at_current_location(),
        plant_id=OuterRef("pk"),
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        version__in=METHOD_SERIES,
        mode="paid",
        issued_at__lte=now,
    )


def regions_missing_tomorrow(now: datetime) -> QuerySet[Plant, int]:
    reference = missing_tomorrow_reference(now)
    enrolled = PlantMethodFacts.objects.filter(plant_id=OuterRef("pk"), recorded_at__lte=reference)
    ever_issued = _ever_issued_live_paid(now)
    saved = ever_issued.filter(reference_at__gte=reference)
    missing = Q()
    for zone in QUALIFIED_ZONES:
        day = slot_day(reference, zone) + timedelta(days=1)
        missing |= Q(~Exists(saved.filter(target_date=day)), region__timezone=zone)
    filters = layout_filters()
    return (
        with_latest_capacity_id(Plant.objects.active())
        .filter(
            approved_at_current_revision("region__"),
            Exists(enrolled),
            Exists(ever_issued),
            missing,
            filters.computable,
            region__approved_at__lte=reference,
        )
        .values_list("region_id", flat=True)
    )


def not_forecast_yet_region_ids(now: datetime) -> QuerySet[Plant, int]:
    open_history = WeatherHistoryLoad.objects.filter(
        plant_id=OuterRef("pk"),
        region_revision=OuterRef("region__revision"),
        status__in=OPEN_WEATHER_HISTORY_STATUSES,
    )
    ever_issued = _ever_issued_live_paid(now)
    latest_facts = (
        PlantMethodFacts.objects.filter(plant_id=OuterRef("pk"), recorded_at__lte=now)
        .order_by("-revision")
        .annotate(
            lat_d=coordinate_decimal_sql("latitude"),
            lon_d=coordinate_decimal_sql("longitude"),
        )
    )
    filters = layout_filters()
    facts_in_cell = Q(
        latest_facts_lat=coordinate_decimal_sql("region__latitude"),
        latest_facts_lon=coordinate_decimal_sql("region__longitude"),
    )
    warming_up = filters.computable & ~Exists(ever_issued) & (Exists(open_history) | facts_in_cell)
    return (
        with_latest_capacity_id(Plant.objects.active())
        .alias(
            latest_facts_lat=Subquery(latest_facts.values("lat_d")[:1]),
            latest_facts_lon=Subquery(latest_facts.values("lon_d")[:1]),
        )
        .filter(region__status=RegionStatus.APPROVED)
        .filter(filters.refusal | warming_up)
        .values_list("region_id", flat=True)
    )


@dataclass(frozen=True)
class NotForecastYet:
    kind: Literal["layout_refusal", "weather_history", "gathering_history"]
    rows: tuple[Row, ...]
    measurement_basis: str


class _NotForecastYetAnnotations(TypedDict):
    has_open_history: bool


def not_forecast_yet_plants(now: datetime) -> dict[int, NotForecastYet]:
    open_history = WeatherHistoryLoad.objects.filter(
        plant_id=OuterRef("pk"),
        region_revision=OuterRef("region__revision"),
        status__in=OPEN_WEATHER_HISTORY_STATUSES,
    )
    plants = cast(
        "QuerySet[WithAnnotations[Plant, _NotForecastYetAnnotations]]",
        with_latest_capacity(
            Plant.objects.filter(region_id__in=not_forecast_yet_region_ids(now))
            .select_related("current_configuration")
            .annotate(has_open_history=Exists(open_history))
            .order_by("pk")
        ),
    )
    result: dict[int, NotForecastYet] = {}
    for plant in plants:
        configuration = cast(PlantConfiguration, plant.current_configuration)
        _, rows = plant_capacity(plant)
        kind: Literal["layout_refusal", "weather_history", "gathering_history"]
        if layout_refusal(rows, configuration.measurement_basis) in LAYOUT_REFUSALS:
            kind = "layout_refusal"
        elif plant.has_open_history:
            kind = "weather_history"
        else:
            kind = "gathering_history"
        result[plant.region_id] = NotForecastYet(kind, rows, configuration.measurement_basis)
    return result


class LateMorningCount(TypedDict):
    job__plant__region_id: int
    mornings: int


def _watched_checks(now: datetime) -> QuerySet[MethodCheck]:
    enrolled = PlantMethodFacts.objects.filter(
        plant_id=OuterRef("job__plant_id"), recorded_at__lte=now
    )
    return MethodCheck.objects.filter(
        active_plant("job__plant__"),
        approved_at_current_revision("job__plant__region__"),
        Exists(enrolled),
        job__plant__region__timezone__in=QUALIFIED_ZONES,
        finished_at__lte=now,
    )


def late_morning_counts(now: datetime) -> QuerySet[MethodCheck, LateMorningCount]:
    reference = morning_of(now)
    recent = tuple(reference - timedelta(days=day) for day in range(LATE_MORNINGS_DAYS))
    return (
        _watched_checks(now)
        .filter(job__slot_at__in=recent)
        .exclude(late_days=[])
        .order_by()
        .values("job__plant__region_id")
        .annotate(mornings=Count("job__slot_at", distinct=True))
        .filter(mornings__gte=LATE_MORNINGS_MINIMUM)
    )


@dataclass(frozen=True)
class LateMornings:
    count: int
    members: tuple[Member, ...]


def late_mornings(now: datetime) -> dict[int, LateMornings]:
    counts = {row["job__plant__region_id"]: row["mornings"] for row in late_morning_counts(now)}
    reference = morning_of(now)
    recent = tuple(reference - timedelta(days=day) for day in range(LATE_MORNINGS_DAYS))
    checks = (
        _watched_checks(now)
        .filter(job__slot_at__in=recent, job__plant__region_id__in=counts)
        .exclude(late_days=[])
        .values_list("job__plant__region_id", "issued")
    )
    members: dict[int, set[str]] = {region: set() for region in counts}
    for region, issued in checks:
        for row in issued:
            members[region].update(
                member for member, reason in row.get("fallbacks", {}).items() if reason in LATE
            )
    return {
        region: LateMornings(count, tuple(member for member in Member if member in members[region]))
        for region, count in counts.items()
    }


def unreadable_weather(now: datetime) -> QuerySet[MethodCheck]:
    reference = morning_of(now)
    if window_checks(reference)[-1] > now:
        reference -= timedelta(days=1)
    readable = (
        RunOutcome.COMPLETE,
        RunOutcome.HELD,
        RunOutcome.PARTIAL,
        RunOutcome.PERMANENT_GAP,
        RunOutcome.EMPTY,
    )
    flags = {}
    for member in Member:
        run = gate_run(member, reference).isoformat()
        identity = {"member": member.value, "run": run}
        recovered = Q()
        for outcome in readable:
            recovered |= Q(runs__contains=[{**identity, "outcome": outcome.value}])
        later = MethodCheck.objects.filter(
            recovered,
            job_id=OuterRef("job_id"),
            check_at__gt=OuterRef("check_at"),
            finished_at__lte=now,
        )
        invalid = MethodCheck.objects.filter(
            job_id=OuterRef("job_id"),
            runs__contains=[{**identity, "outcome": RunOutcome.INVALID.value}],
            finished_at__lte=now,
        ).filter(~Exists(later))
        flags[f"unreadable_{member.value}"] = Exists(invalid)
    selected = Q()
    for name in flags:
        selected |= Q(**{name: True})
    return (
        _watched_checks(now)
        .filter(job__slot_at=reference, check_at=window_checks(reference)[-1])
        .annotate(**flags)
        .filter(selected)
    )


def pending_method_job_ids(now: datetime) -> list[int]:
    outside_update_zone = (
        Q(status__in=WAITING)
        & ~Q(plant__region__timezone__in=QUALIFIED_ZONES)
        & ~Q(plant__region__status=RegionStatus.SUSPENDED)
    )
    changed_region = active_plant("plant__") & (
        Q(plant__region__status=RegionStatus.PENDING) | outside_update_zone
    )
    return list(
        claimable_slots(now)
        .filter(issuable() | changed_region)
        .order_by("available_at", "pk")
        .values_list("pk", flat=True)[:PUBLISH_BATCH]
    )


def dispatch_method_issues(actor: Actor[[int], None], now: datetime) -> PhaseOutcome:
    try:
        published = publish_after(
            partial(_schedule_enrolled, now),
            partial(pending_method_job_ids, now),
            actor,
            logger=logger,
            phase="method",
        )
    except ItemsFailedError as error:
        return PhaseOutcome(error.published, f"method_plants_failed:{error.count}")
    return PhaseOutcome(published)

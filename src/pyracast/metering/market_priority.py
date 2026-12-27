from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from django.db.models import Case, Exists, F, Q, QuerySet, Value, When
from django.db.models.functions import JSONObject, TruncDate

from pyracast.accounts.fairness import advance_turn, band, rotation
from pyracast.background.deadlines import ACTORS, DISPATCH_RESERVATION
from pyracast.background.lease import claimable
from pyracast.epias import TIMEZONE, kgup_day_bounds
from pyracast.metering import period_store
from pyracast.metering.collection_models import Coverage
from pyracast.metering.directory_models import DirectoryRefresh, DirectoryRefreshStatus
from pyracast.metering.market_calendar import (
    HORIZON_DAYS,
    PLAN_DEADLINE,
    PRICE_HOURS,
    newest_balancing_day,
    newest_priced_day,
    prior_day,
)
from pyracast.metering.meter_periods import settlement_connections
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasJobStatus,
    EpiasSourceKind,
    MarketAccount,
    MarketPrice,
    MarketPriceFeed,
    MeterRequirement,
    MeterSubscription,
    OfficialRequest,
    OfficialScheduleDiscoveryError,
    OfficialScheduleJob,
    OfficialSubscription,
    PriceSeries,
    ScheduleDiscoveryJob,
    SystemDirection,
)
from pyracast.metering.requirements import checks_yesterday
from pyracast.plants.models import active_plant
from pyracast.plants.morning_work import method_work_due
from pyracast.regions.customer_order import CustomerRank, plant_rank, rank_by
from pyracast.regions.models import Region, approved_at_current_revision
from pyracast.update_clock import update_windows

FIRST_PLAN_TIME = time(0, 5)
METER = "acquire_meter_period"
PLAN = "collect_first_kgup"
PUBLICATION = "collect_official_publication"
DISCOVERY = "discover_first_kgup"
DIRECTORY = "refresh_market_directory"
PRICE = "collect_market_price"
type ExtraLiveDue = Callable[[datetime, datetime], bool]
CONSOLE = "manual_plan"
DISCOVERY_PRIORITY = 2
UNMATCHED_DISCOVERY_PRIORITY = 7
HISTORY = 4


@dataclass(frozen=True, slots=True)
class Candidate:
    kind: str
    work_id: int
    priority: int
    due_at: datetime

    internal: bool = False
    turn: tuple[int, ...] = ()
    # A shared publication is collected by the plans that need it, so it never goes before one.
    rank: int = CustomerRank.SILENT


PATHS = {
    PLAN: "mapping__plant",
    DISCOVERY: "connection_revision__connection__plant",
}
JOBS: dict[str, QuerySet[Any]] = {
    METER: MeterRequirement.objects.all(),
    PLAN: OfficialScheduleJob.objects.all(),
    PUBLICATION: OfficialRequest.objects.all(),
    DISCOVERY: ScheduleDiscoveryJob.objects.all(),
    PRICE: MarketPriceFeed.objects.all(),
}


def urgent_rank(
    job: Candidate, now: datetime
) -> tuple[datetime, bool, int, bool, tuple[int, ...], datetime, bool]:
    horizon = now + timedelta(minutes=30)
    return (
        min(job.due_at, horizon),
        job.due_at > horizon,
        job.rank,
        not job.turn,
        job.turn,
        job.due_at,
        job.kind != PLAN,
    )


def candidate_outranks(
    job: Candidate, ahead: Candidate, now: datetime, *, continuation: bool = False
) -> bool:
    if job.internal != ahead.internal:
        return not job.internal
    if job.priority != ahead.priority:
        return job.priority < ahead.priority
    if job.priority == 0:
        horizon = now + timedelta(minutes=30)
        if continuation:
            return (min(job.due_at, horizon), job.due_at > horizon, job.kind != PLAN) <= (
                min(ahead.due_at, horizon),
                ahead.due_at > horizon,
                ahead.kind != PLAN,
            )
        if (
            job.kind == ahead.kind
            and job.kind in {PLAN, PUBLICATION}
            and job.turn == ahead.turn
            and job.due_at > horizon
            and ahead.due_at > horizon
        ):
            return job.due_at >= ahead.due_at
        return urgent_rank(job, now) <= urgent_rank(ahead, now)
    if job.priority == 1:
        return continuation or job.rank <= ahead.rank
    return True


def market_scope(tier: int, internal: bool) -> str:
    return band(f"market:t{tier}", internal)


def mark_market_served(kind: str, pk: int, tier: int, now: datetime) -> None:
    path = PATHS[kind]
    workspace = path + "__region__tenant"
    tenant, plant, internal = (
        JOBS[kind]
        .values_list(workspace + "_id", path + "_id", workspace + "__is_internal")
        .get(pk=pk)
    )
    advance_turn(
        market_scope(tier, internal),
        workspace_id=tenant,
        item_id=plant,
        is_internal=internal,
        now=now,
    )


def history_paused(now: datetime) -> bool:
    return MarketAccount.objects.filter(pk=1, history_paused_until__gt=now).exists()


def history_allowed(now: datetime, extra_live_due: ExtraLiveDue | None = None) -> bool:
    duration = ACTORS[METER].longest_run
    return (
        not update_windows(now, duration)
        and not method_work_due(now, now + duration)
        and (extra_live_due is None or not extra_live_due(now, now + duration))
        and not history_paused(now)
    )


def meters_of(regions: QuerySet[Region]) -> QuerySet[Any, Any]:
    return MeterSubscription.objects.filter(
        active=True, plant__region__in=regions.values("pk")
    ).values("collection_id")


def meter_feed_rank(feed: str) -> Case:
    """The best rank among the plants that read this meter; `feed` is the lookup path to it."""
    return rank_by(feed, meters_of)


def plan_units_of(regions: QuerySet[Region]) -> QuerySet[Any, Any]:
    return OfficialSubscription.objects.filter(
        active=True, mapping__plant__region__in=regions.values("pk")
    ).values("resource_id")


def daily_meter() -> Q:
    return Q(
        period__collection__source_kind=EpiasSourceKind.REALTIME_GENERATION,
        period__period_start=TruncDate("scheduled_for", tzinfo=TIMEZONE) - timedelta(days=1),
        retry_until__isnull=False,
    )


def meter_priority(job: MeterRequirement) -> int:
    if job.retry_until is None:
        return 5 if job.background else 1
    return 0 if checks_yesterday(job) else 1


def _first_meter(jobs: QuerySet[MeterRequirement], priority: int, field: str) -> Candidate | None:
    row = (
        jobs.annotate(rank=meter_feed_rank("period__collection"))
        .order_by("rank", field, "available_at", "pk")
        .values_list("pk", field, "rank")
        .first()
    )
    return Candidate(METER, row[0], priority, row[1], rank=row[2]) if row else None


def due(now: datetime, *, reserved_id: int | None = None) -> Q:
    return (
        (Q(status=EpiasJobStatus.PENDING) | claimable(EpiasJobStatus.RUNNING, now))
        & (
            Q(dispatched_at__isnull=True)
            | Q(dispatched_at__lte=now - DISPATCH_RESERVATION)
            | Q(pk=reserved_id)
        )
        & provider_pause_ended(now)
        & Q(available_at__lte=now)
    )


def provider_pause_ended(now: datetime) -> Q:
    return Q(provider_pause_until__isnull=True) | Q(provider_pause_until__lte=now)


def delivery_days_open(now: datetime) -> Q:
    local_now = now.astimezone(TIMEZONE)
    latest = local_now.date()
    if local_now.time() < FIRST_PLAN_TIME:
        latest -= timedelta(days=1)
    return Q(target_date__lte=latest)


def open_meter_jobs(now: datetime) -> QuerySet[EpiasCollectionJob]:
    return EpiasCollectionJob.objects.filter(
        Q(status=EpiasJobStatus.PENDING) | claimable(EpiasJobStatus.RUNNING, now)
    )


def matching_meter_identity() -> Q:
    return Q(
        connection__enabled=True,
        connection_revision=F("connection__revision"),
        provider_plant__contains=JSONObject(
            eic=F("connection__eic"),
            id=Case(
                When(
                    source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
                    then=F("connection__settlement_plant_id"),
                ),
                default=F("connection__provider_plant_id"),
            ),
        ),
        configuration_id=F("plant__current_configuration_id"),
        configuration__region_id=F("plant__region_id"),
        configuration__region_revision=F("plant__region__revision"),
    ) & (
        ~Q(source_kind=EpiasSourceKind.SETTLEMENT_INJECTION)
        | Q(connection_id__in=settlement_connections().values("pk"))
    )


def eligible_meter_jobs() -> QuerySet[EpiasCollectionJob]:
    return EpiasCollectionJob.objects.filter(
        matching_meter_identity(),
        active_plant("plant__"),
        approved_at_current_revision("plant__region__"),
    )


def due_requirements(now: datetime) -> QuerySet[MeterRequirement]:
    if period_store.store is None:
        return MeterRequirement.objects.none()
    return MeterRequirement.objects.filter(
        Q(retry_until__isnull=True) | Q(retry_until__gt=now),
        provider_pause_ended(now),
        status="pending",
        period__collection__status="active",
        available_at__lte=now,
    )


def due_directory_refreshes(now: datetime) -> QuerySet[DirectoryRefresh]:
    return DirectoryRefresh.objects.filter(
        Q(status=DirectoryRefreshStatus.PENDING) | claimable(DirectoryRefreshStatus.RUNNING, now),
        available_at__lte=now,
    )


def connected_plants() -> QuerySet[EpiasConnection]:
    return EpiasConnection.objects.filter(active_plant("plant__"), enabled=True)


def watched_price_feeds() -> QuerySet[MarketPriceFeed]:
    return MarketPriceFeed.objects.filter(Exists(connected_plants()))


def price_hours_open(now: datetime) -> bool:
    opens, closes = PRICE_HOURS
    return opens <= now.astimezone(TIMEZONE).time() < closes


def due_price_feeds(now: datetime) -> QuerySet[MarketPriceFeed]:
    if not price_hours_open(now):
        return MarketPriceFeed.objects.none()
    return watched_price_feeds().filter(available_at__lte=now)


def _price_candidate(feed: MarketPriceFeed, now: datetime) -> Candidate:
    if feed.series == PriceSeries.SYSTEM_MARGINAL:
        newest = kgup_day_bounds(newest_balancing_day(now))[0]
        if SystemDirection.objects.filter(starts_at=newest).exists():
            return Candidate(PRICE, feed.pk, 6, feed.available_at)
        # Daily SMF sits at the lowest rank that still precedes background readings.
        return Candidate(PRICE, feed.pk, HISTORY, feed.available_at)
    newest = kgup_day_bounds(newest_priced_day(now))[0]
    if MarketPrice.objects.filter(series=feed.series, starts_at=newest).exists():
        return Candidate(PRICE, feed.pk, 6, feed.available_at)
    local = now.astimezone(TIMEZONE)
    until = PLAN_DEADLINE if local.time() < PLAN_DEADLINE else PRICE_HOURS[1]
    return Candidate(PRICE, feed.pk, 0, datetime.combine(local.date(), until, TIMEZONE))


def _first_price(now: datetime, skipped: list[int]) -> Candidate | None:
    feeds = due_price_feeds(now).exclude(pk__in=skipped).order_by("available_at", "pk")
    return min(
        (_price_candidate(feed, now) for feed in feeds),
        key=lambda candidate: (candidate.priority, candidate.due_at),
        default=None,
    )


def _discovery_priority() -> Case:
    return Case(
        When(
            last_error=OfficialScheduleDiscoveryError.UNMATCHED, then=UNMATCHED_DISCOVERY_PRIORITY
        ),
        default=Value(DISCOVERY_PRIORITY),
    )


def _candidate(
    rows: QuerySet[Any], kind: str, tier: int, internal: bool, now: datetime
) -> Candidate | None:
    path = PATHS[kind]
    tenant = path + "__region__tenant"
    plant = path + "_id"
    turns = rotation(market_scope(tier, internal), tenant + "_id", plant)
    priority = _discovery_priority() if kind == DISCOVERY else Value(tier)
    rows = rows.filter(**{tenant + "__is_internal": internal}).annotate(
        **turns, rank=plant_rank(path), priority=priority
    )
    order = ["workspace_wrap", tenant + "_id", "plant_wrap", plant]
    field = "available_at"
    if tier == 0:
        field = "retry_until"
        rows = rows.alias(
            closing=Case(When(retry_until__lte=now + timedelta(minutes=30), then="retry_until"))
        )
        rows = rows.order_by(
            F("closing").asc(nulls_last=True),
            "rank",
            *order,
            "-retry_until" if kind == PLAN else "retry_until",
            "available_at",
            "pk",
        )
    else:
        rows = rows.order_by("priority", "rank", *order, field, "pk")
    row = rows.values_list("pk", field, "rank", "priority", *order).first()
    if row is None:
        return None
    return Candidate(kind, row[0], row[3], row[1], internal, tuple(row[4:]), row[2])


def _daily_publication(public: QuerySet[OfficialRequest], now: datetime) -> Candidate | None:
    closing = now + timedelta(minutes=30)
    row = (
        public.filter(purpose="daily", retry_until__gt=now)
        .alias(closing_at=Case(When(retry_until__lte=closing, then="retry_until")))
        .order_by(F("closing_at").asc(nulls_last=True), "-retry_until", "available_at", "pk")
        .values_list("pk", "retry_until")
        .first()
    )
    return Candidate(PUBLICATION, row[0], 0, row[1]) if row and row[1] else None


def _publication_candidate(work_id: int, now: datetime) -> Candidate:
    row = OfficialRequest.objects.filter(pk=work_id).first()
    if row is None:
        return Candidate(PUBLICATION, work_id, 5, now)
    if row.purpose == "daily" and row.retry_until and row.retry_until > now:
        return Candidate(PUBLICATION, work_id, 0, row.retry_until)
    return Candidate(
        PUBLICATION,
        work_id,
        {"catalogue": 2, "recheck": 3}.get(row.purpose, 4),
        row.available_at,
    )


def _plan_candidate(work_id: int, now: datetime) -> Candidate:
    info = (
        OfficialScheduleJob.objects.filter(pk=work_id)
        .values_list(
            "retry_until",
            "recheck_requested_at",
            "available_at",
            "mapping__plant__region__tenant__is_internal",
        )
        .first()
    )
    if info is None:
        return Candidate(PLAN, work_id, 4, now)
    retry_until, recheck_at, available_at, internal = info
    if retry_until and retry_until > now:
        return _candidate(
            OfficialScheduleJob.objects.filter(pk=work_id), PLAN, 0, internal, now
        ) or Candidate(PLAN, work_id, 0, retry_until, internal)
    return Candidate(PLAN, work_id, 3 if recheck_at is not None else 4, available_at, internal)


def _meter_candidate(work_id: int, now: datetime) -> Candidate:
    meter = (
        MeterRequirement.objects.annotate(rank=meter_feed_rank("period__collection"))
        .filter(pk=work_id)
        .first()
    )
    if meter is None:
        return Candidate(METER, work_id, 5, now)
    priority = meter_priority(meter)
    due_at = meter.retry_until if priority == 0 and meter.retry_until else meter.available_at
    return Candidate(METER, work_id, priority, due_at, rank=meter.rank)


def candidate_for(kind: str, work_id: int, now: datetime) -> Candidate:
    if kind == PUBLICATION:
        return _publication_candidate(work_id, now)
    if kind == PLAN:
        return _plan_candidate(work_id, now)
    if kind == METER:
        return _meter_candidate(work_id, now)
    if kind == PRICE:
        return _price_candidate(MarketPriceFeed.objects.get(pk=work_id), now)
    if kind == DISCOVERY:
        priority, internal = ScheduleDiscoveryJob.objects.filter(pk=work_id).annotate(
            priority=_discovery_priority()
        ).values_list(
            "priority", "connection_revision__connection__plant__region__tenant__is_internal"
        ).first() or (DISCOVERY_PRIORITY, False)
        return Candidate(kind, work_id, priority, now, internal)
    return Candidate(kind, work_id, 3, now)


def _joined(months: Iterable[tuple[date, date]]) -> list[tuple[date, date]]:
    spans: list[tuple[date, date]] = []
    for first, last in sorted(months):
        if spans and first == spans[-1][1] + timedelta(days=1):
            spans[-1] = (spans[-1][0], last)
        else:
            spans.append((first, last))
    return spans


def covered_by_settlement(now: datetime) -> Q:
    """Readings of real-time days that every plant on the feed holds in a complete settled month.

    Settlement outranks real-time output hour by hour, so no forecast, past day or screen waits for
    them. The feed's month alone is not enough: a plant can refuse it, or not have its copy yet."""
    floor = prior_day(now.astimezone(TIMEZONE).date(), 2 * HORIZON_DAYS)
    months: defaultdict[tuple[int, int], set[tuple[date, date]]] = defaultdict(set)
    for connection, meter_period, first, last in EpiasCollectionJob.objects.filter(
        status=EpiasJobStatus.SUCCEEDED,
        subscription__active=True,
        subscription__source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
        subscription__collection__meterperiod__coverage_state=Coverage.COMPLETE,
        subscription__collection__meterperiod__period_start=F("target_date"),
        subscription__collection__meterperiod__period_end=F("period_end_day"),
        period_end_day__gte=floor,
    ).values_list(
        "connection_id",
        "subscription__meter_period_start",
        "target_date",
        "subscription__collection__meterperiod__period_end",
    ):
        months[connection, meter_period].add((first, last))
    held: dict[int, set[tuple[date, date]]] = {}
    for feed, connection, meter_period in MeterSubscription.objects.filter(
        active=True, source_kind=EpiasSourceKind.REALTIME_GENERATION
    ).values_list("collection_id", "connection_id", "meter_period_start"):
        own = months.get((connection, meter_period), set())
        held[feed] = held.get(feed, own) & own
    feeds: defaultdict[frozenset[tuple[date, date]], list[int]] = defaultdict(list)
    for feed, shared in held.items():
        feeds[frozenset(shared)].append(feed)
    # Matches nothing and, unlike an empty list, still stands in a CASE of the ORDER BY.
    covered = Q(period=None)
    for common, ids in feeds.items():
        # Joined, as one term for each month makes this filter several times as slow.
        for span in _joined(common):
            covered |= Q(period__collection_id__in=ids, period__period_start__range=span)
    return covered


def _needed_readings_wait(now: datetime, rank: int) -> bool:
    """Whether a past reading is due that a plant of this rank or a better one still needs."""
    waiting = due_requirements(now).filter(~covered_by_settlement(now), background=True)
    if rank < CustomerRank.SILENT:
        ranked = waiting.alias(rank=meter_feed_rank("period__collection"))
        waiting = ranked.filter(rank__lte=rank)
    return waiting.exists()


def _first_past_plan(
    plans: QuerySet[OfficialScheduleJob], now: datetime, internal: bool
) -> Candidate | None:
    # A plant can wait with a year of days: only its first one is ranked.
    first_days = (
        plans.order_by("mapping_id", "available_at", "pk").distinct("mapping_id").values("pk")
    )
    return _candidate(
        OfficialScheduleJob.objects.filter(pk__in=first_days), PLAN, HISTORY, internal, now
    )


def past_plan_turn(
    plans: QuerySet[OfficialScheduleJob], now: datetime, internal: bool
) -> Candidate | None:
    """The past plan to collect next, live work apart."""
    turn = _first_past_plan(plans, now, internal)
    # A forecast learns from past readings; past plans only serve the comparison. An internal
    # workspace's wait for everybody's.
    if turn is None or _needed_readings_wait(now, CustomerRank.SILENT if internal else turn.rank):
        return None
    return turn


def _leading_band(
    now: datetime,
    plans: QuerySet[OfficialScheduleJob],
    meters: QuerySet[MeterRequirement],
    public: QuerySet[OfficialRequest],
    discoveries: QuerySet[ScheduleDiscoveryJob],
    price: Candidate | None,
    internal: bool,
    allowed: bool,
    skipped: dict[str, list[int]],
) -> Candidate | None:
    urgent = [
        job
        for job in (
            _candidate(plans.filter(retry_until__gt=now), PLAN, 0, internal, now),
            None if internal else _daily_publication(public, now),
            None if internal else _first_meter(meters.filter(daily_meter()), 0, "retry_until"),
            price if price and price.priority == 0 else None,
        )
        if job
    ]
    if urgent:
        return min(urgent, key=lambda job: urgent_rank(job, now))
    if not internal and (
        nightly := _first_meter(meters.filter(background=False), 1, "available_at")
    ):
        return nightly
    discovery = _candidate(discoveries, DISCOVERY, DISCOVERY_PRIORITY, internal, now)
    if discovery and discovery.priority == DISCOVERY_PRIORITY:
        return discovery
    if not internal and (
        catalogue := public.filter(purpose="catalogue").order_by("available_at", "pk").first()
    ):
        return Candidate(PUBLICATION, catalogue.pk, 2, catalogue.available_at)
    if not internal and (
        recheck := public.filter(purpose="recheck").order_by("available_at", "pk").first()
    ):
        return Candidate(PUBLICATION, recheck.pk, 3, recheck.available_at)
    if plan_recheck := _candidate(
        plans.filter(recheck_requested_at__isnull=False), PLAN, 3, internal, now
    ):
        return plan_recheck
    if allowed and not internal:
        directory = (
            due_directory_refreshes(now)
            .exclude(pk__in=skipped.get(DIRECTORY, []))
            .order_by("available_at", "pk")
            .first()
        )
        if directory:
            return Candidate(DIRECTORY, directory.pk, 3, directory.available_at)
        if price and price.priority == HISTORY:
            return price
    if allowed and (history := past_plan_turn(plans, now, internal)):
        return history
    if allowed and not internal and (request := public.order_by("available_at", "pk").first()):
        return Candidate(PUBLICATION, request.pk, 4, request.available_at)
    if allowed and not internal:
        if reading := _first_meter(meters, 5, "available_at"):
            return reading
        if price and not due_requirements(now).filter(background=True).exists():
            return price
    return discovery


def leading(
    now: datetime,
    *,
    background_meter_id: int | None = None,
    reserved: tuple[str, int] | None = None,
    extra_live_due: ExtraLiveDue | None = None,
    skipped: dict[str, list[int]] | None = None,
) -> Candidate | None:
    skipped = skipped or {}

    def eligible(kind: str) -> Q:
        return due(now, reserved_id=reserved[1] if reserved and reserved[0] == kind else None)

    plans = OfficialScheduleJob.objects.filter(eligible(PLAN), delivery_days_open(now)).exclude(
        pk__in=skipped.get(PLAN, [])
    )
    meters = (
        due_requirements(now)
        .filter(Q(background=False) | Q(pk=background_meter_id))
        .exclude(pk__in=skipped.get(METER, []))
    )
    public = OfficialRequest.objects.filter(eligible(PUBLICATION), status="pending").exclude(
        pk__in=skipped.get(PUBLICATION, [])
    )
    discoveries = ScheduleDiscoveryJob.objects.filter(eligible(DISCOVERY)).exclude(
        pk__in=skipped.get(DISCOVERY, [])
    )
    price = _first_price(now, skipped.get(PRICE, []))
    allowed = history_allowed(now, extra_live_due=extra_live_due)
    if not allowed:
        discoveries = discoveries.exclude(last_error=OfficialScheduleDiscoveryError.UNMATCHED)
    ordinary = _leading_band(
        now, plans, meters, public, discoveries, price, False, allowed, skipped
    )
    if ordinary or not allowed:
        return ordinary
    return _leading_band(now, plans, meters, public, discoveries, None, True, allowed, skipped)

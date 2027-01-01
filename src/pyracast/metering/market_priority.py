from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from django.db.models import Case, Exists, F, Max, Min, Q, QuerySet, Value, When
from django.db.models.functions import JSONObject, TruncDate

from pyracast.accounts.fairness import advance_turn, band, rotation
from pyracast.background.deadlines import ACTORS, DISPATCH_RESERVATION
from pyracast.background.lease import claimable
from pyracast.epias import TIMEZONE, kgup_day_bounds
from pyracast.metering import period_store
from pyracast.metering.balancing_history import BalancingHistory
from pyracast.metering.collection_models import Coverage
from pyracast.metering.directory_models import DirectoryRefresh, DirectoryRefreshStatus
from pyracast.metering.market_calendar import (
    BALANCING_OPENED,
    HORIZON_DAYS,
    MARKET_OPENED,
    PLAN_DEADLINE,
    PRICE_HOURS,
    newest_balancing_day,
    newest_priced_day,
    prior_day,
    recent_balancing_start,
)
from pyracast.metering.market_coverage import FIRST_MONTH
from pyracast.metering.meter_periods import settlement_connections
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasJobStatus,
    EpiasSourceKind,
    MarketAccount,
    MarketPrice,
    MarketPriceFeed,
    MeterCollection,
    MeterRequirement,
    MeterSubscription,
    OfficialRequest,
    OfficialScheduleDiscoveryError,
    OfficialScheduleJob,
    OfficialScheduleSnapshot,
    OfficialSubscription,
    PriceSeries,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_publication_models import FINAL_CONTRACT
from pyracast.metering.requirements import checks_yesterday
from pyracast.plants.models import active_plant
from pyracast.plants.morning_work import method_work_due
from pyracast.regions.customer_order import CustomerRank, plant_rank, rank_by
from pyracast.regions.models import Region, approved_at_current_revision
from pyracast.update_clock import in_morning_protection, update_windows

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
FINAL_PLANS = 8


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
    served_at: datetime | None = None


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


def scheduled_paused(now: datetime) -> bool:
    return MarketAccount.objects.filter(pk=1, history_paused_until__gt=now).exists()


def history_window_open(now: datetime, extra_live_due: ExtraLiveDue | None = None) -> bool:
    duration = ACTORS[METER].longest_run
    return (
        not update_windows(now, duration)
        and not method_work_due(now, now + duration)
        and (extra_live_due is None or not extra_live_due(now, now + duration))
    )


def history_allowed(now: datetime, extra_live_due: ExtraLiveDue | None = None) -> bool:
    return history_window_open(now, extra_live_due) and not scheduled_paused(now)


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


def _first_foreground_meter(jobs: QuerySet[MeterRequirement]) -> Candidate | None:
    row = (
        jobs.annotate(
            is_daily=Case(When(daily_meter(), then=0), default=1),
            rank=meter_feed_rank("period__collection"),
        )
        .order_by(
            "is_daily",
            "rank",
            Case(When(is_daily=0, then="retry_until")),
            F("period__period_start").desc(),
            "available_at",
            "pk",
        )
        .values_list("pk", "is_daily", "retry_until", "available_at", "rank")
        .first()
    )
    if row is None:
        return None
    pk, is_daily, retry_until, available_at, rank = row
    if is_daily == 0 and retry_until is not None:
        return Candidate(METER, pk, 0, retry_until, rank=rank)
    return Candidate(METER, pk, 1, available_at, rank=rank)


def _first_history_meter(jobs: QuerySet[MeterRequirement], now: datetime) -> Candidate | None:
    if not jobs.exists():
        return None
    row = (
        jobs.annotate(rank=meter_feed_rank("period__collection"))
        .order_by(
            Case(When(covered_by_settlement(now), then=1), default=0),
            "rank",
            F("period__collection__last_served_at").asc(nulls_first=True),
            "period__collection_id",
            "available_at",
            "pk",
        )
        .values_list("pk", "available_at", "rank")
        .first()
    )
    return Candidate(METER, row[0], 5, row[1], rank=row[2]) if row else None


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
    if in_morning_protection(now, ACTORS[PRICE].lease):
        return MarketPriceFeed.objects.none()
    return watched_price_feeds().filter(available_at__lte=now)


def published_price_day(series: str, now: datetime) -> date:
    if series == PriceSeries.SYSTEM_MARGINAL:
        return newest_balancing_day(now)
    if price_hours_open(now):
        return newest_priced_day(now)
    return now.astimezone(TIMEZONE).date()


def first_price_day(series: str, newest: date) -> date:
    yesterday = prior_day(newest, 1)
    if series == PriceSeries.SYSTEM_MARGINAL:
        plan_start = OfficialScheduleSnapshot.objects.filter(
            mapping__plant_id__in=connected_plants().values("plant_id"),
            mapping__revoked_at__isnull=True,
        ).aggregate(day=Min("target_date"))["day"]
        return max(min(FIRST_MONTH, plan_start or newest, yesterday), BALANCING_OPENED)
    production_start = connected_plants().aggregate(
        day=Min("plant__current_configuration__production_start")
    )["day"]
    return max(min(production_start or newest, yesterday), MARKET_OPENED)


def _missing_earlier_day_ahead(newest: date) -> bool:
    first = first_price_day(PriceSeries.DAY_AHEAD, newest)
    expected = (newest - first).days + 1
    start, stop = kgup_day_bounds(first)[0], kgup_day_bounds(newest)[1]
    held = (
        MarketPrice.objects.filter(
            series=PriceSeries.DAY_AHEAD,
            publication=1,
            starts_at__gte=start,
            starts_at__lt=stop,
        )
        .annotate(day=TruncDate("starts_at", tzinfo=TIMEZONE))
        .values("day")
        .distinct()
        .count()
    )
    return held < expected


def _price_candidate(feed: MarketPriceFeed, now: datetime) -> Candidate | None:
    if feed.series == PriceSeries.SYSTEM_MARGINAL:
        newest = newest_balancing_day(now)
        history = BalancingHistory.load(feed.pk)
        start = history.operational_start() or first_price_day(feed.series, newest)
        recent_first = max(start, recent_balancing_start(now))
        if history.recent_gap(recent_first, newest, now) is not None:
            return Candidate(PRICE, feed.pk, HISTORY, feed.available_at, served_at=feed.answered_at)
        return Candidate(PRICE, feed.pk, 5, feed.available_at, served_at=feed.answered_at)
    newest = published_price_day(feed.series, now)
    if not MarketPrice.objects.filter(
        series=feed.series, publication=1, starts_at=kgup_day_bounds(newest)[0]
    ).exists():
        local = now.astimezone(TIMEZONE)
        if local.time() < PLAN_DEADLINE:
            due_at = datetime.combine(local.date(), PLAN_DEADLINE, TIMEZONE)
        elif local.time() < PRICE_HOURS[1]:
            due_at = datetime.combine(local.date(), PRICE_HOURS[1], TIMEZONE)
        else:
            due_at = datetime.combine(local.date() + timedelta(days=1), PLAN_DEADLINE, TIMEZONE)
        return Candidate(PRICE, feed.pk, 0, due_at)
    if not price_hours_open(now) and not _missing_earlier_day_ahead(newest):
        return None
    return Candidate(PRICE, feed.pk, 5, feed.available_at, served_at=feed.answered_at)


def _first_price(now: datetime, skipped: list[int]) -> Candidate | None:
    feeds = due_price_feeds(now).exclude(pk__in=skipped).order_by("available_at", "pk")
    candidates = [
        candidate for feed in feeds if (candidate := _price_candidate(feed, now)) is not None
    ]
    return min(
        candidates,
        key=lambda candidate: (
            candidate.priority,
            candidate.served_at is not None,
            candidate.served_at or candidate.due_at,
            candidate.due_at,
        ),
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
    return _publication_turn(row, now)


def _publication_turn(row: OfficialRequest, now: datetime) -> Candidate:
    if row.contract_version == FINAL_CONTRACT:
        return Candidate(PUBLICATION, row.pk, FINAL_PLANS, row.available_at, internal=True)
    if row.purpose == "daily" and row.retry_until and row.retry_until > now:
        return Candidate(PUBLICATION, row.pk, 0, row.retry_until)
    return Candidate(
        PUBLICATION,
        row.pk,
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


def candidate_for(kind: str, work_id: int, now: datetime) -> Candidate | None:
    if kind == PUBLICATION:
        return _publication_candidate(work_id, now)
    if kind == PLAN:
        return _plan_candidate(work_id, now)
    if kind == METER:
        return _meter_candidate(work_id, now)
    if kind == PRICE:
        if in_morning_protection(now, ACTORS[PRICE].lease):
            return None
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


def _next_history_work(
    meters: QuerySet[MeterRequirement],
    price: Candidate | None,
    now: datetime,
) -> Candidate | None:
    reading = _first_history_meter(meters.filter(background=True), now)
    if reading is None:
        return price
    if price is None:
        return reading
    meter_last_served = MeterCollection.objects.aggregate(last=Max("last_served_at"))["last"]
    price_last_served = MarketPriceFeed.objects.aggregate(last=Max("answered_at"))["last"]
    if meter_last_served is None or (
        price_last_served is not None and meter_last_served <= price_last_served
    ):
        return reading
    return price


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
    foreground_meter = (
        None if internal else _first_foreground_meter(meters.filter(background=False))
    )
    urgent = [
        job
        for job in (
            _candidate(plans.filter(retry_until__gt=now), PLAN, 0, internal, now),
            None if internal else _daily_publication(public, now),
            foreground_meter if foreground_meter and foreground_meter.priority == 0 else None,
            price if price and price.priority == 0 else None,
        )
        if job
    ]
    if urgent:
        return min(urgent, key=lambda job: urgent_rank(job, now))
    if foreground_meter:
        return foreground_meter
    discovery = _candidate(discoveries, DISCOVERY, DISCOVERY_PRIORITY, internal, now)
    if discovery and discovery.priority == DISCOVERY_PRIORITY:
        return discovery
    if not internal:
        review = (
            public.filter(purpose__in=("catalogue", "recheck"))
            .exclude(contract_version=FINAL_CONTRACT)
            .order_by("purpose", "available_at", "pk")
            .first()
        )
        if review:
            return _publication_turn(review, now)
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
    request = _history_publication(public) if allowed and not internal else None
    if request and request.contract_version != FINAL_CONTRACT:
        return _publication_turn(request, now)
    if discovery:
        return discovery
    if allowed and not internal and (work := _next_history_work(meters, price, now)):
        return work
    return _publication_turn(request, now) if request else None


def _history_publication(public: QuerySet[OfficialRequest]) -> OfficialRequest | None:
    return (
        public.alias(
            final_probe=Case(When(contract_version=FINAL_CONTRACT, then="automatic_returns")),
            final_day=Case(When(contract_version=FINAL_CONTRACT, then="target_date")),
        )
        .order_by(F("final_probe").desc(nulls_first=True), "-final_day", "available_at", "pk")
        .first()
    )


def leading_unpaused(
    now: datetime,
    *,
    reserved: tuple[str, int] | None = None,
    extra_live_due: ExtraLiveDue | None = None,
    skipped: dict[str, list[int]] | None = None,
) -> Candidate | None:
    """Same as `leading` for callers that already verified `history_paused_until` on the account."""
    skipped = skipped or {}

    def eligible(kind: str) -> Q:
        return due(now, reserved_id=reserved[1] if reserved and reserved[0] == kind else None)

    plans = OfficialScheduleJob.objects.filter(eligible(PLAN), delivery_days_open(now)).exclude(
        pk__in=skipped.get(PLAN, [])
    )
    meters = due_requirements(now).exclude(pk__in=skipped.get(METER, []))
    public = OfficialRequest.objects.filter(eligible(PUBLICATION), status="pending").exclude(
        pk__in=skipped.get(PUBLICATION, [])
    )
    discoveries = ScheduleDiscoveryJob.objects.filter(eligible(DISCOVERY)).exclude(
        pk__in=skipped.get(DISCOVERY, [])
    )
    price = _first_price(now, skipped.get(PRICE, []))
    allowed = history_window_open(now, extra_live_due=extra_live_due)
    if not allowed:
        discoveries = discoveries.exclude(last_error=OfficialScheduleDiscoveryError.UNMATCHED)
    ordinary = _leading_band(
        now, plans, meters, public, discoveries, price, False, allowed, skipped
    )
    if not allowed or (ordinary and ordinary.priority != FINAL_PLANS):
        return ordinary
    return (
        _leading_band(now, plans, meters, public, discoveries, None, True, allowed, skipped)
        or ordinary
    )


def leading(
    now: datetime,
    *,
    reserved: tuple[str, int] | None = None,
    extra_live_due: ExtraLiveDue | None = None,
    skipped: dict[str, list[int]] | None = None,
) -> Candidate | None:
    if scheduled_paused(now):
        return None
    return leading_unpaused(now, reserved=reserved, extra_live_due=extra_live_due, skipped=skipped)

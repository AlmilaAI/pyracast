from collections.abc import Collection
from datetime import datetime, timedelta
from time import monotonic
from typing import Any

from django.db.models import (
    BooleanField,
    Case,
    Exists,
    F,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce

from pyracast.background.deadlines import ACTORS, DISPATCH_RESERVATION
from pyracast.background.lease import holding
from pyracast.epias import TIMEZONE
from pyracast.hosted_weather.models import MorningOpportunity
from pyracast.metering import period_store
from pyracast.metering.jobs import ProjectionClassifier, current_projection_filter
from pyracast.metering.market_priority import (
    delivery_days_open,
    due_requirements,
    provider_pause_ended,
)
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasJobStatus,
    EpiasSnapshot,
    MarketAccount,
    MeterRequirement,
    OfficialRequest,
    OfficialScheduleDiscoveryError,
    OfficialScheduleJob,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_publication_models import FINAL_CONTRACT
from pyracast.metering.official_schedule_discovery import actionable_discovery_jobs
from pyracast.metering.official_schedule_runtime import actionable_official_collection_jobs
from pyracast.plants.morning_work import at_a_refresh_slot
from pyracast.regions.customer_order import plant_rank
from pyracast.update_clock import in_pre_morning_quiet, in_update_window

from .feed_ranks import point_rank
from .morning_schedule import open_morning_opportunities
from .projection_priority import projection_priorities
from .slots import open_method_slots

LIVE_WORK_LOOKAHEAD = ACTORS["compute_retrospective_unit"].longest_run
_LIVE_HIT = 1
_PROJECTION_HIT = 2
# Judging loads a reading's values, so these go first; what covers yesterday, always urgent, leads.
READINGS_JUDGED_FIRST = 20
# A no stands this long from its question, so a slow answer does not delay live work, and at least a
# second from its answer, so a slow question is not repeated by everybody.
QUIET_KEPT = timedelta(seconds=5)
QUIET_AFTER_ANSWER = timedelta(seconds=1)


def _probe(rows: QuerySet[Any], tag: int = _LIVE_HIT) -> QuerySet[Any, Any]:
    return rows.order_by().values(hit=Value(tag))[:1]


def _projection_candidates(now: datetime, lookahead: datetime) -> QuerySet[EpiasCollectionJob]:
    return EpiasCollectionJob.objects.filter(
        holding(EpiasJobStatus.RUNNING, now)
        | Q(status=EpiasJobStatus.PENDING, available_at__lte=lookahead),
        subscription__active=True,
        connection__enabled=True,
        connection_revision=F("connection__revision"),
        configuration_id=F("plant__current_configuration_id"),
        plant__region__tenant__is_internal=False,
    )


def _possibly_urgent(now: datetime) -> Q:
    """Yesterday's readings and corrections of a day already known; a first reading of an older
    day is never urgent (projection_priority.py)."""
    yesterday = now.astimezone(TIMEZONE).date() - timedelta(days=1)
    # A plant keeps one connection for good, and the index of the snapshots starts with it.
    known = EpiasSnapshot.objects.filter(
        connection_id=OuterRef("connection_id"),
        target_date__range=(OuterRef("target_date"), OuterRef("last_day")),
    )
    return Q(target_date__lte=yesterday, last_day__gte=yesterday) | Q(Exists(known))


def _foreground_projection_open(
    base: QuerySet[EpiasCollectionJob],
    now: datetime,
    *,
    withdrawn_editions: Collection[int] | None,
    classify: ProjectionClassifier,
) -> bool:
    current = current_projection_filter(now, withdrawn_editions=withdrawn_editions)
    # Narrow the join graph to PKs first so PostgreSQL does not plan an 11-table join
    # around the CASE/EXISTS filter, then hydrate only the surviving candidates.
    eligible_ids = (
        base.alias(last_day=Coalesce("period_end_day", "target_date"))
        # Thousands of jobs may wait for readings that have not arrived. Only CASE keeps PostgreSQL
        # from looking up the known days of each of them before it drops them.
        .filter(
            Case(
                When(current, then=_possibly_urgent(now)),
                default=False,
                output_field=BooleanField(),
            )
        )
        .order_by()
        .values("pk")
        .distinct()
    )
    candidates = list(
        EpiasCollectionJob.objects.filter(pk__in=Subquery(eligible_ids))
        .alias(last_day=Coalesce("period_end_day", "target_date"))
        .select_related(
            "subscription",
            "configuration",
            "plant__region",
            "requirement",
        )
        .order_by("-last_day", "pk")
    )
    if not candidates:
        return False
    if len(candidates) > READINGS_JUDGED_FIRST:
        first = classify(candidates[:READINGS_JUDGED_FIRST], now)
        if any(priority.foreground for priority in first.values()):
            return True
        candidates = candidates[READINGS_JUDGED_FIRST:]
    return any(priority.foreground for priority in classify(candidates, now).values())


def _market_probes(now: datetime, lookahead: datetime) -> tuple[QuerySet[Any, Any], ...]:
    """What only waits for the market account's single permit."""
    meter_condition = holding(EpiasJobStatus.RUNNING, now)
    if period_store.store is not None:
        meter_condition = meter_condition | Q(pk__in=due_requirements(now).values("pk"))
    # A past plan serves only the comparison: collecting one holds back no other work.
    publications = OfficialRequest.objects.exclude(contract_version=FINAL_CONTRACT)
    live = Q(retry_until__gt=now) | Q(recheck_requested_at__isnull=False)
    plans = OfficialScheduleJob.objects.filter(
        live, mapping__plant__region__tenant__is_internal=False
    )
    discoveries = ScheduleDiscoveryJob.objects.filter(
        connection_revision__connection__plant__region__tenant__is_internal=False
    )
    not_paused = ~Exists(MarketAccount.objects.filter(pk=1, provider_pause_until__gt=now))
    published = Q(
        status=EpiasJobStatus.PENDING,
        available_at__lte=now,
        dispatched_at__gt=now - DISPATCH_RESERVATION,
    )
    return (
        _probe(
            MeterRequirement.objects.filter(
                meter_condition, period__collection__status="active", background=False
            )
        ),
        _probe(plans.filter(holding(EpiasJobStatus.RUNNING, now))),
        _probe(discoveries.filter(holding(EpiasJobStatus.RUNNING, now))),
        _probe(publications.filter(holding(EpiasJobStatus.RUNNING, now))),
        _probe(plans.filter(not_paused, published, delivery_days_open(now))),
        _probe(
            discoveries.filter(not_paused, published).exclude(
                last_error=OfficialScheduleDiscoveryError.UNMATCHED
            )
        ),
        _probe(
            publications.filter(
                not_paused, provider_pause_ended(now), status="pending", available_at__lte=now
            )
        ),
        _probe(actionable_discovery_jobs(now).filter(not_paused)),
        _probe(actionable_official_collection_jobs(now).filter(live, not_paused)),
    )


def live_work_open(
    now: datetime,
    *,
    withdrawn_editions: Collection[int] | None = None,
    classify: ProjectionClassifier = projection_priorities,
    market: bool = True,
) -> bool:
    """`market` false leaves out what only waits for the market account's permit or meter queue."""
    lookahead = now + LIVE_WORK_LOOKAHEAD
    projections = _projection_candidates(now, lookahead) if market else None
    probes = (
        _probe(open_method_slots(now, lookahead)),
        _probe(open_morning_opportunities(now, lookahead)),
        *(
            (*_market_probes(now, lookahead), _probe(projections, _PROJECTION_HIT))
            if projections is not None
            else ()
        ),
    )
    hits = set(probes[0].union(*probes[1:], all=True).values_list("hit", flat=True))
    if _LIVE_HIT in hits:
        return True
    if projections is None or _PROJECTION_HIT not in hits:
        return False
    return _foreground_projection_open(
        projections, now, withdrawn_editions=withdrawn_editions, classify=classify
    )


def foreground_projection_ready(now: datetime) -> bool:
    """Whether a ready foreground meter projection awaits the shared epias worker thread."""
    return _foreground_projection_open(
        _projection_candidates(now, now),
        now,
        withdrawn_editions=None,
        classify=projection_priorities,
    )


def live_priority(now: datetime, *, market: bool = True) -> bool:
    return in_update_window(now) or live_work_open(now, market=market)


class _Quiet:
    """When this process last found no live work. A yes is never kept."""

    since: datetime | None = None
    yeses = 0


def live_priority_beside_requests(now: datetime) -> bool:
    """`live_priority` without the market, for the questions around each weather request: a no is
    kept, a morning window always counts."""
    if in_update_window(now):
        return True
    if _Quiet.since is not None and _Quiet.since <= now < _Quiet.since + QUIET_KEPT:
        return False
    asked, yeses = monotonic(), _Quiet.yeses
    if live_work_open(now, market=False):
        _Quiet.since = None
        _Quiet.yeses += 1
        return True
    answered = now + timedelta(seconds=monotonic() - asked)
    # Another thread may have found live work since this question was asked.
    if yeses == _Quiet.yeses:
        _Quiet.since = max(now, answered + QUIET_AFTER_ANSWER - QUIET_KEPT)
    return False


def customer_work_held(now: datetime, rank: int, *, is_internal: bool = False) -> bool:
    """For a forward update or a customer's file: only forecasts and weather looks that are due for
    plants of this rank or before it go first. An update recalculates from the weather and readings
    its forecast recorded, so nothing collected later changes it. Internal workspaces yield to any
    customer's due morning issue, refresh or weather look regardless of rank."""
    if in_pre_morning_quiet(now):
        return True
    slots = open_method_slots(now, now)
    looks = open_morning_opportunities(now, now)
    if is_internal:
        forecasts = slots.alias(rank=plant_rank("plant")).filter(
            Q(plant__region__tenant__is_internal=False) | (~at_a_refresh_slot() & Q(rank__lte=rank))
        )
        return _probe(forecasts).union(_probe(looks), all=True).exists()
    forecasts = slots.exclude(at_a_refresh_slot()).alias(rank=plant_rank("plant"))
    return (
        _probe(forecasts.filter(rank__lte=rank))
        .union(
            _probe(
                looks.alias(rank=point_rank(MorningOpportunity.objects.all())).filter(
                    rank__lte=rank
                )
            ),
            all=True,
        )
        .exists()
    )

from datetime import datetime, timedelta
from typing import Any

from django.db.models import Exists, F, OuterRef, Q, QuerySet, Value
from django.db.models.functions import Coalesce

from pyracast.background.deadlines import ACTORS, DISPATCH_RESERVATION
from pyracast.background.lease import holding
from pyracast.epias import TIMEZONE
from pyracast.forecasts.jobs.ready import ready_jobs
from pyracast.forecasts.models import CollectionEndpoint, CollectionJob, CollectionJobStatus
from pyracast.hosted_weather.models import MorningOpportunity
from pyracast.metering import period_store
from pyracast.metering.jobs import (
    ProjectionClassifier,
    WithdrawalProjectionContext,
    current_projection_filter,
)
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
    OfficialScheduleJob,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_discovery import actionable_discovery_jobs
from pyracast.metering.official_schedule_runtime import actionable_official_collection_jobs
from pyracast.plants.models import CalibrationRun, CalibrationStatus
from pyracast.plants.training import ready_calibrations
from pyracast.regions.customer_order import plant_rank
from pyracast.update_clock import in_pre_morning_quiet, in_update_window

from .feed_ranks import point_rank
from .morning_schedule import open_morning_opportunities
from .projection_priority import projection_priorities
from .slots import open_method_slots

LIVE_WORK_LOOKAHEAD = ACTORS["compute_retrospective_unit"].longest_run
_LIVE_HIT = 1
_PROJECTION_HIT = 2
_MARKET_HIT = 3
# Judging one reading loads its values, so a question judges the newest and leaves a backlog.
READINGS_JUDGED = 20
QUIET_KEPT = timedelta(seconds=5)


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
    known = EpiasSnapshot.objects.filter(
        configuration__plant_id=OuterRef("plant_id"),
        target_date__range=(OuterRef("target_date"), OuterRef("last_day")),
    )
    return Q(target_date__lte=yesterday, last_day__gte=yesterday) | Q(Exists(known))


def _foreground_projection_open(
    base: QuerySet[EpiasCollectionJob],
    now: datetime,
    *,
    withdrawal_context: WithdrawalProjectionContext | None,
    classify: ProjectionClassifier,
) -> bool:
    candidates = list(
        base.alias(last_day=Coalesce("period_end_day", "target_date"))
        .filter(_possibly_urgent(now), current_projection_filter(now, context=withdrawal_context))
        .select_related(
            "subscription__collection",
            "connection",
            "configuration",
            "plant__region",
            "requirement",
        )
        .order_by("-target_date", "pk")[:READINGS_JUDGED]
    )
    if not candidates:
        return False
    return any(priority.foreground for priority in classify(candidates, now).values())


def live_work_open(
    now: datetime,
    *,
    morning_lookahead: timedelta = LIVE_WORK_LOOKAHEAD,
    withdrawal_context: WithdrawalProjectionContext | None = None,
    classify: ProjectionClassifier = projection_priorities,
    market: bool = True,
) -> bool:
    """`market` false leaves out what only waits for the market account's single permit."""
    lookahead = now + LIVE_WORK_LOOKAHEAD
    morning_ahead = now + morning_lookahead
    meter_condition = holding(EpiasJobStatus.RUNNING, now)
    if period_store.store is not None:
        meter_condition = (
            meter_condition
            | Q(pk__in=due_requirements(now).values("pk"))
            | Q(pk__in=due_requirements(lookahead).values("pk"))
        )
    plans = OfficialScheduleJob.objects.filter(mapping__plant__region__tenant__is_internal=False)
    discoveries = ScheduleDiscoveryJob.objects.filter(
        connection_revision__connection__plant__region__tenant__is_internal=False
    )
    not_paused = ~Exists(MarketAccount.objects.filter(pk=1, provider_pause_until__gt=now))
    published = Q(
        status=EpiasJobStatus.PENDING,
        available_at__lte=now,
        dispatched_at__gt=now - DISPATCH_RESERVATION,
    )
    projections = _projection_candidates(now, lookahead)
    probes = (
        _probe(open_method_slots(now, morning_ahead)),
        _probe(open_morning_opportunities(now, morning_ahead)),
        _probe(
            CollectionJob.objects.filter(
                holding(CollectionJobStatus.RUNNING, now)
                | Q(pk__in=ready_jobs(now).values("pk"))
                | Q(pk__in=ready_jobs(lookahead).values("pk")),
                endpoint=CollectionEndpoint.FORECASTS,
                binding__region__tenant__is_internal=False,
            )
        ),
        _probe(
            MeterRequirement.objects.filter(
                meter_condition, period__collection__status="active", background=False
            ),
            _MARKET_HIT,
        ),
        _probe(plans.filter(holding(EpiasJobStatus.RUNNING, now)), _MARKET_HIT),
        _probe(discoveries.filter(holding(EpiasJobStatus.RUNNING, now)), _MARKET_HIT),
        _probe(OfficialRequest.objects.filter(holding(EpiasJobStatus.RUNNING, now)), _MARKET_HIT),
        _probe(ready_calibrations(lookahead).filter(plant__region__tenant__is_internal=False)),
        _probe(
            CalibrationRun.objects.filter(
                holding(CalibrationStatus.RUNNING, now),
                plant__region__tenant__is_internal=False,
            )
        ),
        _probe(plans.filter(not_paused, published, delivery_days_open(now)), _MARKET_HIT),
        _probe(discoveries.filter(not_paused, published), _MARKET_HIT),
        _probe(
            OfficialRequest.objects.filter(
                not_paused, provider_pause_ended(now), status="pending", available_at__lte=now
            ),
            _MARKET_HIT,
        ),
        _probe(actionable_discovery_jobs(now).filter(not_paused), _MARKET_HIT),
        _probe(
            actionable_official_collection_jobs(now).filter(
                Q(retry_until__gt=now) | Q(recheck_requested_at__isnull=False), not_paused
            ),
            _MARKET_HIT,
        ),
        _probe(projections, _PROJECTION_HIT),
    )
    hits = set(probes[0].union(*probes[1:], all=True).values_list("hit", flat=True))
    if _LIVE_HIT in hits or (market and _MARKET_HIT in hits):
        return True
    if _PROJECTION_HIT not in hits:
        return False
    return _foreground_projection_open(
        projections, now, withdrawal_context=withdrawal_context, classify=classify
    )


def live_priority(now: datetime, *, market: bool = True) -> bool:
    return in_update_window(now) or live_work_open(now, market=market)


class _Quiet:
    """When this process last found no live work. A yes is never kept."""

    since: datetime | None = None


def live_priority_beside_requests(now: datetime) -> bool:
    """`live_priority` without the market, for the questions around each weather request: a no
    stands for `QUIET_KEPT`, a morning window always counts."""
    if in_update_window(now):
        return True
    if _Quiet.since is not None and _Quiet.since <= now < _Quiet.since + QUIET_KEPT:
        return False
    _Quiet.since = None if (live := live_work_open(now, market=False)) else now
    return live


def forward_updates_held(now: datetime, rank: int) -> bool:
    """Only the forecasts and weather looks of plants of this rank or before it hold an update: it
    recalculates from the weather and readings its forecast recorded, so nothing collected later
    changes it. After the morning window it does not stand back for the next look for late
    weather: the daily email waits for both."""
    if in_pre_morning_quiet(now):
        return True
    morning_ahead = now + (LIVE_WORK_LOOKAHEAD if in_update_window(now) else timedelta(0))
    forecasts = open_method_slots(now, morning_ahead).alias(rank=plant_rank("plant"))
    looks = open_morning_opportunities(now, morning_ahead).alias(
        rank=point_rank(MorningOpportunity.objects.all())
    )
    return (
        _probe(forecasts.filter(rank__lte=rank))
        .union(_probe(looks.filter(rank__lte=rank)), all=True)
        .exists()
    )

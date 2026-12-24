from datetime import datetime, timedelta
from typing import Any

from django.db.models import Exists, F, Q, QuerySet, Value

from pyracast.background.deadlines import ACTORS, DISPATCH_RESERVATION
from pyracast.background.lease import holding
from pyracast.forecasts.jobs.ready import ready_jobs
from pyracast.forecasts.models import CollectionEndpoint, CollectionJob, CollectionJobStatus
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
from pyracast.update_clock import in_pre_morning_quiet, in_update_window

from .morning_schedule import open_morning_opportunities
from .projection_priority import projection_priorities
from .slots import open_method_slots

LIVE_WORK_LOOKAHEAD = ACTORS["compute_retrospective_unit"].longest_run
_LIVE_HIT = 1
_PROJECTION_HIT = 2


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


def _foreground_projection_open(
    base: QuerySet[EpiasCollectionJob],
    now: datetime,
    *,
    withdrawal_context: WithdrawalProjectionContext | None,
    classify: ProjectionClassifier,
) -> bool:
    candidates = list(
        base.filter(current_projection_filter(now, context=withdrawal_context)).select_related(
            "subscription__collection",
            "connection",
            "configuration",
            "plant__region",
            "requirement",
        )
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
) -> bool:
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
            )
        ),
        _probe(plans.filter(holding(EpiasJobStatus.RUNNING, now))),
        _probe(discoveries.filter(holding(EpiasJobStatus.RUNNING, now))),
        _probe(OfficialRequest.objects.filter(holding(EpiasJobStatus.RUNNING, now))),
        _probe(ready_calibrations(lookahead).filter(plant__region__tenant__is_internal=False)),
        _probe(
            CalibrationRun.objects.filter(
                holding(CalibrationStatus.RUNNING, now),
                plant__region__tenant__is_internal=False,
            )
        ),
        _probe(plans.filter(not_paused, published, delivery_days_open(now))),
        _probe(discoveries.filter(not_paused, published)),
        _probe(
            OfficialRequest.objects.filter(
                not_paused, provider_pause_ended(now), status="pending", available_at__lte=now
            )
        ),
        _probe(actionable_discovery_jobs(now).filter(not_paused)),
        _probe(actionable_official_collection_jobs(now).filter(not_paused)),
        _probe(projections, _PROJECTION_HIT),
    )
    hits = set(probes[0].union(*probes[1:], all=True).values_list("hit", flat=True))
    if _LIVE_HIT in hits:
        return True
    if _PROJECTION_HIT not in hits:
        return False
    return _foreground_projection_open(
        projections, now, withdrawal_context=withdrawal_context, classify=classify
    )


def live_priority(now: datetime) -> bool:
    return in_update_window(now) or live_work_open(now)


def forward_updates_held(now: datetime) -> bool:
    """After the morning window an update need not stand back for the next look for late weather:
    the daily email waits for both."""
    morning_lookahead = LIVE_WORK_LOOKAHEAD if in_update_window(now) else timedelta(0)
    return in_pre_morning_quiet(now) or live_work_open(now, morning_lookahead=morning_lookahead)

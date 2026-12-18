from datetime import datetime

from django.db.models import F, Q

from pyracast.background.deadlines import ACTORS, DISPATCH_RESERVATION
from pyracast.background.lease import holding
from pyracast.forecasts.jobs.ready import ready_jobs
from pyracast.forecasts.models import CollectionEndpoint, CollectionJob, CollectionJobStatus
from pyracast.metering.collection_models import ANSWERED
from pyracast.metering.market_admission import shared_provider_pause_until
from pyracast.metering.market_priority import (
    delivery_days_open,
    due_requirements,
    provider_pause_ended,
)
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasJobStatus,
    MeterRequirement,
    OfficialRequest,
    OfficialScheduleJob,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_discovery import actionable_discovery
from pyracast.metering.official_schedule_runtime import actionable_official_collection
from pyracast.plants.models import CalibrationRun, CalibrationStatus
from pyracast.plants.training import ready_calibrations
from pyracast.update_clock import in_update_window

from .morning_schedule import morning_opportunity_open
from .projection_priority import projection_priorities
from .slots import method_slot_open

LIVE_WORK_LOOKAHEAD = ACTORS["compute_retrospective_unit"].longest_run


def _official_schedule_work(now: datetime) -> bool:
    plans = OfficialScheduleJob.objects.filter(mapping__plant__region__tenant__is_internal=False)
    discoveries = ScheduleDiscoveryJob.objects.filter(
        connection_revision__connection__plant__region__tenant__is_internal=False
    )
    if any(
        rows.filter(holding(EpiasJobStatus.RUNNING, now)).exists()
        for rows in (plans, discoveries, OfficialRequest.objects.all())
    ):
        return True
    if shared_provider_pause_until(now) > now:
        return False
    published = Q(
        status=EpiasJobStatus.PENDING,
        available_at__lte=now,
        dispatched_at__gt=now - DISPATCH_RESERVATION,
    )
    return (
        plans.filter(published, delivery_days_open(now)).exists()
        or discoveries.filter(published).exists()
        or OfficialRequest.objects.filter(
            provider_pause_ended(now), status="pending", available_at__lte=now
        ).exists()
        or actionable_discovery(now)
        or actionable_official_collection(now)
    )


def _foreground_projection_open(now: datetime, lookahead: datetime) -> bool:
    candidates = list(
        EpiasCollectionJob.objects.filter(
            Q(requirement__status__in=ANSWERED) | Q(requirement__isnull=True, receipt__isnull=False),
            subscription__active=True,
            connection__enabled=True,
            connection_revision=F("connection__revision"),
            configuration_id=F("plant__current_configuration_id"),
            plant__region__tenant__is_internal=False,
        )
        .filter(
            holding(EpiasJobStatus.RUNNING, now)
            | Q(status=EpiasJobStatus.PENDING, available_at__lte=lookahead)
        )
        .select_related(
            "subscription__collection",
            "connection",
            "configuration",
            "plant__region",
            "requirement",
        )
    )
    if not candidates:
        return False
    return any(priority.foreground for priority in projection_priorities(candidates, now).values())


def live_work_open(now: datetime) -> bool:
    lookahead = now + LIVE_WORK_LOOKAHEAD
    return (
        method_slot_open(now, lookahead)
        or morning_opportunity_open(now, lookahead)
        or CollectionJob.objects.filter(
            holding(CollectionJobStatus.RUNNING, now)
            | Q(pk__in=ready_jobs(now).values("pk"))
            | Q(pk__in=ready_jobs(lookahead).values("pk")),
            endpoint=CollectionEndpoint.FORECASTS,
            binding__region__tenant__is_internal=False,
        ).exists()
        or MeterRequirement.objects.filter(period__collection__status="active")
        .filter(background=False)
        .filter(
            holding(EpiasJobStatus.RUNNING, now)
            | Q(pk__in=due_requirements(now).values("pk"))
            | Q(pk__in=due_requirements(lookahead).values("pk"))
        )
        .exists()
        or _foreground_projection_open(now, lookahead)
        or _official_schedule_work(now)
        or ready_calibrations(lookahead).filter(plant__region__tenant__is_internal=False).exists()
        or CalibrationRun.objects.filter(
            holding(CalibrationStatus.RUNNING, now), plant__region__tenant__is_internal=False
        ).exists()
    )


def live_priority(now: datetime) -> bool:
    return in_update_window(now) or live_work_open(now)

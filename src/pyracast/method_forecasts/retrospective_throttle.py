from datetime import datetime

from django.db.models import Q

from pyracast.background.deadlines import ACTORS, DISPATCH_RESERVATION
from pyracast.background.lease import holding
from pyracast.forecasts.jobs.ready import ready_jobs
from pyracast.forecasts.models import CollectionEndpoint, CollectionJob, CollectionJobStatus
from pyracast.metering.market_admission import shared_provider_pause_until
from pyracast.metering.market_priority import (
    delivery_days_open,
    due,
    due_requirements,
)
from pyracast.metering.models import (
    EpiasJobStatus,
    MeterRequirement,
    OfficialScheduleJob,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_discovery import actionable_discovery
from pyracast.metering.official_schedule_runtime import actionable_official_collection
from pyracast.plants.models import CalibrationRun, CalibrationStatus
from pyracast.plants.training import pending_calibration_ids
from pyracast.update_clock import in_update_window

from .slots import method_slot_open

LIVE_WORK_LOOKAHEAD = ACTORS["compute_retrospective_unit"].longest_run


def _official_schedule_work(now: datetime) -> bool:
    if any(
        model.objects.filter(holding(EpiasJobStatus.RUNNING, now)).exists()
        for model in (OfficialScheduleJob, ScheduleDiscoveryJob)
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
        OfficialScheduleJob.objects.filter(published, delivery_days_open(now)).exists()
        or ScheduleDiscoveryJob.objects.filter(published).exists()
        or (ScheduleDiscoveryJob.objects.filter(due(now)).exists() and actionable_discovery(now))
        or (
            OfficialScheduleJob.objects.filter(due(now), delivery_days_open(now)).exists()
            and actionable_official_collection(now)
        )
    )


def live_work_open(now: datetime) -> bool:
    lookahead = now + LIVE_WORK_LOOKAHEAD
    return (
        method_slot_open(now, lookahead)
        or CollectionJob.objects.filter(
            holding(CollectionJobStatus.RUNNING, now)
            | Q(pk__in=ready_jobs(now).values("pk"))
            | Q(pk__in=ready_jobs(lookahead).values("pk")),
            endpoint=CollectionEndpoint.FORECASTS,
        ).exists()
        or MeterRequirement.objects.filter(period__collection__status="active")
        .filter(background=False)
        .filter(
            holding(EpiasJobStatus.RUNNING, now)
            | Q(pk__in=due_requirements(now).values("pk"))
            | Q(pk__in=due_requirements(lookahead).values("pk"))
        )
        .exists()
        or _official_schedule_work(now)
        or bool(pending_calibration_ids(now, limit=1))
        or bool(pending_calibration_ids(lookahead, limit=1))
        or CalibrationRun.objects.filter(holding(CalibrationStatus.RUNNING, now)).exists()
    )


def live_priority(now: datetime) -> bool:
    return in_update_window(now) or live_work_open(now)

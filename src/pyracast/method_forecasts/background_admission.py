from datetime import datetime
from enum import StrEnum

from django.db.models import Q, QuerySet

from pyracast.background.clock import Clock
from pyracast.background.deadlines import DISPATCH_RESERVATION, LEASE
from pyracast.background.lease import claimable, holding
from pyracast.hosted_weather.models import (
    WeatherFeed,
    WeatherFeedStatus,
    WeatherHistorySettings,
    monthly_history_limit,
)
from pyracast.metering.jobs import due_background_epias_jobs
from pyracast.metering.market_priority import LiveDue
from pyracast.metering.models import EpiasCollectionJob, EpiasJobStatus
from pyracast.plants.models import (
    Plant,
    ProductionImportJob,
    active_plant,
)
from pyracast.plants.models import (
    ProductionImportJobStatus as ImportStatus,
)
from pyracast.update_clock import in_update_window, update_windows

from .models import RetrospectiveUnit, UnitStatus
from .retrospective import due_units
from .retrospective_throttle import live_priority
from .weather_feeds import active_feeds
from .weather_history_spending import allowance_used, history_hold, hold_blocks


class BackgroundKind(StrEnum):
    PRODUCTION_IMPORT = "production_import"
    WEATHER = "weather"
    PRODUCTION = "production"
    PAST_DAY = "past_day"


def unit_in_flight(now: datetime, *, exclude: tuple[BackgroundKind, int] | None = None) -> bool:
    recently_dispatched = Q(dispatched_at__gt=now - DISPATCH_RESERVATION)
    units = RetrospectiveUnit.objects.filter(holding(UnitStatus.RUNNING, now) | recently_dispatched)
    production = EpiasCollectionJob.objects.filter(
        holding(EpiasJobStatus.RUNNING, now)
        | (recently_dispatched & Q(status=EpiasJobStatus.PENDING)),
        background=True,
    )
    weather = WeatherFeed.objects.filter(
        holding(WeatherFeedStatus.COLLECTING, now) | recently_dispatched
    )
    active = {
        BackgroundKind.PRODUCTION_IMPORT: ProductionImportJob.objects.filter(
            holding(ImportStatus.ANALYSING, now)
            | holding(ImportStatus.WRITING, now)
            | (recently_dispatched & Q(status__in=(ImportStatus.UPLOADED, ImportStatus.QUEUED)))
            | Q(fenced_until__gt=now)
        ),
        BackgroundKind.PAST_DAY: units,
        BackgroundKind.PRODUCTION: production,
        BackgroundKind.WEATHER: weather,
    }
    if exclude is not None:
        kind, identifier = exclude
        active[kind] = active[kind].exclude(pk=identifier)
    return any(rows.exists() for rows in active.values())


def quiet(now: datetime) -> bool:
    return not unit_in_flight(now) and not live_priority(now)


def quiet_for_planning(now: datetime) -> bool:
    return not update_windows(now, LEASE) and not live_priority(now)


def ready_weather(now: datetime) -> QuerySet[WeatherFeed]:
    return active_feeds().filter(
        Q(status=WeatherFeedStatus.ACTIVE) | claimable(WeatherFeedStatus.COLLECTING, now),
        Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now),
        Q(next_trial_at__isnull=True) | Q(next_trial_at__lte=now),
        Q(dispatched_at__isnull=True) | Q(dispatched_at__lte=now - DISPATCH_RESERVATION),
        next_work_at__lte=now,
        next_work_tier__in=(0, 1),
    )


def ready_production_imports(now: datetime) -> QuerySet[ProductionImportJob]:
    return ProductionImportJob.objects.defer("file_bytes", "refused_csv_gz").filter(
        active_plant("plant__"),
        Q(status__in=(ImportStatus.UPLOADED, ImportStatus.QUEUED))
        | claimable(ImportStatus.ANALYSING, now)
        | claimable(ImportStatus.WRITING, now),
        Q(fenced_until__isnull=True) | Q(fenced_until__lte=now),
        available_at__lte=now,
        expires_at__gt=now,
    )


def weather_allowed(now: datetime) -> bool:
    return not hold_blocks(history_hold(), now) and allowance_used(now) < monthly_history_limit(
        WeatherHistorySettings.objects.get(pk=1).calls_per_month
    )


def ordinary_background_due(now: datetime) -> bool:
    return (
        ready_production_imports(now).filter(plant__region__tenant__is_internal=False).exists()
        or due_background_epias_jobs(now).filter(plant__region__tenant__is_internal=False).exists()
        or due_units(now).filter(request__plant__region__tenant__is_internal=False).exists()
        or (ready_weather(now).exists() and weather_allowed(now))
    )


def may_claim_background(
    now: datetime, kind: BackgroundKind, job_id: int, *, extra_live_due: LiveDue | None = None
) -> bool:
    if (
        live_priority(now)
        or unit_in_flight(now, exclude=(kind, job_id))
        or (extra_live_due and extra_live_due(now, now + LEASE))
    ):
        return False
    if kind == BackgroundKind.WEATHER:
        return True
    if kind == BackgroundKind.PAST_DAY:
        internal = RetrospectiveUnit.objects.filter(
            pk=job_id, request__plant__region__tenant__is_internal=True
        ).exists()
    else:
        model = (
            ProductionImportJob if kind == BackgroundKind.PRODUCTION_IMPORT else EpiasCollectionJob
        )
        internal = model.objects.filter(pk=job_id, plant__region__tenant__is_internal=True).exists()
    return not internal or not ordinary_background_due(now)


def admit_production_import(job_id: int, now: datetime) -> bool:
    return may_claim_background(now, BackgroundKind.PRODUCTION_IMPORT, job_id)


def admit_production(job_id: int, now: datetime) -> bool:
    clock = Clock(now)
    return may_claim_background(now, BackgroundKind.PRODUCTION, job_id) and not in_update_window(
        clock.now()
    )


def mark_background_served(plant_id: int, now: datetime) -> None:
    Plant.objects.filter(pk=plant_id).update(last_background_served_at=now)

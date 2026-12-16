from datetime import datetime
from enum import StrEnum

from django.db.models import Q

from pyracast.background.clock import Clock
from pyracast.background.deadlines import DISPATCH_RESERVATION, LEASE
from pyracast.background.lease import holding
from pyracast.hosted_weather.models import WeatherHistoryLoad, WeatherHistoryStatus
from pyracast.metering.collection_models import MeterRequirement, RequirementState
from pyracast.plants.models import (
    Plant,
    ProductionImportJob,
)
from pyracast.plants.models import (
    ProductionImportJobStatus as ImportStatus,
)
from pyracast.update_clock import in_update_window, update_windows

from .models import RetrospectiveUnit, UnitStatus
from .retrospective_throttle import live_priority


class BackgroundKind(StrEnum):
    PRODUCTION_IMPORT = "production_import"
    WEATHER = "weather"
    PRODUCTION = "production"
    PAST_DAY = "past_day"


def unit_in_flight(now: datetime, *, exclude: tuple[BackgroundKind, int] | None = None) -> bool:
    recently_dispatched = Q(dispatched_at__gt=now - DISPATCH_RESERVATION)
    units = RetrospectiveUnit.objects.filter(holding(UnitStatus.RUNNING, now) | recently_dispatched)
    production = MeterRequirement.objects.filter(
        holding(RequirementState.RUNNING, now)
        | (recently_dispatched & Q(status=RequirementState.PENDING)),
        background=True,
    )
    weather = WeatherHistoryLoad.objects.filter(
        holding(WeatherHistoryStatus.LOADING, now) | recently_dispatched | Q(fenced_until__gt=now)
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


def may_claim_background(now: datetime, kind: BackgroundKind, job_id: int) -> bool:
    return not live_priority(now) and not unit_in_flight(now, exclude=(kind, job_id))


def admit_production_import(job_id: int, now: datetime) -> bool:
    return may_claim_background(now, BackgroundKind.PRODUCTION_IMPORT, job_id)


def admit_production(job_id: int, now: datetime) -> bool:
    clock = Clock(now)
    return may_claim_background(now, BackgroundKind.PRODUCTION, job_id) and not in_update_window(
        clock.now()
    )


def mark_background_served(plant_id: int, now: datetime) -> None:
    Plant.objects.filter(pk=plant_id).update(last_background_served_at=now)

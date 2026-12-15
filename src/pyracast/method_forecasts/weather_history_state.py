from datetime import datetime

from pyracast.accounts.models import Tenant
from pyracast.background.lease import release
from pyracast.hosted_weather.models import (
    OPEN_WEATHER_HISTORY_STATUSES,
    WeatherHistoryLoad,
    WeatherHistoryStatus,
)
from pyracast.plants.models import Plant
from pyracast.regions.models import Region


def lock_history_plant(
    tenant_id: int, region_id: int, plant_id: int, *, nowait: bool = False
) -> Plant | None:
    if (
        not Tenant.objects.select_for_update(no_key=True, nowait=nowait)
        .filter(pk=tenant_id)
        .exists()
    ):
        return None
    region = (
        Region.objects.select_for_update(nowait=nowait)
        .filter(pk=region_id, tenant_id=tenant_id)
        .first()
    )
    if region is None:
        return None
    plant = (
        Plant.objects.select_for_update(nowait=nowait).filter(pk=plant_id, region=region).first()
    )
    if plant is not None:
        plant.region = region
    return plant


PENDING_FIELDS = (
    "pending_attempt_token",
    "pending_attempt_trial",
    "pending_attempt_recheck",
    "pending_attempt_prev_trial_at",
)


def clear_pending(load: WeatherHistoryLoad) -> None:
    load.pending_attempt_token = None
    load.pending_attempt_trial = False
    load.pending_attempt_recheck = False
    load.pending_attempt_prev_trial_at = None


def cancel_load(load: WeatherHistoryLoad, now: datetime) -> None:
    if load.status not in OPEN_WEATHER_HISTORY_STATUSES:
        return
    if load.lease_expires_at is not None and load.lease_expires_at > now:
        load.fenced_token = load.lease_token
        load.fenced_until = load.lease_expires_at
    clear_pending(load)
    release(load)
    load.dispatched_at = None
    load.status = WeatherHistoryStatus.CANCELLED
    load.finished_at = now
    load.save(
        update_fields=(
            *PENDING_FIELDS,
            "status",
            "finished_at",
            "fenced_token",
            "fenced_until",
            "lease_token",
            "lease_expires_at",
            "dispatched_at",
        )
    )


def cancel_region_weather_loads(region_id: int, now: datetime) -> None:
    loads = (
        WeatherHistoryLoad.objects.select_for_update(of=("self",))
        .filter(plant__region_id=region_id, status__in=OPEN_WEATHER_HISTORY_STATUSES)
        .order_by("pk")
    )
    for load in loads:
        cancel_load(load, now)

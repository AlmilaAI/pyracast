from pyracast.accounts.models import Tenant
from pyracast.hosted_weather.models import (
    WeatherFeed,
)
from pyracast.plants.models import Plant
from pyracast.regions.models import Region


def lock_history_plant(
    tenant_id: int, region_id: int, plant_id: int, *, nowait: bool = False
) -> Plant | None:
    tenant = (
        Tenant.objects.select_for_update(no_key=True, nowait=nowait).filter(pk=tenant_id).first()
    )
    if tenant is None:
        return None
    region = (
        Region.objects.select_for_update(nowait=nowait)
        .filter(pk=region_id, tenant_id=tenant_id)
        .first()
    )
    if region is None:
        return None
    region.tenant = tenant
    plant = (
        Plant.objects.select_for_update(nowait=nowait).filter(pk=plant_id, region=region).first()
    )
    if plant is not None:
        plant.region = region
    return plant


PENDING_FIELDS = (
    "pending_attempt_token",
    "pending_attempt_bucket",
    "pending_attempt_trial",
    "pending_attempt_recheck",
    "pending_attempt_prev_trial_at",
)


def clear_pending(feed: WeatherFeed) -> None:
    feed.pending_attempt_token = None
    feed.pending_attempt_bucket = ""
    feed.pending_attempt_trial = False
    feed.pending_attempt_recheck = False
    feed.pending_attempt_prev_trial_at = None

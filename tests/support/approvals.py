from datetime import datetime
from typing import Literal

from django.contrib.auth.models import User

from pyracast.hosted_weather.models import WeatherHistoryHold, WeatherHistorySettings
from pyracast.method_forecasts.weather_feeds import open_feeds_for_approval
from pyracast.plants.approval import Approval, ApprovalHook, ReviewedMarketCode, ReviewSnapshot
from pyracast.plants.approval import approve_region as approve


def approve_region(
    actor: User,
    region_id: int,
    binding_id: int | None,
    now: datetime,
    *,
    seen: ReviewSnapshot | None = None,
    credential_revision: int | None = None,
    verified_market_code: ReviewedMarketCode | Literal[False] | None,
    on_approved: ApprovalHook = open_feeds_for_approval,
) -> Approval:
    # Transactional tests flush the two singletons seeded by the weather migration.
    WeatherHistorySettings.objects.get_or_create(pk=1)
    WeatherHistoryHold.objects.get_or_create(pk=1)
    return approve(
        actor,
        region_id,
        binding_id,
        now,
        seen=seen,
        credential_revision=credential_revision,
        verified_market_code=verified_market_code,
        on_approved=on_approved,
    )

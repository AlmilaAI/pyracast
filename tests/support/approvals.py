from datetime import datetime
from typing import Literal

from django.contrib.auth.models import User

from pyracast.hosted_weather.models import WeatherHistorySettings
from pyracast.method_forecasts.weather_feeds import open_feeds_for_approval
from pyracast.plants.approval import (
    ApprovalHook,
    CheckedDocument,
    ReviewedMarketCode,
    ReviewSnapshot,
)
from pyracast.plants.approval import approve_region as approve


def approve_region(
    actor: User,
    region_id: int,
    now: datetime,
    *,
    seen: ReviewSnapshot | None = None,
    verified_market_code: ReviewedMarketCode | Literal[False] | None,
    checked_document: CheckedDocument | None = None,
    on_approved: ApprovalHook = open_feeds_for_approval,
) -> bool:
    # Transactional tests flush the limits seeded by the weather migration.
    WeatherHistorySettings.objects.get_or_create(pk=1)
    return approve(
        actor,
        region_id,
        now,
        seen=seen,
        verified_market_code=verified_market_code,
        checked_document=checked_document,
        on_approved=on_approved,
    )

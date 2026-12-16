from datetime import datetime
from zoneinfo import ZoneInfo

from django.db.models import Case, OuterRef, QuerySet, Subquery, Value, When

from pyracast.hosted_weather.contracts import feed_contract_sha256
from pyracast.hosted_weather.models import (
    WeatherFeed,
    WeatherFeedStatus,
    WeatherHistorySettings,
    WeatherPoint,
    WeatherPointSpend,
)
from pyracast.hosted_weather.plan import forward_boundary
from pyracast.hosted_weather.points import coordinate_decimal, coordinate_decimal_sql
from pyracast.openmeteo.access import Mode
from pyracast.plants.models import Plant
from pyracast.regions.models import Region
from pyracast.update_clock import qualified_zone

from .weather_feed_planning import count_remaining_entry
from .weather_history_eligibility import (
    ANNUAL_WINDOW,
    history_capacity,
    method_served_at_approved_location,
)
from .weather_history_spending import month_start
from .weather_history_state import PointFields as PointFields
from .weather_history_state import active_feeds as active_feeds
from .weather_history_state import point_fields as point_fields
lazy from .weather_extension_discovery import admit_plant


def current_point_feeds() -> QuerySet[WeatherFeed]:
    newest = (
        WeatherFeed.objects.filter(
            latitude=OuterRef("latitude"), longitude=OuterRef("longitude"), mode=Mode.PAID
        )
        .alias(
            priority=Case(
                When(contract_sha256=feed_contract_sha256(Mode.PAID), then=Value(0)),
                default=Value(1),
            )
        )
        .order_by("priority", "-pk")
        .values("pk")[:1]
    )
    return WeatherFeed.objects.filter(mode=Mode.PAID, pk=Subquery(newest))


def qualifying_feed_site(plant: Plant, now: datetime) -> bool:
    return not plant.region.tenant.is_internal and technically_qualifying_feed_site(plant, now)


def ordinary_qualifying_point_exists(point: WeatherPoint, now: datetime) -> bool:
    plants = (
        Plant.objects.active()
        .filter(region__tenant__is_internal=False)
        .alias(
            lat=coordinate_decimal_sql("region__latitude"),
            lon=coordinate_decimal_sql("region__longitude"),
        )
        .filter(lat=point.latitude, lon=point.longitude)
        .select_related("region", "current_configuration")
    )
    return any(technically_qualifying_feed_site(plant, now) for plant in plants.iterator())


def technically_qualifying_feed_site(plant: Plant, now: datetime) -> bool:
    region = plant.region
    config = plant.current_configuration
    return bool(
        region.deleted_at is None
        and qualified_zone(region.timezone)
        and method_served_at_approved_location(plant, region)
        and config
        and config.timezone == region.timezone
        and history_capacity(plant, now.astimezone(ZoneInfo(region.timezone)).date(), config)
    )


def new_feed(point: PointFields, zone: str, now: datetime) -> WeatherFeed:
    today = now.astimezone(ZoneInfo(zone)).date()
    return WeatherFeed(
        **point,
        contract_sha256=feed_contract_sha256(Mode.PAID),
        timezone=zone,
        opened_at=now,
        entry_first_day=today - ANNUAL_WINDOW,
        entry_until_day=today,
        forward_cursor=now,
        next_work_at=now,
        next_work_tier=0,
    )


def _carry(feed: WeatherFeed, previous: WeatherFeed, now: datetime) -> None:
    feed.stop_generation = previous.stop_generation
    feed.no_data_count = previous.no_data_count
    feed.next_trial_at = previous.next_trial_at
    if previous.next_attempt_at and previous.next_attempt_at > now:
        feed.next_attempt_at = previous.next_attempt_at
    if previous.repair_limit_month == month_start(now):
        feed.repair_limit_month = previous.repair_limit_month
    if previous.status == WeatherFeedStatus.STOPPED:
        feed.status = previous.status
        feed.stop_reason = previous.stop_reason
        feed.stopped_at = previous.stopped_at
        feed.failures = previous.failures
        feed.next_work_at = feed.next_work_tier = None
    else:
        wake = forward_boundary(now)[1] if feed.entry_limit_reached else now
        feed.next_work_at = max(wake, feed.next_trial_at or wake, feed.next_attempt_at or wake)
    if previous.pending_attempt_token:
        feed.pending_attempt_token = previous.pending_attempt_token
        feed.pending_attempt_is_extension = previous.pending_attempt_is_extension
        feed.pending_attempt_bucket = previous.pending_attempt_bucket
        feed.pending_attempt_recheck = previous.pending_attempt_recheck
        feed.pending_attempt_trial = previous.pending_attempt_trial
        feed.pending_attempt_prev_trial_at = previous.pending_attempt_prev_trial_at


def ensure_weather_feed(
    latitude: float,
    longitude: float,
    zone: str,
    now: datetime,
    *,
    nowait: bool = False,
    defer_entry_count: bool = False,
) -> WeatherFeed:
    point = PointFields(
        latitude=coordinate_decimal(latitude),
        longitude=coordinate_decimal(longitude),
        mode=Mode.PAID,
    )
    current = active_feeds().filter(**point)
    if feed := current.first():
        return feed
    older = list(
        WeatherFeed.objects.select_for_update(nowait=nowait).filter(**point).order_by("pk")
    )
    if feed := current.first():
        return feed
    fresh = new_feed(point, older[-1].timezone if older else zone, now)
    if older:
        spend = WeatherPointSpend.objects.select_for_update(nowait=nowait).get(**point)
        fresh.entry_limit_reached = (
            spend.entry_calls >= WeatherHistorySettings.objects.get(pk=1).calls_per_point_entry
        )
        _carry(fresh, older[-1], now)
    if not defer_entry_count:
        fresh.entry_remaining_items = count_remaining_entry(fresh, now)
    WeatherFeed.objects.bulk_create([fresh], ignore_conflicts=True)
    WeatherPointSpend.objects.bulk_create([WeatherPointSpend(**point)], ignore_conflicts=True)
    return current.get()


def open_feeds_for_approval(region: Region, plants: tuple[Plant, ...], now: datetime) -> None:
    if any(qualifying_feed_site(plant, now) for plant in plants):
        ensure_weather_feed(region.latitude, region.longitude, region.timezone, now)
        for plant in plants:
            admit_plant(plant, now)

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from django.db.models import Count, OuterRef, Q, QuerySet, Subquery
from django.db.models.functions import Coalesce

from pyracast.hosted_weather.capacity import (
    account_refusal,
    capacity,
    estimated_weight,
    history_guard,
    item_spec,
    weather_credential_condition,
)
from pyracast.hosted_weather.models import (
    DEFAULT_HISTORY_MONTHLY_CALLS,
    DEFAULT_HISTORY_POINT_ENTRY_CALLS,
    DEFAULT_HISTORY_POINT_REPAIR_CALLS,
    HISTORY_NO_DATA_THRESHOLD,
    WeatherFeed,
    WeatherFeedStatus,
    WeatherHistorySettings,
    WeatherPointRepairAllowance,
    WeatherPointSpend,
    WeatherService,
)
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.openmeteo.access import Mode
from pyracast.plants.approval import Declarations
from pyracast.plants.models import Plant, PlantConfiguration
from pyracast.update_clock import qualified_zone

from .weather_feed_planning import feed_plan
from .weather_feeds import (
    PointFields,
    active_feeds,
    current_point_feeds,
    new_feed,
    qualifying_feed_site,
)
from .weather_history_eligibility import history_capacity
from .weather_history_planning import quote_weather_history
from .weather_history_spending import allowance_used, month_start, next_month_start

ACCESS_REFUSED = "provider_access_denied"


@dataclass(frozen=True)
class WeatherHistoryBudget:
    calls_per_point_entry: int
    calls_per_point_repair_month: int
    calls_per_month: int
    calls_used: int
    resets_at: datetime

    @property
    def remaining(self) -> int:
        return max(0, self.calls_per_month - self.calls_used)


def history_budget(now: datetime) -> WeatherHistoryBudget:
    limits = (
        WeatherHistorySettings.objects.filter(pk=1)
        .values_list("calls_per_point_entry", "calls_per_point_repair_month", "calls_per_month")
        .first()
    )
    entry, repair, month = limits or (
        DEFAULT_HISTORY_POINT_ENTRY_CALLS,
        DEFAULT_HISTORY_POINT_REPAIR_CALLS,
        DEFAULT_HISTORY_MONTHLY_CALLS,
    )
    service = WeatherService.objects.select_related("active_terms").get(mode="paid")
    guard = min(month, history_guard(service.active_terms)) if service.active_terms else 0
    return WeatherHistoryBudget(entry, repair, guard, allowance_used(now), next_month_start(now))


def weather_counts(conditions: dict[str, Q]) -> dict[str, int]:
    # The service row makes the incident count independent of whether any feeds remain.
    points = current_point_feeds().order_by().values("mode")
    counts = {
        name: Coalesce(Subquery(points.filter(condition).annotate(n=Count("pk")).values("n")), 0)
        for name, condition in conditions.items()
    }
    service = WeatherService.objects.annotate(
        open_incidents=Count("weatherincident", filter=Q(weatherincident__status="open")),
        **counts,
    ).get(mode="paid")
    result = {name: int(getattr(service, name)) for name in conditions}
    result["weather_history_stopped"] = (
        result.get("weather_history_stopped", 0)
        + int(service.open_incidents)
        + int(bool(weather_credential_condition(service)))
    )
    return result


def attention_conditions(now: datetime) -> dict[str, Q]:
    return {
        "weather_history_stopped": Q(status=WeatherFeedStatus.STOPPED),
        "weather_history_no_data": Q(
            no_data_count=HISTORY_NO_DATA_THRESHOLD, next_trial_at__isnull=False
        ),
        "weather_history_load_limit": Q(
            status__in=(WeatherFeedStatus.ACTIVE, WeatherFeedStatus.COLLECTING)
        )
        & (Q(entry_limit_reached=True) | Q(repair_limit_month=month_start(now))),
    }


def attention_points(now: datetime, issue: str) -> QuerySet[WeatherFeed]:
    conditions = attention_conditions(now)
    point = dict(
        latitude=OuterRef("latitude"), longitude=OuterRef("longitude"), mode=OuterRef("mode")
    )
    return (
        current_point_feeds()
        .filter(conditions.get(issue, Q(*conditions.values(), _connector=Q.OR)))
        .annotate(
            entry_calls=Subquery(WeatherPointSpend.objects.filter(**point).values("entry_calls")),
            repair_calls=Subquery(
                WeatherPointRepairAllowance.objects.filter(**point, month=month_start(now)).values(
                    "calls"
                )
            ),
        )
        .order_by("latitude", "longitude")
    )


def _point(plant: Plant) -> PointFields:
    return PointFields(
        latitude=coordinate_decimal(plant.region.latitude),
        longitude=coordinate_decimal(plant.region.longitude),
        mode=Mode.PAID,
    )


@dataclass(frozen=True)
class WeatherEstimate:
    active: bool
    calls: int
    spent: int
    weight: Decimal = Decimal(0)
    notice: str = ""
    rolling: bool = False
    protected: bool = False


def initial_requests(shown: Declarations, now: datetime) -> WeatherEstimate | None:
    for plant, record in shown:
        zone = plant.region.timezone
        if (
            not record
            or not qualified_zone(zone)
            or (
                isinstance(record, PlantConfiguration)
                and record.region_revision == plant.region.revision
                and record.timezone != zone
            )
            or not history_capacity(plant, now.astimezone(ZoneInfo(zone)).date(), record)
        ):
            continue
        point = _point(plant)
        service = WeatherService.objects.select_related("active_terms").get(mode="paid")
        terms = service.active_terms
        if not terms:
            return None
        if active_feeds().filter(**point).exists():
            return WeatherEstimate(True, 0, 0)
        plan = feed_plan(new_feed(point, zone, now), now)
        costs = [
            estimated_weight(terms, item_spec(work.item.kind))
            for work in plan.outstanding
            if work.priority in {1, 2} and work.available_at and work.available_at <= now
        ]
        spent = (
            WeatherPointSpend.objects.filter(**point).values_list("entry_calls", flat=True).first()
        )
        room = capacity(service, terms, now)
        weight = sum(costs, Decimal(0))
        return WeatherEstimate(
            False,
            len(costs),
            spent or 0,
            weight,
            account_refusal(service),
            room.rolling,
            weight > room.other or weight + room.history_weight > room.guard,
        )
    return None


type PreparationState = Literal[
    "queued",
    "loading",
    "next_attempt",
    "waiting",
    "entry_limit",
    "repair_limit",
    "month_limit",
    "stopped",
    "ready",
    "partial",
    "not_needed",
]


@dataclass(frozen=True)
class WeatherHistoryProgress:
    state: PreparationState
    total: int = 0
    ready: int = 0
    awaiting_recheck: int = 0
    available_at: datetime | None = None
    stop_reason: str = ""
    tripped: bool = False


def weather_history_progress(plant: Plant | None, now: datetime) -> WeatherHistoryProgress:
    if not plant or not qualifying_feed_site(plant, now):
        return WeatherHistoryProgress("not_needed")
    quote = quote_weather_history(plant, now)
    feed = current_point_feeds().filter(**_point(plant)).first()
    service = WeatherService.objects.get(mode="paid")

    def progress(
        state: PreparationState, at: datetime | None = None, reason: str = ""
    ) -> WeatherHistoryProgress:
        return WeatherHistoryProgress(
            state,
            quote.total,
            quote.ready,
            quote.awaiting_recheck,
            at,
            reason,
            bool(feed and feed.next_trial_at),
        )

    if reason := account_refusal(service):
        return progress("stopped", reason=reason)
    if feed is None:
        return progress("queued")
    if feed.status == WeatherFeedStatus.STOPPED:
        return progress("stopped", reason=feed.stop_reason)
    if feed.entry_limit_reached:
        return progress("entry_limit")
    if feed.repair_limit_month == month_start(now):
        return progress("repair_limit")
    if quote.ready == quote.total:
        return progress("waiting" if quote.waiting or not quote.total else "ready")
    if (
        feed.status == WeatherFeedStatus.COLLECTING
        and feed.lease_expires_at
        and feed.lease_expires_at > now
    ):
        return progress("loading")
    if not quote.planned and not quote.deferred_until:
        return progress("partial")
    budget = history_budget(now)
    if not budget.remaining:
        return progress("month_limit", budget.resets_at)
    due = max(
        value
        for value in (
            now,
            feed.next_attempt_at,
            feed.next_trial_at,
            service.rate_limited_until,
            None if quote.planned else quote.deferred_until,
        )
        if value
    )
    return progress("next_attempt", due) if due > now else progress("queued")


def attention_context(now: datetime, issue: str) -> dict[str, object]:
    return {
        "pending_review": WeatherHistorySettings.objects.filter(
            monthly_guard_review__in=("seeded_default", "pending_review")
        ).exists(),
        "weather_hold": account_refusal(WeatherService.objects.get(mode="paid")),
        "weather_points": attention_points(now, issue),
        "weather_month": month_start(now),
    }

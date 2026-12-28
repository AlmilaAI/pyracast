from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

from django.db.models import (
    BooleanField,
    Count,
    ExpressionWrapper,
    Min,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
)
from django.db.models.functions import Coalesce

from pyracast.hosted_weather.capacity import (
    history_guard,
    weather_credential_condition,
)
from pyracast.hosted_weather.incidents import RETURNING_REFUSALS, closed_by_itself
from pyracast.hosted_weather.models import (
    DEFAULT_HISTORY_MONTHLY_CALLS,
    DEFAULT_HISTORY_POINT_ENTRY_CALLS,
    DEFAULT_HISTORY_POINT_REPAIR_CALLS,
    HISTORY_NO_DATA_THRESHOLD,
    HostedRunRecheck,
    WeatherExtensionStatus,
    WeatherFeed,
    WeatherFeedStatus,
    WeatherHistorySettings,
    WeatherPointRepairAllowance,
    WeatherPointSpend,
    WeatherService,
)
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.hosted_weather.rechecks import set_aside_items
from pyracast.hosted_weather.roads import (
    HISTORY_ENDPOINT,
    open_road,
    primary_road,
    weather_refusal,
)
from pyracast.openmeteo.access import Mode, Road
from pyracast.plants.approval import Declarations
from pyracast.plants.models import Plant
from pyracast.regions.models import RegionLocationChangeRequest

from .feed_ranks import silent_points
from .weather_extension_discovery import admitted_spans
from .weather_extension_estimate import PointExtensionEstimate, estimate_point_weather
from .weather_extension_planning import archive_floors, extension_plan
from .weather_extension_preview import WeatherEstimate
from .weather_extension_preview import initial_requests as extension_estimate
from .weather_feed_planning import Work, ordinary_repairs
from .weather_feeds import (
    PointFields,
    active_feeds,
    current_point_feeds,
    point_fields,
    qualifying_feed_site,
    technically_qualifying_feed_site,
)
from .weather_history_attempts import unanswered_reason
from .weather_history_planning import quote_weather_history
from .weather_history_spending import allowance_used, month_start, next_month_start
from .weather_resumption import probing

SET_ASIDE_SHOWN = 20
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
    road = primary_road(Mode.PAID)
    service = WeatherService.objects.select_related("active_terms").get(mode=road)
    guard = min(month, history_guard(service.active_terms)) if service.active_terms else 0
    used = allowance_used(now, road)
    return WeatherHistoryBudget(entry, repair, guard, used, next_month_start(now))


@dataclass(frozen=True, slots=True)
class WeatherCountSplit:
    counts: dict[str, int]
    closed_refusal_alert: int
    open_stopped_since: datetime | None = None


def weather_count_split(conditions: dict[str, Q], now: datetime) -> WeatherCountSplit:
    # The service row makes the incident count independent of whether any feeds remain.
    points = current_point_feeds().order_by().values("mode")
    counts = {
        name: Coalesce(Subquery(points.filter(condition).annotate(n=Count("pk")).values("n")), 0)
        for name, condition in conditions.items()
    }
    stopped_since = Subquery(
        points.filter(status=WeatherFeedStatus.STOPPED)
        .annotate(earliest=Min("stopped_at"))
        .values("earliest")
    )
    closings = closed_by_itself(OuterRef("pk"), now).order_by().values("service")
    services = {
        row.mode: row
        for row in WeatherService.objects.filter(mode__in=(Road.PAID, Road.FREE)).annotate(
            open_incidents=Count("weatherincident", filter=Q(weatherincident__status="open")),
            open_incident_since=Min(
                "weatherincident__opened_at", filter=Q(weatherincident__status="open")
            ),
            stopped_feed_since=stopped_since,
            closings=Coalesce(Subquery(closings.annotate(n=Count("pk")).values("n")), 0),
            **counts,
        )
    }
    paid = services[Road.PAID]
    service = paid if paid.in_use else services[Road.FREE]
    result = {name: int(getattr(service, name)) for name in conditions}
    condition = weather_credential_condition(service)
    closed_refusal_alert = int(service.closings >= RETURNING_REFUSALS)
    result["weather_history_stopped"] = (
        result.get("weather_history_stopped", 0)
        + int(service.open_incidents)
        + closed_refusal_alert
        + int(bool(condition))
    )
    closed = service.open_incidents or condition
    result["weather_without_access"] = int(bool(closed and weather_refusal(Mode.PAID)))
    onsets = [
        at for at in (service.open_incident_since, service.stopped_feed_since) if at is not None
    ]
    return WeatherCountSplit(result, closed_refusal_alert, min(onsets) if onsets else None)


def weather_counts(conditions: dict[str, Q], now: datetime) -> dict[str, int]:
    return weather_count_split(conditions, now).counts


def attention_conditions(now: datetime) -> dict[str, Q]:
    return {
        # Told of the account as a whole; no single point has it.
        "weather_without_access": Q(pk__isnull=True),
        "weather_history_stopped": Q(status=WeatherFeedStatus.STOPPED) | probing(now),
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
            silent=ExpressionWrapper(silent_points(), output_field=BooleanField()),
            entry_calls=Subquery(WeatherPointSpend.objects.filter(**point).values("entry_calls")),
            repair_calls=Subquery(
                WeatherPointRepairAllowance.objects.filter(**point, month=month_start(now)).values(
                    "calls"
                )
            ),
        )
        .order_by("silent", "latitude", "longitude")
    )


def _point(plant: Plant) -> PointFields:
    return PointFields(
        latitude=coordinate_decimal(plant.region.latitude),
        longitude=coordinate_decimal(plant.region.longitude),
        mode=Mode.PAID,
    )


@dataclass(frozen=True)
class InternalWeatherEstimate:
    active: bool
    calls: int = 0
    spent: int = 0


def initial_requests(
    shown: Declarations, now: datetime, *, move: RegionLocationChangeRequest | None = None
) -> WeatherEstimate | InternalWeatherEstimate | None:
    estimate = extension_estimate(shown, now, move=move)
    if not estimate or not shown[0][0].region.tenant.is_internal:
        return estimate
    target = move or shown[0][0].region
    active = (
        estimate.active
        and active_feeds()
        .filter(
            latitude=coordinate_decimal(target.latitude),
            longitude=coordinate_decimal(target.longitude),
        )
        .exclude(status=WeatherFeedStatus.STOPPED)
        .exists()
    )
    return InternalWeatherEstimate(active)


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
    if not plant or not technically_qualifying_feed_site(plant, now):
        return WeatherHistoryProgress("not_needed")
    feed = current_point_feeds().filter(**_point(plant)).first()
    if plant.region.tenant.is_internal and (
        feed is None or feed.status == WeatherFeedStatus.STOPPED
    ):
        return WeatherHistoryProgress("not_needed")
    service = WeatherService.objects.get(mode=open_road(Mode.PAID, HISTORY_ENDPOINT, now))
    quote = quote_weather_history(plant, now, first_floor=feed.entry_first_day if feed else None)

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

    if reason := weather_refusal(Mode.PAID):
        return progress("stopped", reason=reason)
    if feed is None:
        return progress("queued")
    if feed.status == WeatherFeedStatus.STOPPED:
        return progress("stopped", reason=feed.stop_reason)
    if feed.entry_limit_reached:
        return progress("entry_limit")
    if feed.repair_limit_month == month_start(now):
        return progress("repair_limit", next_month_start(now))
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


def earlier_progress(plant: Plant | None, now: datetime) -> PointExtensionEstimate | None:
    if not plant or not qualifying_feed_site(plant, now):
        return None
    estimate = estimate_point_weather(_point(plant), now)
    return estimate if estimate.days_wanted else None


def extension_progress_groups(
    now: datetime,
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    attention: list[dict[str, object]] = []
    waiting: list[dict[str, object]] = []
    for spend in WeatherPointSpend.objects.filter(
        extension_revision__gt=0, extension_complete_at__isnull=True
    ).order_by("latitude", "longitude"):
        point = point_fields(spend)
        feed = active_feeds().filter(**point).first()
        if feed:
            estimate = estimate_point_weather(point, now)
            passive = (
                estimate.eta_reason == "unverified"
                and not estimate.marginal_calls
                and not estimate.days_failed
                and not spend.extension_next_trial_at
            )
            rows = waiting if passive else attention
            rows.append({"feed": feed, "spend": spend, "estimate": estimate})
    return attention, waiting


type Span = tuple[str, str, datetime]


def _span(item: HistoryItem) -> Span:
    return item.model, item.kind, item.window.start


@dataclass(frozen=True)
class RepairHold:
    """What keeps the repairs of a point from being asked for, whenever each is due."""

    now: datetime
    stop_reason: str
    repair_limit_month: date | None
    month_spent: bool

    def wait(self, work: Work) -> WeatherHistoryProgress:
        due = work.due or self.now
        resumes = next_month_start(self.now)
        if self.stop_reason:
            return WeatherHistoryProgress("stopped", stop_reason=self.stop_reason)
        if due < resumes and self.repair_limit_month == month_start(self.now):
            return WeatherHistoryProgress("repair_limit", available_at=resumes)
        if due < resumes and self.month_spent:
            return WeatherHistoryProgress("month_limit", available_at=resumes)
        if due > self.now:
            return WeatherHistoryProgress("next_attempt", available_at=due)
        return WeatherHistoryProgress("queued")


def _point_repairs(feed: WeatherFeed, now: datetime) -> dict[Span, WeatherHistoryProgress]:
    """What each repair the point still needs waits for."""
    point = point_fields(feed)
    spend = WeatherPointSpend.objects.get(**point)
    month_spent = not history_budget(now).remaining
    feed_stop = weather_refusal(Mode.PAID) or (
        feed.stop_reason if feed.status == WeatherFeedStatus.STOPPED else ""
    )
    earlier_stop = feed_stop or (
        spend.extension_stop_reason
        if spend.extension_status == WeatherExtensionStatus.STOPPED
        else ""
    )
    ordinary = RepairHold(
        now,
        stop_reason=feed_stop,
        repair_limit_month=feed.repair_limit_month,
        month_spent=month_spent,
    )
    earlier = RepairHold(
        now,
        stop_reason=earlier_stop,
        repair_limit_month=spend.extension_repair_limit_month,
        month_spent=month_spent or spend.extension_monthly_blocked_month == month_start(now),
    )
    plan = extension_plan(feed, admitted_spans(point), now, archive_floors(feed.mode))
    return {_span(work.item): earlier.wait(work) for work in plan.work} | {
        _span(work.item): ordinary.wait(work) for work in ordinary_repairs(feed, now)
    }


@dataclass(frozen=True)
class SetAsideSpan:
    item: HostedRunRecheck
    stop: str
    wait: WeatherHistoryProgress


def set_aside_spans(now: datetime) -> list[SetAsideSpan]:
    """Spans with bad answers until they are answered or no plant needs them any more."""
    items = list(set_aside_items())
    points = {(item.latitude, item.longitude) for item in items}
    repairs = {
        (*point, *span): wait
        for feed in active_feeds()
        if (point := (feed.latitude, feed.longitude)) in points
        for span, wait in _point_repairs(feed, now).items()
    }
    return [
        SetAsideSpan(item, unanswered_reason(item.last_validated_outcome), wait)
        for item in items
        if (
            wait := repairs.get(
                (item.latitude, item.longitude, item.model, item.kind, item.first_hour)
            )
        )
    ]


def _set_aside(now: datetime, issue: str) -> dict[str, object]:
    if issue:
        return {}
    spans = set_aside_spans(now)
    return {"set_aside_spans": spans[:SET_ASIDE_SHOWN], "set_aside_count": len(spans)}


def attention_context(now: datetime, issue: str) -> dict[str, object]:
    attention, waiting = extension_progress_groups(now) if not issue else ([], [])
    return {
        "pending_review": WeatherHistorySettings.objects.filter(
            monthly_guard_review__in=("seeded_default", "pending_review")
        ).exists(),
        "weather_hold": weather_refusal(Mode.PAID),
        "weather_points": attention_points(now, issue),
        "extension_attention": attention,
        "extension_waiting": waiting,
        "weather_month": month_start(now),
        **_set_aside(now, issue),
    }

"""What the console's first page says: today's customer mail, what only we can do, and what ends
by itself and about when."""

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from django.db.models import BooleanField, Count, ExpressionWrapper, Min, Q, QuerySet, Value
from django.urls import reverse
from django.utils.translation import gettext as _

from pyracast.hosted_weather.models import HostedRun, WeatherFeedStatus
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import EpiasCollectionJob, EpiasJobStatus
from pyracast.method_forecasts.readiness import not_forecast_yet_plants
from pyracast.method_forecasts.weather_feeds import current_point_feeds
from pyracast.method_forecasts.weather_history_progress import history_budget
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationDeliveryStatus,
    PreparedMessageKind,
)
from pyracast.notifications.regular_plan import sending_since
from pyracast.notifications.scheduler import running_schedules
from pyracast.notifications.send_window import regular_slot
from pyracast.orchestration.delivery_health import Window, check, listed
from pyracast.orchestration.waiting_steps import CHECK_KEY
from pyracast.plants.capacity import local_day
from pyracast.plants.layout import layout_filters, with_latest_capacity_id
from pyracast.plants.models import Plant, active_plant
from pyracast.platform_admin.health import (
    MARKET_UNREAD,
    HealthCheck,
    HealthSummary,
    PlantLink,
    presented_with_silent,
    titled,
)
from pyracast.platform_admin.plant_names import first_plant_name
from pyracast.regions.customer_order import customer_regions, mailed_regions
from pyracast.regions.models import RegionStatus
from pyracast.regions.zones import ISTANBUL_ZONE

# The regular email is out within ten minutes of its send time.
MAIL_OUT_WITHIN = timedelta(minutes=10)
# Loading comes in bursts: the slower of the day's and the last hours' pace gives the day.
PACE_WINDOW = timedelta(days=1)
PACE_RECENT = timedelta(hours=6)
# Under two hours of work tell no pace.
PACE_AT_LEAST = timedelta(hours=2)
# Runs younger than this are the forecasts' own, not history being loaded.
HISTORY_AGE = timedelta(days=3)
NAMES_SHOWN = 3

_OPEN_MAIL = (
    NotificationDeliveryStatus.PENDING,
    NotificationDeliveryStatus.RETRY,
    NotificationDeliveryStatus.SENDING,
)


def plant_url(region_id: int) -> str:
    return reverse("admin:workspace_plant", args=(region_id,))


@dataclass(frozen=True)
class MailToday:
    planned: int
    gone: int
    sent_at: datetime | None
    due_at: datetime | None
    missing: tuple[PlantLink, ...]
    without_forecast: tuple[PlantLink, ...]
    partial: tuple[PlantLink, ...]


@dataclass
class _Mail:
    gone: list[datetime]
    due: list[datetime]
    missing: list[PlantLink]
    without_forecast: list[PlantLink]
    partial: list[PlantLink]


def _file(found: _Mail, row: Any, now: datetime) -> None:
    status = NotificationDeliveryStatus(row["status"])
    link = PlantLink(row["plant_name"], plant_url(row["schedule__region_id"]))
    if status == NotificationDeliveryStatus.SENT:
        found.gone.append(row["sent_at"])
        if row["forecast_kind"] == PreparedMessageKind.UNAVAILABLE:
            found.without_forecast.append(link)
        elif row["forecast_complete"] is False:
            found.partial.append(link)
    elif status in _OPEN_MAIL and now < row["scheduled_for"] + MAIL_OUT_WITHIN:
        found.due.append(row["scheduled_for"])
    else:
        late = status in _OPEN_MAIL
        found.missing.append(replace(link, note=_("Late") if late else str(status.label)))


def mail_today(now: datetime) -> MailToday:
    """The regular emails of today to customers: the planned ones, and those still to plan."""
    today = local_day(now, ISTANBUL_ZONE)
    start, end = local_day_bounds(today, ISTANBUL_ZONE)
    rows = (
        NotificationDelivery.objects.filter(
            gate="",
            scheduled_for__gte=start,
            scheduled_for__lt=end,
            schedule__region__tenant__is_internal=False,
            schedule__region__deleted_at=None,
        )
        .exclude(status=NotificationDeliveryStatus.CANCELLED)
        .annotate(plant_name=first_plant_name("schedule__region_id", "schedule__region__name"))
        .order_by("scheduled_for", "pk")
        .values(
            "schedule_id",
            "schedule__region_id",
            "plant_name",
            "status",
            "scheduled_for",
            "sent_at",
            "forecast_kind",
            "forecast_complete",
        )
    )
    # A plant whose email left once today got it, whatever else was planned.
    latest: dict[int, Any] = {}
    for row in rows:
        if latest.get(row["schedule_id"], {}).get("status") != NotificationDeliveryStatus.SENT:
            latest[row["schedule_id"]] = row
    found = _Mail([], [], [], [], [])
    for row in latest.values():
        _file(found, row, now)
    unplanned = running_schedules(now).filter(
        region__in=mailed_regions(), region__tenant__is_internal=False
    )
    for schedule in unplanned.exclude(pk__in=latest).annotate(
        plant_name=first_plant_name("region_id", "region__name")
    ):
        slot = regular_slot(today, schedule.region.timezone, schedule.send_time)
        opens = sending_since(schedule, now)
        if opens is None or slot < opens:
            continue
        if now < slot + MAIL_OUT_WITHIN:
            found.due.append(slot)
        else:
            link = PlantLink(schedule.plant_name, plant_url(schedule.region_id), _("Late"))
            found.missing.append(link)
    return MailToday(
        planned=len(found.gone) + len(found.due) + len(found.missing),
        gone=len(found.gone),
        sent_at=max(found.gone, default=None),
        due_at=min(found.due, default=None),
        missing=tuple(found.missing),
        without_forecast=tuple(found.without_forecast),
        partial=tuple(found.partial),
    )


@dataclass(frozen=True)
class Ending:
    """Work that ends by itself; `day` is unknown while no pace can be measured."""

    text: str
    day: datetime | None
    note: str = ""
    warning: str = ""


def _end_day(
    now: datetime, began: datetime, left: int, done: QuerySet[Any], at: str
) -> datetime | None:
    """When `left` pieces are through at the pace of the `done` ones, dated by `at`."""
    start = max(began, now - PACE_WINDOW)
    if now - start < PACE_AT_LEAST:
        return None
    recent = max(start, now - PACE_RECENT)
    found = done.filter(**{f"{at}__gte": start}).aggregate(
        day=Count("pk"), last=Count("pk", filter=Q(**{f"{at}__gte": recent}))
    )
    pace = min(
        found["day"] / (now - start).total_seconds(),
        found["last"] / (now - recent).total_seconds(),
    )
    return now + timedelta(seconds=left / pace) if pace else None


@dataclass(frozen=True)
class Loading:
    # The regions whose first forecast only waits for weather history that is being loaded.
    regions: frozenset[int]
    ending: Ending | None


def first_forecasts(now: datetime) -> Loading:
    feeds = {
        (row["latitude"], row["longitude"]): row
        for row in current_point_feeds()
        .filter(
            status__in=(WeatherFeedStatus.ACTIVE, WeatherFeedStatus.COLLECTING),
            entry_complete_at=None,
            entry_limit_reached=False,
        )
        .values("latitude", "longitude", "entry_remaining_items", "opened_at")
    }
    if not feeds:
        return Loading(frozenset(), None)
    plants = list(
        with_latest_capacity_id(Plant.objects.active(), now)
        .filter(region__status=RegionStatus.APPROVED, region__tenant__is_internal=False)
        .annotate(
            waiting=_truth(Q(pk__in=not_forecast_yet_plants(now).values("pk"))),
            refused=_truth(layout_filters().refusal),
        )
        .values_list("region_id", "region__latitude", "region__longitude", "waiting", "refused")
    )
    regions, points = set(), {}
    for region_id, latitude, longitude, is_waiting, is_refused in plants:
        point = coordinate_decimal(latitude), coordinate_decimal(longitude)
        if is_waiting and not is_refused and point in feeds:
            regions.add(region_id)
            points[point] = feeds[point]
    if not regions:
        return Loading(frozenset(), None)
    day, warning = _history_end(now, points)
    ready = sum(not row[3] for row in plants)
    return Loading(
        frozenset(regions),
        Ending(
            _("First forecasts are being prepared: %(ready)s of %(total)s plants are ready.")
            % {"ready": ready, "total": len(plants)},
            day,
            warning=warning,
        ),
    )


def _truth(condition: Q) -> ExpressionWrapper[Any]:
    return ExpressionWrapper(condition, output_field=BooleanField())


def _history_end(
    now: datetime, points: Mapping[tuple[Any, Any], Mapping[str, Any]]
) -> tuple[datetime | None, str]:
    left = [feed["entry_remaining_items"] for feed in points.values()]
    if any(items is None for items in left):
        return None, ""
    budget = history_budget(now).remaining
    warning = (
        _("This month's weather request limit is too low for the rest; see Settings.")
        if sum(left) > budget
        else ""
    )
    done = HostedRun.objects.filter(
        latitude__in={latitude for latitude, _longitude in points},
        longitude__in={longitude for _latitude, longitude in points},
    ).exclude(run_time__gte=now - HISTORY_AGE)
    began = min(feed["opened_at"] for feed in points.values())
    return _end_day(now, began, sum(left), done, "fetched_at"), warning


def past_production(now: datetime) -> Ending | None:
    """The production history of new plants, read in the background."""
    jobs = EpiasCollectionJob.objects.filter(
        active_plant("plant__"), plant__region__tenant__is_internal=False, background=True
    )
    open_jobs = Q(status__in=(EpiasJobStatus.PENDING, EpiasJobStatus.RUNNING))
    waiting = jobs.filter(open_jobs).aggregate(left=Count("pk"), began=Min("created_at"))
    # A night's ordinary reads are done within the hour.
    if not waiting["left"] or now - waiting["began"] < timedelta(hours=1):
        return None
    done = jobs.filter(status=EpiasJobStatus.SUCCEEDED)
    day = _end_day(now, waiting["began"], waiting["left"], done, "attempt_ended_at")
    return Ending(_("Past production is being read from EPİAŞ."), day)


# One plant named in a health row: whether a customer's, its name and its region.
type _Named = tuple[bool, str, int]
_PLANT_PATHS = {
    "plants": "plant__",
    "sites": "plant__",
    "metering": "plant__",
    "production_imports": "plant__",
    "deliveries": "schedule__region__plant__",
    "market_incidents": "collection__metersubscription__plant__",
    "market_acquisitions": "period__collection__metersubscription__plant__",
}


def _row_plants(keys: Iterable[str], window: Window) -> dict[str, list[_Named]]:
    """The plants each of these health checks lists, read in one query."""
    customers = customer_regions().values("pk")
    parts = []
    for key in keys:
        selected = check(key)
        if (path := _PLANT_PATHS.get(selected.scope)) is None:
            continue
        rows = listed(selected, window)
        if selected.scope.startswith("market_"):
            rows = rows.filter(**{f"{path.removesuffix('plant__')}active": True})
        parts.append(
            rows.order_by()
            .annotate(
                health_row=Value(key),
                of_customer=_truth(Q(**{f"{path}region_id__in": customers})),
            )
            .values_list("health_row", "of_customer", f"{path}name", f"{path}region_id")
        )
    found: dict[str, list[_Named]] = {}
    if parts:
        union = parts[0].union(*parts[1:], all=True)
        named = (row for row in union if row[2] and row[3] is not None)
        for key, customer, name, region_id in named:
            found.setdefault(key, []).append((customer, name, region_id))
    return found


def _named(item: HealthCheck, rows: Iterable[_Named]) -> HealthCheck:
    found = {region_id: (not customer, name) for customer, name, region_id in rows}
    if not found:
        return item
    ordered = sorted(found.items(), key=lambda row: row[1])
    return replace(
        item,
        count=len(found),
        plants=tuple(PlantLink(name, plant_url(pk)) for pk, (_, name) in ordered[:NAMES_SHOWN]),
        more_plants=max(0, len(found) - NAMES_SHOWN),
    )


# The dispatcher's and the broker's rows are about no plant.
_PLANTLESS = frozenset(
    ("dispatch", "broker", "restore_hold", "missing_queues", "unconsumed_queues")
)


def problems(
    summary: HealthSummary,
    window: Window,
    *,
    loading: Collection[int],
    our_steps: Mapping[int, str],
) -> HealthSummary:
    """The health rows that are nowhere else on the page, named by their plants. `our_steps` are
    the open steps at plants nobody outside Pyracast sees: plant name by region."""
    rows = [item for item in summary.checks if item.key != CHECK_KEY]
    keys = [item.key for item in rows if item.key not in _PLANTLESS]
    if any(key in MARKET_UNREAD for key in keys):
        # The one market row names the plants of both sources.
        keys = [*(key for key in keys if key not in MARKET_UNREAD), *MARKET_UNREAD]
    names = _row_plants(keys, window)
    shown = []
    for item in rows:
        if item.key in _PLANTLESS:
            shown.append(item)
            continue
        plants = names.get(item.key, [])
        if item.key == "plants_not_forecast_yet":
            plants = [row for row in plants if row[2] not in loading]
            if not plants:
                continue
        if item.key in MARKET_UNREAD:
            plants = [row for key in MARKET_UNREAD for row in names.get(key, [])]
        shown.append(_named(item, plants))
    if our_steps:
        ours = presented_with_silent(CHECK_KEY, 0, len(our_steps))
        shown.append(_named(ours, [(False, name, pk) for pk, name in our_steps.items()]))
    return titled(shown, summary.checked_at)

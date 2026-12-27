"""What the console's first page says: today's customer mail, what only we can do, and what ends
by itself and about when."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from django.db.models import BooleanField, Count, ExpressionWrapper, Min, Q, Value
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import ngettext

from pyracast.local_time import local_day_bounds
from pyracast.metering.models import EpiasCollectionJob, EpiasJobStatus
from pyracast.method_forecasts.history_loading import end_day, history_loading
from pyracast.notifications.models import (
    PAUSED_DELIVERY_ERRORS,
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
    PreparedMessageKind,
)
from pyracast.notifications.regular_plan import sending_since
from pyracast.notifications.scheduler import running_schedules
from pyracast.notifications.send_window import regular_slot
from pyracast.orchestration.delivery_health import Window, check, listed
from pyracast.orchestration.waiting_steps import CHECK_KEY
from pyracast.plants.capacity import local_day
from pyracast.plants.models import active_plant
from pyracast.platform_admin.health import (
    MARKET_UNREAD,
    HealthCheck,
    HealthSummary,
    PlantLink,
    presented_with_silent,
    titled,
)
from pyracast.platform_admin.plan_steps import PLAN_STEPS
from pyracast.platform_admin.plant_names import first_plant_name
from pyracast.regions.customer_order import mailed_regions
from pyracast.regions.models import active_region
from pyracast.regions.zones import ISTANBUL_ZONE
from pyracast.update_clock import QUIET_AFTER, update_times

# The regular email is out within ten minutes of its send time.
MAIL_OUT_WITHIN = timedelta(minutes=10)
NAMES_SHOWN = 3

# Left unsent on purpose: a list the company emptied or overfilled, a plant whose first forecast is
# not settled, or a send that may have left before a restore.
_HELD = (
    *PAUSED_DELIVERY_ERRORS,
    NotificationDeliveryError.PROVISIONAL_FORECAST,
    NotificationDeliveryError.RESTORED,
)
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
            active_region("schedule__region__"),
            gate="",
            scheduled_for__gte=start,
            scheduled_for__lt=end,
            schedule__region__tenant__is_internal=False,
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
            "last_error",
        )
    )
    # A plant whose email left once today got it, whatever else was planned.
    latest: dict[int, Any] = {}
    for row in rows:
        if latest.get(row["schedule_id"], {}).get("status") != NotificationDeliveryStatus.SENT:
            latest[row["schedule_id"]] = row
    found = _Mail([], [], [], [], [])
    for row in latest.values():
        held = row["status"] == NotificationDeliveryStatus.SKIPPED and row["last_error"] in _HELD
        if not held:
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
    warning: str = ""


def past_days(now: datetime) -> Ending | None:
    """The past weather of new plants."""
    if (found := history_loading(now)) is None:
        return None
    text = ngettext(
        "The past days of %(count)s plant are still being calculated.",
        "The past days of %(count)s plants are still being calculated.",
        found.plants,
    )
    return Ending(
        text % {"count": found.plants},
        found.day,
        warning=_("This month's weather request limit is too low for the rest; see Settings.")
        if found.over_limit
        else "",
    )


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
    day = end_day(now, waiting["began"], waiting["left"], done, "attempt_ended_at")
    return Ending(_("Past production is being read from EPİAŞ."), day)


_NOT_FORECAST = "plants_not_forecast_yet"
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
    customers = window.customers.values("pk")
    parts = []
    for key in keys:
        selected = check(key)
        if (path := _PLANT_PATHS.get(selected.scope)) is None:
            continue
        rows = listed(selected, window)
        if key == _NOT_FORECAST:
            # A plant approved since the last morning round has not had its first turn.
            rows = rows.filter(approved_at__lt=_last_round(window.now))
        if selected.scope.startswith("market_"):
            # One call, so that every condition holds for the same subscription.
            rows = rows.filter(
                active_region(f"{path}region__"),
                **{
                    f"{path.removesuffix('plant__')}active": True,
                    f"{path}region__tenant__is_internal": False,
                },
            )
        parts.append(
            rows.order_by()
            .annotate(
                health_row=Value(key),
                of_customer=ExpressionWrapper(
                    Q(**{f"{path}region_id__in": customers}), output_field=BooleanField()
                ),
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


def _last_round(now: datetime) -> datetime:
    """When the last morning forecasts that are over by `now` were made."""
    return max(at for at in update_times(now) if at + QUIET_AFTER <= now)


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
    our_steps: Mapping[int, str],
    our_missed: bool,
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
        if item.key == _NOT_FORECAST and not plants:
            continue
        if item.key in MARKET_UNREAD:
            plants = [row for key in MARKET_UNREAD for row in names.get(key, [])]
        shown.append(_named(item, plants))
    if our_steps:
        ours = presented_with_silent(CHECK_KEY, 0, len(our_steps))
        # The plan list also holds the plants with missed days only, which wait for no answer.
        plan_list = f"{reverse('admin:workspace_plants')}?issue={PLAN_STEPS}"
        ours = replace(ours, action_url=plan_list) if our_missed else ours
        shown.append(_named(ours, [(False, name, pk) for pk, name in our_steps.items()]))
    return titled(shown, summary.checked_at)

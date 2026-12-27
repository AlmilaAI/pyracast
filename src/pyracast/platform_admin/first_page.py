"""What the console's first page says: today's customer mail, what only we can do, and what ends
by itself and about when."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, cast

from django.db.models import BooleanField, ExpressionWrapper, Q, Value
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext

from pyracast.local_time import local_day_bounds
from pyracast.metering.models import LookupOutcome, PlantCodeProposal
from pyracast.metering.official_schedule_status import ScheduleSteps
from pyracast.metering.plant_code_models import PlantCodeProposalQuerySet
from pyracast.method_forecasts.history_loading import history_loading
from pyracast.method_forecasts.production_record import old_upload_days
from pyracast.notifications.models import (
    NotificationDelivery,
    NotificationDeliveryError,
    NotificationDeliveryStatus,
    PreparedMessageKind,
)
from pyracast.notifications.regular_plan import sending_since
from pyracast.notifications.scheduler import running_schedules
from pyracast.notifications.send_window import regular_slot
from pyracast.orchestration.delivery_health import (
    DISPATCH_LAG,
    Window,
    check,
    delivery_health,
    listed,
    read_broker,
)
from pyracast.orchestration.waiting_steps import CHECK_KEY, WaitingStep, waiting_steps
from pyracast.outreach.waiting import waiting
from pyracast.plants.capacity import local_day
from pyracast.plants.models import Plant, active_plant
from pyracast.platform_admin.forecast_renewal import days_left
from pyracast.platform_admin.health import (
    MACHINERY,
    MARKET_UNREAD,
    HealthCheck,
    HealthSummary,
    PlantLink,
    presented_with_silent,
    summarize_health,
    titled,
)
from pyracast.platform_admin.plan_steps import (
    PLAN_STEPS,
    IssueAction,
    by_customer,
    plan_step_rows,
    read_plan_steps,
)
from pyracast.platform_admin.plant_list import (
    pending_record_verdicts,
    production_review_url,
    summarize_plant,
    waiting_step_action,
    workspace_regions,
)
from pyracast.platform_admin.plant_names import first_plant_name
from pyracast.platform_admin.waiting_rows import WaitingRow
from pyracast.regions.customer_order import CustomerRank, mailed_regions
from pyracast.regions.models import (
    LocationChangeStatus,
    RegionLocationChangeRequest,
    RegionStatus,
    active_region,
)
from pyracast.regions.zones import ISTANBUL_ZONE
from pyracast.update_clock import QUIET_AFTER, update_times

# The regular email is out within ten minutes of its send time.
MAIL_OUT_WITHIN = timedelta(minutes=10)
NAMES_SHOWN = 3

# Left unsent on purpose: a list the company emptied or overfilled, a plant whose first forecast is
# not settled, or a send that may have left before a restore.
_HELD = {
    NotificationDeliveryError.NO_RECIPIENTS: gettext_lazy("The recipient list is empty."),
    NotificationDeliveryError.RECIPIENT_LIMIT_EXCEEDED: gettext_lazy(
        "The recipient list is over the limit."
    ),
    NotificationDeliveryError.INVALID_RECIPIENT: gettext_lazy(
        "The recipient list holds an invalid address."
    ),
    NotificationDeliveryError.PROVISIONAL_FORECAST: gettext_lazy(
        "The first forecast is not settled yet."
    ),
    NotificationDeliveryError.RESTORED: gettext_lazy(
        "It may have left before the database was restored."
    ),
}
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
    held: tuple[PlantLink, ...]


@dataclass
class _Mail:
    gone: list[datetime]
    due: list[datetime]
    missing: list[PlantLink]
    without_forecast: list[PlantLink]
    partial: list[PlantLink]
    held: list[PlantLink]


def _file(found: _Mail, row: Any, now: datetime) -> None:
    status = NotificationDeliveryStatus(row["status"])
    link = PlantLink(row["plant_name"], plant_url(row["schedule__region_id"]))
    if status == NotificationDeliveryStatus.SENT:
        found.gone.append(row["sent_at"])
        if row["forecast_kind"] == PreparedMessageKind.UNAVAILABLE:
            found.without_forecast.append(link)
        elif row["forecast_complete"] is False:
            found.partial.append(link)
    elif status == NotificationDeliveryStatus.SKIPPED and row["last_error"] in _HELD:
        found.held.append(replace(link, note=str(_HELD[row["last_error"]])))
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
    found = _Mail([], [], [], [], [], [])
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
        held=tuple(found.held),
    )


@dataclass(frozen=True)
class Ending:
    """Work that ends by itself; `day` is unknown while no pace can be measured."""

    text: str
    day: datetime | None
    warning: str = ""


def past_days(now: datetime) -> Ending | None:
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
    keys = [item.key for item in rows if item.key not in MACHINERY]
    if any(key in MARKET_UNREAD for key in keys):
        # The one market row names the plants of both sources.
        keys = [*(key for key in keys if key not in MARKET_UNREAD), *MARKET_UNREAD]
    names = _row_plants(keys, window)
    shown = []
    for item in rows:
        if item.key in MACHINERY:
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


@dataclass(frozen=True, slots=True)
class MarketProductionAttention:
    plant_name: str
    review_url: str
    reason: str


@dataclass(frozen=True, slots=True)
class EndedProductionFile:
    plant_name: str
    review_url: str
    last_day: date


def _production_attention(
    lookups: PlantCodeProposalQuerySet[PlantCodeProposal],
) -> tuple[MarketProductionAttention, ...]:
    reasons: dict[str, str] = {
        LookupOutcome.NOT_FOUND: _("EIC not found"),
        LookupOutcome.AMBIGUOUS: _("EIC matches several plants"),
        LookupOutcome.MATCHED: _("EIC needs review"),
        LookupOutcome.PENDING: _("EIC needs review"),
    }
    needs_attention = (
        lookups.needs_review()
        .order_by("plant__name", "plant_id")
        .values_list("plant__name", "plant__region_id", "outcome", "manual_error")[:10]
    )
    return tuple(
        MarketProductionAttention(
            name,
            production_review_url(region_id),
            _("EIC verification failed") if manual_error else reasons[outcome],
        )
        for name, region_id, outcome, manual_error in needs_attention
    )


def _ended_production_files(now: datetime) -> tuple[EndedProductionFile, ...]:
    mailed = Plant.objects.active().filter(
        region__in=mailed_regions().filter(
            status=RegionStatus.APPROVED, tenant__is_internal=False, delivery_ends_at=None
        )
    )
    return tuple(
        EndedProductionFile(plant.name, production_review_url(plant.region_id), last_day)
        for plant, last_day in old_upload_days(mailed.order_by("name", "pk"), now).items()
    )


@dataclass(frozen=True, slots=True)
class PlantStep:
    region_id: int
    name: str
    company: str
    actions: tuple[IssueAction, ...]
    note: str = ""


# The review of a plant and of its new location have their own lists on the page.
_LISTED_APART = frozenset({WaitingStep.PLANT_REVIEW, WaitingStep.LOCATION_CHANGE_REVIEW})
_PLAN_STEPS = frozenset({WaitingStep.PLAN_LINK_REVIEW, WaitingStep.PLAN_BASIS_UNCONFIRMED})


def _plant_steps(
    plan_steps: Mapping[int, ScheduleSteps],
    waiting_at: Mapping[int, tuple[WaitingStep, ...]],
) -> tuple[list[PlantStep], dict[int, str], int, bool]:
    """The open steps at customers' plants; the names of our own plants with one, by region; how
    many plants have missed plan days, and whether one of ours does."""
    rows = plan_step_rows(plan_steps)
    plants = {plant.region_id: plant for plant, _actions in rows}
    actions = {plant.region_id: list(found) for plant, found in rows}
    others = {
        region_id: rest
        for region_id, steps in waiting_at.items()
        if (rest := [step for step in steps if step not in _LISTED_APART | _PLAN_STEPS])
    }
    if missing := others.keys() - plants.keys():
        found = by_customer(Plant.objects.active().filter(region_id__in=missing))
        plants |= {plant.region_id: plant for plant in found}
    for region_id, rest in others.items():
        actions.setdefault(region_id, []).extend(
            waiting_step_action(step, region_id, None) for step in rest
        )
    yours, ours = [], {}
    # `by_customer` annotates the rank.
    for plant in sorted(
        cast("dict[int, Any]", plants).values(),
        key=lambda row: (row.rank, row.region.tenant.name, row.name, row.pk),
    ):
        if plant.rank == CustomerRank.SILENT:
            ours[plant.region_id] = plant.name
        else:
            company = plant.region.tenant.name
            step = PlantStep(plant.region_id, plant.name, company, tuple(actions[plant.region_id]))
            yours.append(step)
    late = [plant for plant, _actions in rows if plan_steps[plant.pk].missed]
    return yours, ours, len(late), any(plant.region_id in ours for plant in late)


def overview_context() -> dict[str, Any]:
    now = timezone.now()
    regions = workspace_regions().filter(tenant__is_internal=False)
    location_changes = RegionLocationChangeRequest.objects.filter(
        status=LocationChangeStatus.PENDING
    )
    plan_steps = read_plan_steps(now)
    steps = waiting_steps(now, plan_steps=plan_steps)
    window = Window(now, DISPATCH_LAG, plan_steps, steps)
    health = delivery_health(now, broker=read_broker(), window=window)
    waits = waiting(now)
    plant_steps, our_steps, missed, our_missed = _plant_steps(plan_steps, steps)
    production_lookups = PlantCodeProposal.objects.open().filter(
        active_plant("plant__"), plant__region__tenant__is_internal=False
    )
    pending_review = list(
        regions.filter(status=RegionStatus.PENDING).order_by("created_at", "pk")[:6]
    )
    review_verdicts = pending_record_verdicts(pending_review)
    past_days_left = days_left()
    ending = past_days(now)
    reasons = {item.review_url: item for item in _production_attention(production_lookups)}
    plant_steps = [
        replace(step, note=found.reason)
        if (found := reasons.pop(production_review_url(step.region_id), None))
        else step
        for step in plant_steps
    ]
    attention = tuple(reasons.values())
    ended_files = _ended_production_files(now)
    location_change_rows = [
        {
            "id": change.pk,
            "name": change.region.name,
            "company": change.region.tenant.name,
            "created_at": change.created_at,
            "review_url": reverse("admin:workspace_plant", args=(change.region_id,)),
        }
        for change in location_changes.filter(
            active_region("region__"), region__tenant__is_internal=False
        )
        .select_related("region__tenant")
        .order_by("created_at", "pk")[:6]
    ]
    return {
        "mail": mail_today(now),
        "waiting": [WaitingRow(line) for line in waits.lines],
        "without_an_offer": waits.unanswered,
        "plant_steps": plant_steps,
        "retried_together": missed if missed > 1 else 0,
        "attention": attention,
        "ended_files": ended_files,
        "nothing_for_you": not any(
            (
                waits.lines,
                waits.unanswered,
                plant_steps,
                attention,
                ended_files,
                pending_review,
                location_change_rows,
                past_days_left,
                missed > 1,
            )
        ),
        "ending": ending,
        "past_days_left": past_days_left,
        "stopped_plants": waits.stopped,
        "review_plants": [
            summarize_plant(
                region,
                record_verdict=review_verdicts.get(region.pk, ("", "", False)),
            )
            for region in pending_review
        ],
        "health": health,
        "health_summary": problems(
            summarize_health(health),
            window,
            our_steps=our_steps,
            our_missed=our_missed,
        ),
        "location_change_plants": location_change_rows,
    }

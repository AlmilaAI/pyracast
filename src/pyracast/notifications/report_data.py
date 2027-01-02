import logging
from collections.abc import Callable, Iterable, Mapping
from datetime import date, datetime
from itertools import chain
from typing import Any, NotRequired, TypedDict, cast

from django.db import DatabaseError
from django.utils import translation

from pyracast.background.failures import log_failure
from pyracast.incidents.evidence import IncidentEvidence
from pyracast.incidents.models import IncidentKind
from pyracast.incidents.open_losses import (
    ContradictionEvidence,
    OpenLossPrompt,
    OpenLossQuestionKind,
    StopQuestionKind,
    open_loss_prompts_known_at,
)
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts.other_figure import (
    Assumption,
    PrecomputedReturnHours,
    current_outage_figure,
    safe_day_outages,
    safe_other_figure,
    safe_return_hour_states,
)
from pyracast.method_forecasts.price_stops import safe_hourly_offer
from pyracast.notifications.models import ForecastMailUpdateStatus, NotificationDelivery
from pyracast.notifications.reminder_slot import slot_days
from pyracast.plants.capacity import with_latest_capacity
from pyracast.plants.day_overlays import answered_outages
from pyracast.plants.display_units import (
    DisplayUnitsPayload,
    display_units_for,
    plant_display_units,
)
from pyracast.plants.incident_forecasts import KnownOutages, known_outages, stands_for_price
from pyracast.plants.intervals import (
    DEFAULT_FORECAST_INTERVAL_MINUTES,
    plant_forecast_interval,
    require_forecast_interval,
)
from pyracast.plants.issue_choice import Chosen
from pyracast.plants.issued_forecasts import Issued
from pyracast.plants.method_outlook import (
    issued_overlays,
    overlay_method_figure,
    result_to_act_on,
)
from pyracast.plants.models import Plant, PlantConfiguration
from pyracast.plants.offer import HourlyOffer
from pyracast.plants.regime import with_latest_regime
from pyracast.plants.report_identity import mail_plant_name
from pyracast.stored_data import DamagedStoredDataError, log_fault

logger = logging.getLogger(__name__)
LAST_MAIL_FAILED = "notification_last_mail_line_failed"
OPEN_LOSS_PROMPT_FAILED = "notification_open_loss_prompt_failed"
OTHER_FIGURE_FAILED = "notification_other_figure_failed"
PREVIOUS_TOTAL_FAILED = "notification_previous_total_failed"
UPDATE_DETAILS_FAILED = "notification_update_details_failed"


def isolate_optional_part[T](
    delivery_id: int | None,
    step: Callable[[], T],
    fallback: T,
    *,
    event: str,
) -> T:
    """Prepare an optional part of the forecast mail; its failure never holds the mail back."""
    try:
        return step()
    except DatabaseError:
        raise
    except Exception as error:
        log_failure(logger, event, error, delivery_id=delivery_id)
        return fallback


def _is_asked_once(prompt: OpenLossPrompt) -> bool:
    """The daily email asks whether a stop was one, or a loss outlasted its stated end."""
    return (
        isinstance(prompt.question, StopQuestionKind)
        or prompt.question == OpenLossQuestionKind.RAN_OVER
    )


def _load_open_losses(
    delivery: NotificationDelivery,
    plant_id: int,
    known_at: datetime,
    timezone: str,
    tomorrow: date,
    *,
    contradictions: Mapping[int, tuple[int, ContradictionEvidence]] | None = None,
) -> list[OpenLossPromptData]:
    def load() -> list[OpenLossPromptData]:
        try:
            prompts = open_loss_prompts_known_at(
                plant_id, known_at, timezone, contradictions=contradictions
            )
            return [
                serialize_open_loss_prompt(prompt)
                for prompt in prompts
                if not (delivery.is_update and _is_asked_once(prompt))
            ]
        except DamagedStoredDataError as damage:
            log_fault("plant", plant_id, tomorrow, "open_losses", damage)
            return []

    return isolate_optional_part(delivery.pk, load, [], event=OPEN_LOSS_PROMPT_FAILED)


class ReportDay(TypedDict):
    date: str
    slot_at: str | None
    normal: dict[str, object] | None
    outage: dict[str, object] | None
    outage_status: str | None
    price_stop: NotRequired[bool]
    offer: NotRequired[HourlyOffer]
    incident_revision_ids: list[int]
    issue_id: int | None
    version_id: int | None
    served_minutes: int | None
    overlay_revision_ids: list[int] | None
    update_status: str
    update_as_of: str | None
    other: dict[str, Any] | None
    grid_limits: NotRequired[list[dict[str, object]]]
    return_hours: NotRequired[dict[str, object] | None]


class ContradictionPromptData(TypedDict):
    starts_at: str
    ends_at: str
    peak_mw: float
    remaining_cap_mw: float
    recorded_stations_out_count: int | None


class OpenLossPromptData(TypedDict):
    effect: str
    since: str
    since_clock: NotRequired[str]
    question: str
    grid_limit_mw: NotRequired[float]
    panels_mwp: float | None
    stations_out_count: int | None
    stations_out: NotRequired[list[int]]
    stated_end: NotRequired[str]
    contradiction: NotRequired[ContradictionPromptData]


def serialize_open_loss_prompt(prompt: OpenLossPrompt) -> OpenLossPromptData:
    data = OpenLossPromptData(
        effect=prompt.effect.value,
        since=prompt.since.isoformat(),
        question=prompt.question.value,
        panels_mwp=prompt.panels_mwp,
        stations_out_count=prompt.stations_out_count,
    )
    if prompt.grid_limit_mw is not None:
        data["grid_limit_mw"] = prompt.grid_limit_mw
    if prompt.since_clock is not None:
        data["since_clock"] = prompt.since_clock
    if prompt.stations_out:
        data["stations_out"] = list(prompt.stations_out)
    if prompt.stated_end is not None:
        data["stated_end"] = prompt.stated_end.isoformat()
    if prompt.contradiction is not None:
        data["contradiction"] = ContradictionPromptData(
            starts_at=prompt.contradiction.starts_at.isoformat(),
            ends_at=prompt.contradiction.ends_at.isoformat(),
            peak_mw=prompt.contradiction.peak_mw,
            remaining_cap_mw=prompt.contradiction.remaining_cap_mw,
            recorded_stations_out_count=prompt.contradiction.recorded_stations_out_count,
        )
    return data


class ReportContext(TypedDict):
    tenant_id: int
    workspace_name: str
    region_id: int
    plant_id: int | None
    plant_name: str
    show_plant_id: bool
    timezone: str
    resolution_minutes: int
    display_units: DisplayUnitsPayload
    days: list[ReportDay]
    open_losses: list[OpenLossPromptData]
    plant_back_at: NotRequired[str]
    provisional_record_days: NotRequired[int]


def report_plant(delivery: NotificationDelivery) -> Plant | None:
    return (
        with_latest_regime(
            with_latest_capacity(
                Plant.objects.select_related("region__tenant", "current_configuration")
            )
        )
        .filter(
            region_id=delivery.schedule.region_id,
            region__tenant_id=delivery.schedule.region.tenant_id,
        )
        .first()
    )


def _issued_day(
    plant: Plant | None,
    day: date,
    selected: Chosen | Issued | None,
    known_at: datetime,
    *,
    resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES,
    update_status: str = "",
    known: KnownOutages,
    include_return_hours: bool = False,
    precomputed_return_hours: PrecomputedReturnHours | None = None,
) -> ReportDay:
    """`known` may lie outside the day: an outage of today can go on into tomorrow."""
    require_forecast_interval(resolution_minutes)
    issue = selected.issue if selected is not None else None
    version = selected.version if isinstance(selected, Chosen) else None
    effective_status = update_status if issue is not None else ""
    update_as_of: str | None = None
    if effective_status == ForecastMailUpdateStatus.FAILED and issue is not None:
        moment = (
            version.committed_at
            if version is not None
            else (issue.issued_at if issue.issued_at is not None else issue.slot_at)
        )
        update_as_of = moment.isoformat()
    row = ReportDay(
        date=day.isoformat(),
        slot_at=issue.slot_at.isoformat() if issue is not None else None,
        normal=None,
        outage=None,
        outage_status=None,
        incident_revision_ids=[],
        issue_id=issue.pk if issue is not None else None,
        version_id=version.pk if version is not None else None,
        served_minutes=None,
        overlay_revision_ids=None,
        update_status=effective_status,
        update_as_of=update_as_of,
        other=None,
    )
    if issue is None:
        return row
    target_plant = plant if plant is not None else issue.plant
    bounds = local_day_bounds(day, cast(PlantConfiguration, issue.configuration).timezone)
    normal, _public_issue, scenario = overlay_method_figure(
        target_plant,
        issue,
        resolution_minutes,
        known_at,
        tuple(row for row in known.stops if row.overlaps(*bounds)),
        version=version,
        losses=known.losses,
        replay=current_outage_figure,
    )
    row["normal"] = cast(dict[str, object], normal)
    row["served_minutes"] = cast(int, normal["resolution_minutes"])
    row["overlay_revision_ids"] = []
    if scenario is not None:
        revisions = cast(list[int], scenario["incident_revision_ids"])
        row["outage"] = cast(dict[str, object], scenario["result"])
        row["outage_status"] = cast(str, scenario["status"])
        if stands_for_price(scenario):
            row["price_stop"] = True
        row["incident_revision_ids"] = revisions
        row["overlay_revision_ids"] = sorted(dict.fromkeys(revisions))
    limits = [
        item
        for item in safe_day_outages(issue, version, known, *bounds, scenario=scenario)
        if item.get("grid_limit_mw") is not None
    ]
    if limits:
        row["grid_limits"] = limits
    acted = result_to_act_on(normal, scenario)
    if offer := safe_hourly_offer(target_plant, day, known_at, acted, mail=True):
        row["offer"] = offer
    row["other"] = safe_other_figure(issue, version, acted, known, known_at)
    if (
        include_return_hours
        and row["other"] is not None
        and row["other"].get("assumption") == Assumption.OUTAGE_OVER.value
    ):
        states = safe_return_hour_states(
            issue,
            version,
            acted,
            known,
            known_at,
            over_result=cast(Mapping[str, Any], row["other"]["result"]),
            precomputed=precomputed_return_hours,
        )
        if states is not None:
            row["return_hours"] = states
    return row


def needs_plant_id(delivery: NotificationDelivery, name: str) -> bool:
    region = delivery.schedule.region
    others = (
        Plant.objects.active()
        .filter(region__tenant_id=region.tenant_id)
        .exclude(region_id=region.pk)
        .values_list("name", flat=True)
    )
    with translation.override(delivery.language):
        label = mail_plant_name(name, short=True).casefold()
        return any(mail_plant_name(other, short=True).casefold() == label for other in others)


def _recorded_outages(plant_id: int, zones: Mapping[date, str], known_at: datetime) -> KnownOutages:
    bounds = [local_day_bounds(day, zone) for day, zone in zones.items()]
    return known_outages(
        plant_id, min(start for start, _ in bounds), max(end for _, end in bounds), known_at
    )


def plant_back_at(
    overlays: Iterable[IncidentEvidence], known_at: datetime, before: datetime
) -> datetime | None:
    """When the plant that stands at `known_at` counts as running again; None from `before` on. A
    stop for the price ends with its hours, so its end needs no second look."""
    back_at, only_for_price = known_at, True
    for stop in sorted((row for row in overlays if row.stops_plant), key=lambda row: row.starts_at):
        if stop.starts_at > back_at:
            break
        if stop.ends_at is None:
            return None
        if stop.ends_at > known_at:
            back_at = max(back_at, stop.ends_at)
            only_for_price = only_for_price and stop.kind == IncidentKind.PRICE
    return None if only_for_price or back_at >= before else back_at


def report_context(
    delivery: NotificationDelivery,
    days: Mapping[date, Chosen | Issued],
    *,
    plant: Plant | None,
    known_at: datetime,
    resolution_minutes: int | None = None,
    update_statuses: Mapping[date, str] | None = None,
    outages_read: bool = True,
    contradictions: Mapping[int, tuple[int, ContradictionEvidence]] | None = None,
    precomputed_return_hours: PrecomputedReturnHours | None = None,
    plan_answers: Mapping[int, tuple[IncidentEvidence, ...]] | None = None,
) -> dict[str, object]:
    """Without `outages_read` each day keeps the outages its forecast was issued with."""
    requested = plant_forecast_interval(plant, resolution_minutes)
    timezone = delivery.schedule.region.timezone
    today, tomorrow = slot_days(delivery)
    statuses = update_statuses or {}
    units = (
        plant_display_units(plant, today=today)
        if plant is not None
        else display_units_for(None, None)
    )
    losses = (
        _load_open_losses(
            delivery, plant.pk, known_at, timezone, tomorrow, contradictions=contradictions
        )
        if plant is not None and outages_read
        else []
    )
    issues = {
        day: issue
        for day in (today, tomorrow)
        if (selected := days.get(day)) and (issue := selected.issue)
    }
    if outages_read and issues:
        recorded = _recorded_outages(
            plant.pk if plant is not None else next(iter(issues.values())).plant_id,
            # Today also without a forecast: a stop that ends in the course of it says when.
            {today: timezone}
            | {
                day: cast(PlantConfiguration, issue.configuration).timezone
                for day, issue in issues.items()
            },
            known_at,
        )
        if plan_answers is not None:
            # A missing reading or a revision made since the read leaves the plan in force.
            recorded = KnownOutages(
                tuple(
                    part
                    for stop in recorded.stops
                    for part in plan_answers.get(stop.revision_id, (stop,))
                ),
                recorded.losses,
                recorded.orders,
            )
        elif plant is not None:
            recorded = answered_outages(plant, recorded, known_at, {})
        known_by_day = dict.fromkeys((today, tomorrow), recorded)
    else:
        known_by_day = {day: KnownOutages(issued_overlays(issue)) for day, issue in issues.items()}
    region = plant.region if plant else delivery.schedule.region
    name = plant.name if plant is not None else region.name
    context = ReportContext(
        tenant_id=region.tenant_id,
        workspace_name=region.tenant.name,
        region_id=region.pk,
        open_losses=losses,
        plant_id=plant.pk if plant is not None else None,
        plant_name=name,
        show_plant_id=needs_plant_id(delivery, name),
        timezone=timezone,
        resolution_minutes=requested,
        display_units=units.as_dict(),
        days=[
            _issued_day(
                plant,
                day,
                days.get(day),
                known_at,
                resolution_minutes=requested,
                update_status=statuses.get(day, ""),
                known=known_by_day.get(day, KnownOutages()),
                include_return_hours=day == tomorrow,
                precomputed_return_hours=precomputed_return_hours if day == tomorrow else None,
            )
            for day in (today, tomorrow)
        ],
    )
    if outages_read and tomorrow in issues:
        back_at = plant_back_at(
            chain.from_iterable(known.stops for known in known_by_day.values()),
            known_at,
            local_day_bounds(tomorrow, timezone)[1],
        )
        if back_at is not None:
            context["plant_back_at"] = back_at.isoformat()
    return cast(dict[str, object], context)

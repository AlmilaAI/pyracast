import logging
from collections.abc import Callable, Mapping
from datetime import date, datetime
from typing import NotRequired, TypedDict, cast

from django.db import DatabaseError
from django.db.models import Q
from django.utils import translation

from pyracast.background.failures import log_failure
from pyracast.forecasts.faults import DamagedStoredDataError, log_fault
from pyracast.incidents.evidence import IncidentEvidence
from pyracast.incidents.open_losses import (
    OpenLossPrompt,
    StopQuestionKind,
    open_loss_prompts_known_at,
)
from pyracast.irradiance import local_day_bounds
from pyracast.method_forecasts.assumed_state import assumed_state_payload
from pyracast.method_forecasts.issue_basis import forecast_basis_payload
from pyracast.notifications.models import (
    ForecastMailUpdateStatus,
    NotificationDelivery,
    NotificationDeliveryStatus,
)
from pyracast.notifications.reminder_slot import slot_days
from pyracast.plants.capacity import with_latest_capacity
from pyracast.plants.display_units import (
    DisplayUnitsPayload,
    display_units_for,
    plant_display_units,
)
from pyracast.plants.incident_forecasts import overlay_records
from pyracast.plants.intervals import (
    DEFAULT_FORECAST_INTERVAL_MINUTES,
    plant_forecast_interval,
    require_forecast_interval,
)
from pyracast.plants.issue_choice import Chosen
from pyracast.plants.issued_forecasts import Issued
from pyracast.plants.method_outlook import overlay_method_figure
from pyracast.plants.models import Plant, PlantConfiguration
from pyracast.plants.regime import with_latest_regime
from pyracast.plants.report_identity import mail_plant_name

logger = logging.getLogger(__name__)
OPEN_LOSS_PROMPT_FAILED = "notification_open_loss_prompt_failed"


def isolate_open_loss_prompt[T](
    delivery_id: int | None,
    step: Callable[[], T],
    fallback: T,
) -> T:
    """Run an optional first-preparation open-loss step without degrading the forecast mail."""
    try:
        return step()
    except DatabaseError:
        raise
    except Exception as error:
        log_failure(logger, OPEN_LOSS_PROMPT_FAILED, error, delivery_id=delivery_id)
        return fallback


def _asks_about_stops(delivery: NotificationDelivery) -> bool:
    """Only one regular mail of a day asks about a stop that nobody recorded."""
    if delivery.is_update:
        return False
    start_of_day, _ = local_day_bounds(slot_days(delivery)[0], delivery.schedule.region.timezone)
    asked = Q()
    for question in StopQuestionKind.values:
        asked |= Q(prepared_message__report_context__open_losses__contains=[{"question": question}])
    return not NotificationDelivery.objects.filter(
        asked,
        schedule=delivery.schedule_id,
        gate="",
        scheduled_for__gte=start_of_day,
        scheduled_for__lt=delivery.scheduled_for,
        status__in=(
            NotificationDeliveryStatus.SENDING,
            NotificationDeliveryStatus.SENT,
            NotificationDeliveryStatus.UNCERTAIN,
        ),
    ).exists()


def _load_open_losses(
    delivery: NotificationDelivery,
    plant_id: int,
    known_at: datetime,
    timezone: str,
    tomorrow: date,
) -> list[OpenLossPromptData]:
    def load() -> list[OpenLossPromptData]:
        try:
            prompts = open_loss_prompts_known_at(plant_id, known_at, timezone)
            stops = [row for row in prompts if isinstance(row.question, StopQuestionKind)]
            if stops and not _asks_about_stops(delivery):
                prompts = tuple(row for row in prompts if row not in stops)
            return [serialize_open_loss_prompt(prompt) for prompt in prompts]
        except DamagedStoredDataError as damage:
            log_fault("plant", plant_id, tomorrow, "open_losses", damage)
            return []

    return isolate_open_loss_prompt(delivery.pk, load, [])


class ReportDay(TypedDict):
    assumed_state: dict[str, object] | None
    forecast_basis: dict[str, object] | None
    date: str
    slot_at: str | None
    normal: dict[str, object] | None
    outage: dict[str, object] | None
    outage_status: str | None
    incident_revision_ids: list[int]
    issue_id: int | None
    version_id: int | None
    served_minutes: int | None
    overlay_revision_ids: list[int] | None
    update_status: str
    update_as_of: str | None


class OpenLossPromptData(TypedDict):
    effect: str
    since: str
    since_clock: NotRequired[str]
    question: str
    panels_mwp: float | None
    stations_out_count: int | None
    expected_return_on: str | None


def serialize_open_loss_prompt(prompt: OpenLossPrompt) -> OpenLossPromptData:
    data = OpenLossPromptData(
        effect=prompt.effect.value,
        since=prompt.since.isoformat(),
        question=prompt.question.value,
        panels_mwp=prompt.panels_mwp,
        stations_out_count=prompt.stations_out_count,
        expected_return_on=(
            prompt.expected_return_on.isoformat() if prompt.expected_return_on is not None else None
        ),
    )
    if prompt.since_clock is not None:
        data["since_clock"] = prompt.since_clock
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
    overlays: tuple[IncidentEvidence, ...],
) -> ReportDay:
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
        assumed_state=assumed_state_payload(selected) if selected and issue is not None else None,
        forecast_basis=forecast_basis_payload(selected) if selected and issue is not None else None,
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
    )
    if issue is None:
        return row
    target_plant = plant if plant is not None else issue.plant
    normal, _public_issue, scenario = overlay_method_figure(
        target_plant,
        issue,
        resolution_minutes,
        known_at,
        overlays,
        version=version,
    )
    row["normal"] = cast(dict[str, object], normal)
    row["served_minutes"] = cast(int, normal["resolution_minutes"])
    row["overlay_revision_ids"] = []
    if scenario is not None:
        revisions = cast(list[int], scenario["incident_revision_ids"])
        row["outage"] = cast(dict[str, object], scenario["result"])
        row["outage_status"] = cast(str, scenario["status"])
        row["incident_revision_ids"] = revisions
        row["overlay_revision_ids"] = sorted(dict.fromkeys(revisions))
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


def report_context(
    delivery: NotificationDelivery,
    days: Mapping[date, Chosen | Issued],
    *,
    plant: Plant | None,
    known_at: datetime,
    resolution_minutes: int | None = None,
    update_statuses: Mapping[date, str] | None = None,
) -> dict[str, object]:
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
        _load_open_losses(delivery, plant.pk, known_at, timezone, tomorrow)
        if plant is not None
        else []
    )
    day_bounds: dict[date, tuple[int, datetime, datetime]] = {}
    for day in (today, tomorrow):
        selected = days.get(day)
        if selected is not None and selected.issue is not None:
            target_plant_id = plant.pk if plant is not None else selected.issue.plant_id
            configuration = cast(PlantConfiguration, selected.issue.configuration)
            day_start, day_end = local_day_bounds(day, configuration.timezone)
            day_bounds[day] = (target_plant_id, day_start, day_end)
    overlays_by_day: dict[date, tuple[IncidentEvidence, ...]] = {}
    if day_bounds:
        plant_id = next(iter(day_bounds.values()))[0]
        batched = overlay_records(
            plant_id,
            min(start for _, start, _ in day_bounds.values()),
            max(end for _, _, end in day_bounds.values()),
            known_at,
        )
        for day, (_, day_start, day_end) in day_bounds.items():
            overlays_by_day[day] = tuple(row for row in batched if row.overlaps(day_start, day_end))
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
                overlays=overlays_by_day.get(day, ()),
            )
            for day in (today, tomorrow)
        ],
    )
    return cast(dict[str, object], context)

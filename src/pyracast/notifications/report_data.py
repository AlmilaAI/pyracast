import logging
from collections.abc import Callable, Mapping
from copy import deepcopy
from datetime import date, datetime, timedelta
from typing import Any, TypedDict, cast
from zoneinfo import ZoneInfo

from django.db import DatabaseError
from django.utils import translation

from pyracast.background.failures import log_failure
from pyracast.forecasts.faults import DamagedStoredDataError, log_fault
from pyracast.incidents.open_losses import OpenLossPrompt, open_loss_prompts_known_at
from pyracast.method_forecasts.assumed_state import assumed_state_payload
from pyracast.method_forecasts.issue_basis import forecast_basis_payload
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.capacity import with_latest_capacity
from pyracast.plants.display_units import (
    DisplayUnitsPayload,
    display_units_for,
    plant_display_units,
)
from pyracast.plants.incident_forecasts import (
    MethodDayPower,
    incident_scenario,
    issue_power_intervals,
)
from pyracast.plants.intervals import (
    DEFAULT_FORECAST_INTERVAL_MINUTES,
    plant_forecast_interval,
    require_forecast_interval,
    select_interval_payload,
)
from pyracast.plants.issued_forecasts import Issued
from pyracast.plants.models import Plant
from pyracast.plants.numerics import PowerInterval
from pyracast.plants.regime import with_latest_regime
from pyracast.plants.report_identity import mail_plant_name
from pyracast.solar import Daylight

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


def _load_open_losses(
    delivery_id: int | None,
    plant_id: int,
    known_at: datetime,
    timezone: str,
    tomorrow: date,
) -> list[OpenLossPromptData]:
    def load() -> list[OpenLossPromptData]:
        try:
            return [
                serialize_open_loss_prompt(prompt)
                for prompt in open_loss_prompts_known_at(plant_id, known_at, timezone)
            ]
        except DamagedStoredDataError as damage:
            log_fault("plant", plant_id, tomorrow, "open_losses", damage)
            return []

    return isolate_open_loss_prompt(delivery_id, load, [])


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


class OpenLossPromptData(TypedDict):
    effect: str
    since: str
    question: str
    panels_mwp: float | None
    stations_out_count: int | None
    expected_return_on: str | None


def serialize_open_loss_prompt(prompt: OpenLossPrompt) -> OpenLossPromptData:
    return OpenLossPromptData(
        effect=prompt.effect.value,
        since=prompt.since.isoformat(),
        question=prompt.question.value,
        panels_mwp=prompt.panels_mwp,
        stations_out_count=prompt.stations_out_count,
        expected_return_on=(
            prompt.expected_return_on.isoformat() if prompt.expected_return_on is not None else None
        ),
    )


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
        with_latest_regime(with_latest_capacity(Plant.objects.select_related("region__tenant")))
        .filter(
            region_id=delivery.schedule.region_id,
            region__tenant_id=delivery.schedule.region.tenant_id,
        )
        .first()
    )


def _issued_day(
    day: date,
    issued: Issued | None,
    known_at: datetime,
    *,
    resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES,
) -> ReportDay:
    require_forecast_interval(resolution_minutes)
    issue = issued.issue if issued is not None else None
    row = ReportDay(
        assumed_state=assumed_state_payload(issued) if issued else None,
        forecast_basis=forecast_basis_payload(issued),
        date=day.isoformat(),
        slot_at=issue.slot_at.isoformat() if issue is not None else None,
        normal=None,
        outage=None,
        outage_status=None,
        incident_revision_ids=[],
        issue_id=issue.pk if issue else None,
    )
    if issued is None:
        return row
    issue = issued.issue
    served_minutes, raw_normal = select_interval_payload(issue.payloads, resolution_minutes)
    normal = deepcopy(cast(dict[str, Any], raw_normal))
    daylight = normal["daylight"]
    row["normal"] = normal
    hourly_steps = tuple(
        PowerInterval(
            datetime.fromisoformat(step["start"]),
            datetime.fromisoformat(step["end"]),
            step["power_mw"],
        )
        for step in cast(list[dict[str, Any]], issue.steps)
    )
    scenario_steps = issue_power_intervals(normal, served_minutes, hourly_steps=hourly_steps)
    method_day = MethodDayPower(
        scenario_steps,
        Daylight(
            tuple(
                (datetime.fromisoformat(window["start"]), datetime.fromisoformat(window["end"]))
                for window in daylight["windows"]
            ),
            datetime.fromisoformat(daylight["sunrise"])
            if daylight["sunrise"] is not None
            else None,
            datetime.fromisoformat(daylight["sunset"]) if daylight["sunset"] is not None else None,
            daylight["status"],
        ),
        issued.capacity,
        hourly_steps=hourly_steps if served_minutes == 15 else None,
    )
    scenario = incident_scenario(
        {
            "plant_id": issue.plant_id,
            "configuration_id": issue.configuration_id,
            "calibration_id": None,
            "result": normal,
        },
        day,
        served_minutes,
        known_at,
        evidence_changed=False,
        method_day=method_day,
    ).scenario
    if scenario is not None:
        row["outage"] = cast(dict[str, object], scenario["result"])
        row["outage_status"] = cast(str, scenario["status"])
        row["incident_revision_ids"] = cast(list[int], scenario["incident_revision_ids"])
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
    days: Mapping[date, Issued],
    *,
    plant: Plant | None,
    known_at: datetime,
    resolution_minutes: int | None = None,
) -> dict[str, object]:
    requested = plant_forecast_interval(plant, resolution_minutes)
    timezone = delivery.schedule.region.timezone
    today = delivery.scheduled_for.astimezone(ZoneInfo(timezone)).date()
    tomorrow = today + timedelta(days=1)
    units = (
        plant_display_units(plant, today=today)
        if plant is not None
        else display_units_for(None, None)
    )
    losses = (
        _load_open_losses(delivery.pk, plant.pk, known_at, timezone, tomorrow)
        if plant is not None
        else []
    )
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
            _issued_day(day, days.get(day), known_at, resolution_minutes=requested)
            for day in (today, tomorrow)
        ],
    )
    return cast(dict[str, object], context)

import logging
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from django.db import DatabaseError
from django.utils import translation

from pyracast.background.failures import log_failure
from pyracast.incidents.open_losses import open_loss_prompts_known_at
from pyracast.notifications.links import outages_url, plant_url
from pyracast.notifications.mail import message_payload, render_message
from pyracast.notifications.models import (
    NotificationDelivery,
    PreparedMessageFormat,
    PreparedMessageKind,
)
from pyracast.notifications.presentation import open_loss_prompts, report_summary
from pyracast.notifications.reminder_notice import due_line, reminder_footer_for
from pyracast.notifications.reminder_slot import (
    method_waiting,
    published_days,
    slot_days,
    update_slot,
)
from pyracast.notifications.rendering import (
    EMPTY_LOSS_PROMPT,
    ForecastMail,
    format_open_loss_prompt,
    render_forecast_bodies,
)
from pyracast.notifications.report_data import (
    isolate_open_loss_prompt,
    report_context,
    report_plant,
    serialize_open_loss_prompt,
)
from pyracast.notifications.send_window import next_check, overdue
from pyracast.plants.display_units import DisplayUnits
from pyracast.plants.intervals import plant_forecast_interval
from pyracast.plants.models import MethodIssue, Plant
from pyracast.update_clock import morning_of

logger = logging.getLogger(__name__)

FROZEN_FIELDS = (
    "snapshot",
    "method_issue",
    "today_issue",
    "prepared_at",
    "forecast_kind",
    "forecast_complete",
    "prepared_message",
)


@dataclass(frozen=True, slots=True)
class PreparedForecast:
    issue: MethodIssue | None
    today_issue: MethodIssue | None
    kind: PreparedMessageKind
    context: dict[str, object]


def compose(
    delivery: NotificationDelivery,
    now: datetime,
    *,
    plant: Plant | None = None,
    resolution_minutes: int | None = None,
) -> PreparedForecast:
    """Composes as of `now`: the issues, their reference morning and the outages."""
    today, tomorrow = slot_days(delivery)
    plant = plant if plant is not None else report_plant(delivery)
    requested = plant_forecast_interval(plant, resolution_minutes)
    days = published_days(delivery, plant.pk, now) if plant is not None else {}
    selection = days.get(tomorrow)
    issue = selection.issue if selection is not None else None
    if issue is None:
        kind = PreparedMessageKind.UNAVAILABLE
    elif issue.reference_at != update_slot(delivery, now):
        kind = PreparedMessageKind.SAVED_COMPLETE
    else:
        kind = PreparedMessageKind.CURRENT
    same_day = days.get(today)
    today_issue = same_day.issue if same_day is not None else None
    return PreparedForecast(
        issue=issue,
        today_issue=today_issue,
        kind=kind,
        context=report_context(
            delivery,
            days,
            plant=plant,
            known_at=now,
            resolution_minutes=requested,
        ),
    )


def freeze_outdated(delivery: NotificationDelivery, now: datetime) -> bool:
    prepared_at = delivery.prepared_at
    return prepared_at is not None and (
        overdue(delivery, now) or morning_of(now) > morning_of(prepared_at)
    )


def discard_freeze(delivery: NotificationDelivery) -> tuple[str, ...]:
    """Only for a delivery known not sent; returns the fields to save."""
    delivery.snapshot = delivery.method_issue = delivery.today_issue = None
    delivery.prepared_message = delivery.forecast_complete = delivery.prepared_at = None
    delivery.forecast_kind = ""
    return FROZEN_FIELDS


def defer_for_morning_forecast(delivery: NotificationDelivery, now: datetime) -> bool:
    """Never loads the stored message."""
    if NotificationDelivery.objects.filter(pk=delivery.pk, prepared_message__isnull=False).exists():
        return False
    plant = report_plant(delivery)
    if plant is None or not method_waiting(delivery, plant.pk, now):
        return False
    delivery.available_at = next_check(delivery, now)
    delivery.save(update_fields=("available_at",))
    return True


def _prompt_key(item: Mapping[str, Any]) -> tuple[object, ...]:
    panels = item["panels_mwp"]
    return (
        item["effect"],
        item["since"],
        item["question"],
        None if panels is None else float(panels),
        item["stations_out_count"],
        item.get("expected_return_on"),
    )


def _remaining_open_losses(
    context: Mapping[str, Any], frozen_losses: list[dict[str, Any]], now: datetime
) -> list[dict[str, Any]]:
    plant_id = context["plant_id"]
    if isinstance(plant_id, bool) or not isinstance(plant_id, int):
        raise ValueError("Frozen report context is missing plant_id.")
    fresh = [
        serialize_open_loss_prompt(prompt)
        for prompt in open_loss_prompts_known_at(plant_id, now, cast(str, context["timezone"]))
    ]
    available = Counter(_prompt_key(item) for item in fresh)
    kept: list[dict[str, Any]] = []
    for item in frozen_losses:
        key = _prompt_key(item)
        if available[key] > 0:
            available[key] -= 1
            kept.append(item)
    return kept


def _refresh_open_losses(
    delivery: NotificationDelivery, payload: dict[str, Any], now: datetime
) -> None:
    if delivery.transmit_started_at is not None:
        return
    context = payload.get("report_context")
    if not isinstance(context, dict):
        return
    frozen_losses = context.get("open_losses")
    if (
        not isinstance(frozen_losses, list)
        or not frozen_losses
        or not all(isinstance(item, dict) for item in frozen_losses)
    ):
        return
    try:
        kept = _remaining_open_losses(context, frozen_losses, now)
        if len(kept) == len(frozen_losses):
            return
        updated_context: dict[str, object] = {**context, "open_losses": kept}
        region = delivery.schedule.region
        with translation.override(delivery.language):
            rendered = render_forecast_bodies(
                prepared_at=delivery.prepared_at or delivery.scheduled_for,
                report_context=updated_context,
                stale=delivery.forecast_kind == PreparedMessageKind.SAVED_COMPLETE,
                mail=ForecastMail(
                    footer=reminder_footer_for(
                        cast(str, updated_context["workspace_name"]),
                        cast(str, updated_context["plant_name"]),
                    ),
                    plant_url=plant_url(region),
                    outages_url=outages_url(region),
                    edition=None,
                    due_line=cast(str, payload["due_line"]),
                ),
                subject=cast(str, payload["subject"]),
            )
        updated_payload: dict[str, object] = {
            **payload,
            "body": rendered["body"],
            "html": rendered["html"],
            "report_context": updated_context,
        }
        NotificationDelivery.objects.filter(
            pk=delivery.pk, transmit_started_at__isnull=True
        ).update(prepared_message=updated_payload)
    except DatabaseError:
        raise
    except Exception as error:
        log_failure(logger, "notification_open_loss_refresh_failed", error, delivery_id=delivery.pk)
        return
    delivery.prepared_message = updated_payload


def _prepare_loss_prompt(
    delivery: NotificationDelivery, context: Mapping[str, object]
) -> Mapping[str, object] | None:
    raw_losses = cast(list[Mapping[str, Any]], context.get("open_losses", []))
    units = DisplayUnits.from_payload(cast(Mapping[str, Any] | None, context.get("display_units")))
    mail = ForecastMail(
        footer="",
        plant_url="",
        outages_url=outages_url(delivery.schedule.region),
    )

    def format_prompt() -> Mapping[str, object]:
        prompts = open_loss_prompts(raw_losses)
        with translation.override(delivery.language):
            return format_open_loss_prompt(prompts, units, mail)

    return isolate_open_loss_prompt(delivery.pk, format_prompt, None)


def prepare_delivery(delivery: NotificationDelivery, now: datetime) -> None:
    if delivery.prepared_message is None:
        _freeze(delivery, compose(delivery, now), now)
    elif delivery.prepared_message.get("format") != PreparedMessageFormat.PLAIN:
        _refresh_open_losses(delivery, delivery.prepared_message, now)


def _freeze(
    delivery: NotificationDelivery,
    prepared: PreparedForecast,
    prepared_at: datetime,
) -> None:
    delivery.snapshot, delivery.method_issue = None, prepared.issue
    context = prepared.context
    loss_prompt = _prepare_loss_prompt(delivery, context)
    if loss_prompt is None:
        context = {**context, "open_losses": []}
        loss_prompt = EMPTY_LOSS_PROMPT
    tomorrow = cast(list[dict[str, object]], context["days"])[1]
    normal = cast(dict[str, object] | None, tomorrow["normal"])
    message = render_message(
        delivery,
        context,
        prepared_at=prepared_at,
        stale=prepared.kind == PreparedMessageKind.SAVED_COMPLETE,
        loss_prompt=loss_prompt,
    )
    with translation.override(delivery.language):
        frozen_due_line = due_line(delivery)
    delivery.today_issue = prepared.today_issue if message.attachments else None
    payload: dict[str, object] = dict(message_payload(message))
    payload["report_context"] = context
    payload["due_line"] = frozen_due_line
    delivery.prepared_message = payload
    delivery.forecast_kind = prepared.kind
    delivery.forecast_complete = report_summary(normal).get("energy_mwh") is not None
    delivery.prepared_at = prepared_at
    NotificationDelivery.objects.filter(pk=delivery.pk, prepared_message__isnull=True).update(
        snapshot=None,
        method_issue=delivery.method_issue,
        today_issue=delivery.today_issue,
        prepared_message=payload,
        forecast_kind=delivery.forecast_kind,
        forecast_complete=delivery.forecast_complete,
        prepared_at=prepared_at,
    )

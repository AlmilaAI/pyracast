from dataclasses import dataclass
from datetime import datetime
from typing import cast

from pyracast.notifications.mail import message_payload, render_message
from pyracast.notifications.models import NotificationDelivery, PreparedMessageKind
from pyracast.notifications.presentation import report_summary
from pyracast.notifications.reminder_slot import (
    method_waiting,
    published_days,
    slot_days,
    update_slot,
)
from pyracast.notifications.report_data import report_context, report_plant
from pyracast.notifications.send_window import next_check, overdue
from pyracast.plants.intervals import DEFAULT_FORECAST_INTERVAL_MINUTES, require_forecast_interval
from pyracast.plants.models import MethodIssue, Plant
from pyracast.update_clock import morning_of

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
    resolution_minutes: int = DEFAULT_FORECAST_INTERVAL_MINUTES,
) -> PreparedForecast:
    """Composes as of `now`: the issues, their reference morning and the outages."""
    require_forecast_interval(resolution_minutes)
    today, tomorrow = slot_days(delivery)
    plant = plant if plant is not None else report_plant(delivery)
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
            resolution_minutes=resolution_minutes,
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


def prepare_delivery(delivery: NotificationDelivery, now: datetime) -> None:
    if delivery.prepared_message is None:
        _freeze(delivery, compose(delivery, now), now)


def _freeze(
    delivery: NotificationDelivery,
    prepared: PreparedForecast,
    prepared_at: datetime,
) -> None:
    delivery.snapshot, delivery.method_issue = None, prepared.issue
    context = prepared.context
    tomorrow = cast(list[dict[str, object]], context["days"])[1]
    normal = cast(dict[str, object] | None, tomorrow["normal"])
    message = render_message(
        delivery,
        context,
        prepared_at=prepared_at,
        stale=prepared.kind == PreparedMessageKind.SAVED_COMPLETE,
    )
    delivery.today_issue = prepared.today_issue if message.attachments else None
    payload: dict[str, object] = dict(message_payload(message))
    payload["report_context"] = context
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

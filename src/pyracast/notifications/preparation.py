from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import cast
from zoneinfo import ZoneInfo

from pyracast.notifications.mail import message_payload, render_message
from pyracast.notifications.models import NotificationDelivery, PreparedMessageKind
from pyracast.notifications.presentation import report_summary
from pyracast.notifications.reminder_slot import method_waiting, update_slot
from pyracast.notifications.report_data import report_context, report_plant
from pyracast.notifications.send_window import next_check
from pyracast.plants.issued_forecasts import issue_is_stale, issued_days
from pyracast.plants.models import MethodIssue, Plant


@dataclass(frozen=True, slots=True)
class PreparedForecast:
    issue: MethodIssue | None
    today_issue: MethodIssue | None
    kind: PreparedMessageKind
    context: dict[str, object]


def _days(delivery: NotificationDelivery) -> tuple[date, date]:
    today = delivery.scheduled_for.astimezone(ZoneInfo(delivery.schedule.region.timezone)).date()
    return today, today + timedelta(days=1)


def compose(
    delivery: NotificationDelivery, now: datetime, *, plant: Plant | None = None
) -> PreparedForecast:
    today, tomorrow = _days(delivery)
    plant = plant if plant is not None else report_plant(delivery)
    days = (
        issued_days(
            plant.pk,
            today,
            tomorrow,
            known_by=min(now, delivery.preparation_deadline),
            slot_until=delivery.scheduled_for,
        )
        if plant is not None
        else {}
    )
    slot = delivery.scheduled_for
    selection = days.get(tomorrow)
    issue = selection.issue if selection is not None else None
    if issue is None:
        kind = PreparedMessageKind.UNAVAILABLE
    elif issue.reference_at != update_slot(delivery, slot) or issue_is_stale(issue, now):
        kind = PreparedMessageKind.SAVED_COMPLETE
    else:
        kind = PreparedMessageKind.CURRENT
    same_day = days.get(today)
    today_issue = same_day.issue if same_day is not None else None
    return PreparedForecast(
        issue=issue,
        today_issue=today_issue,
        kind=kind,
        context=report_context(delivery, days, plant=plant, known_at=slot),
    )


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

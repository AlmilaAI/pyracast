from collections.abc import Callable
from datetime import datetime
from typing import Any

import httpx
import pytest
from django.core import mail

from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.reminder_slot import update_slot
from tests.support.morning import (
    AFTER,
    CATCH_UP,
    ICON,
    MINUTE,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    WINDOW,
    Morning,
    is_gate,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning
from tests.support.weather_loads import verified_absence

pytestmark = pytest.mark.django_db(transaction=True)


def arrival(scenario: Morning, at: datetime) -> Callable[[httpx.Request], httpx.Response]:
    return lambda request: (
        verified_absence(request)
        if is_gate(request, ICON) and scenario.now < at
        else weather(request)
    )


def send(scenario: Morning, when: datetime) -> NotificationDelivery:
    delivery = NotificationDelivery.objects.get(
        schedule__region=scenario.system.region, scheduled_for=when
    )
    process_notification(delivery.pk, scenario.now)
    delivery.refresh_from_db()
    return delivery


def assert_current(delivery: NotificationDelivery, label: datetime) -> None:
    assert delivery.status == "sent"
    assert delivery.forecast_kind == "current"
    assert delivery.method_issue is not None
    assert delivery.method_issue.target_date == TOMORROW
    assert delivery.method_issue.slot_at == label
    assert delivery.prepared_message is not None
    assert "Newer forecast data was not available." not in delivery.prepared_message["body"]


@pytest.mark.parametrize("missing", [False, True])
def test_early_email_waits_for_the_window_and_uses_the_same_issue_as_nine(
    morning: Morning, missing: bool
) -> None:
    ReminderSchedule.objects.filter(region=morning.system.region).update(
        times=["08:45", "09:00", "09:15"]
    )
    morning.hold_previous()
    morning_version(morning)
    morning.transport(arrival(morning, CATCH_UP[1] if missing else REFERENCE + 7 * MINUTE))
    morning.cycle(REFERENCE + TICK)
    early = WINDOW[1]
    morning.cycle(early + TICK)
    delivery = NotificationDelivery.objects.get(
        schedule__region=morning.system.region, scheduled_for=early
    )
    assert update_slot(delivery, delivery.scheduled_for) == REFERENCE
    assert delivery.preparation_deadline == REFERENCE + 20 * MINUTE
    job = morning.job()
    assert (job.phase, job.status, job.available_at) == ("window", "retry", WINDOW[2])
    delivery = send(morning, early)
    assert delivery.prepared_message is None
    assert delivery.attempts == 0
    issue_at = WINDOW[3] if missing else WINDOW[2]
    for check in WINDOW[2:]:
        if check <= issue_at:
            morning.cycle(check + TICK)
    delivery = send(morning, early)
    assert_current(delivery, REFERENCE)
    assert delivery.method_issue is not None
    assert delivery.method_issue.issued_at == issue_at + TICK
    nine = REFERENCE + 20 * MINUTE
    morning.cycle(nine + TICK)
    assert_current(send(morning, nine), REFERENCE)
    if missing:
        assert morning.job().available_at == CATCH_UP[0]
        quarter_past = nine + 15 * MINUTE
        morning.cycle(quarter_past + TICK)
        assert_current(send(morning, quarter_past), REFERENCE)


def test_catch_up_keeps_the_sent_email_and_is_current_in_the_next_email(morning: Morning) -> None:
    morning.hold_previous()
    morning_version(morning)
    morning.transport(arrival(morning, REFERENCE + 40 * MINUTE))
    for check in WINDOW:
        morning.cycle(check + TICK)
    nine = REFERENCE + 20 * MINUTE
    morning.cycle(nine)
    first = send(morning, nine)
    assert_current(first, REFERENCE)
    assert first.method_issue is not None
    assert first.method_issue.issued_at == WINDOW[-1] + TICK
    frozen: tuple[Any, ...] = (
        first.pk,
        first.method_issue_id,
        first.prepared_message,
        first.sent_at,
    )
    assert len(mail.outbox) == 1

    morning.cycle(CATCH_UP[0] + TICK)
    checks = morning.rows().filter(slot_at=CATCH_UP[0])
    assert list(checks.values_list("target_date", "reference_at")) == [
        (day, REFERENCE) for day in (TODAY, TOMORROW, AFTER)
    ]
    first = send(morning, nine)
    assert (first.pk, first.method_issue_id, first.prepared_message, first.sent_at) == frozen
    assert NotificationDelivery.objects.filter(scheduled_for=nine).count() == 1
    assert len(mail.outbox) == 1

    ten = nine + 60 * MINUTE
    morning.cycle(ten + TICK)
    assert_current(send(morning, ten), CATCH_UP[0])
    assert len(mail.outbox) == 2


def test_service_outage_keeps_tomorrows_held_forecast_current(morning: Morning) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.transport(lambda _: httpx.Response(503))
    for check in WINDOW:
        morning.cycle(check + TICK)
    nine = REFERENCE + 20 * MINUTE
    morning.cycle(nine)
    assert_current(send(morning, nine), REFERENCE)

from collections.abc import Callable
from datetime import datetime
from typing import Any

import httpx
import pytest
from django.core import mail

from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from tests.support.morning import (
    AFTER,
    CATCH_UP,
    GATE_ICON,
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

SEND = REFERENCE + 20 * MINUTE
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
    assert "The forecast could not be updated." not in delivery.prepared_message["body"]


def test_the_email_uses_the_last_check_before_it(morning: Morning) -> None:
    morning.hold_previous()
    morning_version(morning)
    morning.transport(arrival(morning, WINDOW[-1]))
    for check in WINDOW:
        morning.cycle(check + TICK)
    morning.cycle(SEND)
    delivery = send(morning, SEND)
    assert_current(delivery, REFERENCE)
    assert delivery.method_issue is not None
    icon = delivery.method_issue.inputs["target_runs"][ICON]
    assert icon["initialised_at"] == GATE_ICON.isoformat()
    assert len(mail.outbox) == 1


def test_a_later_check_keeps_the_sent_email(morning: Morning) -> None:
    morning.hold_previous()
    morning_version(morning)
    morning.transport(arrival(morning, CATCH_UP[0]))
    for check in WINDOW:
        morning.cycle(check + TICK)
    morning.cycle(SEND)
    first = send(morning, SEND)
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
    first = send(morning, SEND)
    assert (first.pk, first.method_issue_id, first.prepared_message, first.sent_at) == frozen
    assert NotificationDelivery.objects.filter(scheduled_for=SEND).count() == 1
    assert len(mail.outbox) == 1


def test_service_outage_keeps_tomorrows_held_forecast_current(morning: Morning) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.transport(lambda _: httpx.Response(503))
    for check in WINDOW:
        morning.cycle(check + TICK)
    morning.cycle(SEND)
    assert_current(send(morning, SEND), REFERENCE)
# Run once beside this change.

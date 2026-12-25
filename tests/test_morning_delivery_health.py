from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx
import pytest
from django.core import mail
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.background.deadlines import DISPATCH_POLL_SECONDS
from pyracast.hosted_weather.models import WeatherFeed
from pyracast.notifications.models import NotificationDelivery
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import KINDS, METHOD_ISSUE, register_actors
from tests.support.late_morning import SEND
from tests.support.morning import (
    DAY,
    ICON,
    MINUTE,
    REFERENCE,
    TOMORROW,
    WINDOW,
    Morning,
    is_gate,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning
from tests.support.weather_loads import complete_horizon, seed_held, verified_absence

pytestmark = pytest.mark.django_db(transaction=True)

CYCLE = timedelta(seconds=DISPATCH_POLL_SECONDS)
WALK_START = REFERENCE.replace(minute=30)
WALK_END = REFERENCE.replace(hour=7, minute=30)
ICON_GATE_PUBLISHED = REFERENCE.replace(hour=6, minute=20)


@dataclass
class HealthyWorker:
    """Processes every message a dispatcher cycle publishes at once, as idle workers would."""

    morning: Morning

    def cycle(self, at: datetime) -> None:
        self.morning.now = at
        broker = StubBroker()
        actors = register_actors(broker)
        for _, operation in phases(actors, at):
            assert not operation().error
        messages = [
            Message.decode(queue.get_nowait())
            for queue in broker.queues.values()
            for _ in range(queue.qsize())
        ]
        broker.close()
        workers = {kind.actor: kind.deliver for kind in KINDS}
        for message in sorted(messages, key=lambda sent: sent.actor_name != METHOD_ISSUE.actor):
            workers[message.actor_name](int(message.args[0]))


def every(step: timedelta, start: datetime, end: datetime) -> Iterator[datetime]:
    at = start
    while at <= end:
        yield at
        at += step


def production_cycles(start: datetime, end: datetime) -> Iterator[datetime]:
    # Away from 05:35-06:35 UTC one cycle a minute keeps the walk short and reads every minute.
    busy_from, busy_until = start.replace(minute=35), start.replace(hour=6, minute=35)
    at = start
    while at <= end:
        yield at
        at += CYCLE if busy_from <= at < busy_until else MINUTE


def late_icon_gate(morning: Morning) -> Callable[[httpx.Request], httpx.Response]:
    def answer(request: httpx.Request) -> httpx.Response:
        if morning.now < ICON_GATE_PUBLISHED and is_gate(request, ICON):
            return verified_absence(request)
        return weather(request)

    return answer


# Walks a two-hour morning at production cadence with minute-by-minute health reads.
@pytest.mark.timeout(900)
@pytest.mark.parametrize(
    ("weather_run", "first_issue_at", "phase"),
    [("on_time", WINDOW[0], "window"), ("late_run", WINDOW[-1], "catch_up")],
)
def test_a_normal_morning_raises_no_delivery_alarm_at_any_minute(
    morning: Morning, weather_run: str, first_issue_at: datetime, phase: str
) -> None:
    worker = HealthyWorker(morning)
    morning_version(morning)
    last_day = WALK_START.date() - 2 * DAY
    seed_held(
        morning.plant,
        complete_horizon(WeatherFeed.objects.get().entry_first_day, last_day),
        fetched_at=WALK_START - DAY - timedelta(hours=6),
    )
    # Prepare yesterday at the window checks and the send time. Poll today at production cadence.
    for at in every(5 * MINUTE, WALK_START - DAY, WALK_END - DAY):
        worker.cycle(at)
    assert len(mail.outbox) == 1
    mail.outbox.clear()
    if weather_run == "late_run":
        morning.transport(late_icon_gate(morning))

    cycles = set(production_cycles(WALK_START, WALK_END))
    readings = set(every(MINUTE, WALK_START, WALK_END))
    alarms = {}
    for at in sorted(cycles | readings):
        if at in readings:
            alarms[at] = delivery_health(at).alarms
        if at in cycles:
            worker.cycle(at)

    assert {at: raised for at, raised in alarms.items() if raised} == {}
    first = morning.rows().filter(reference_at=REFERENCE, target_date=TOMORROW).first()
    assert first is not None
    assert (first.status, first.issued_at, first.slot_at) == ("issued", first_issue_at, REFERENCE)
    assert morning.job().phase == phase
    latest = morning.rows().filter(target_date=TOMORROW, slot_at__lte=SEND).latest("slot_at")
    delivery = NotificationDelivery.objects.get(scheduled_for__gte=REFERENCE)
    assert (delivery.scheduled_for, delivery.status, delivery.method_issue_id) == (
        SEND,
        "sent",
        latest.pk,
    )
    assert len(mail.outbox) == 1

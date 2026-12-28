from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx
import pytest
from django.core import mail
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.background.deadlines import DISPATCH_POLL_SECONDS, HEARTBEAT_LAG
from pyracast.hosted_weather.models import WeatherFeed
from pyracast.notifications.models import NotificationDelivery
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import KINDS, METHOD_ISSUE, register_actors
from pyracast.update_clock import QUIET_AFTER, QUIET_BEFORE
from tests.support.late_morning import SEND
from tests.support.morning import (
    CATCH_UP,
    DAY,
    ICON,
    REFERENCE,
    TOMORROW,
    WINDOW,
    Morning,
    is_gate,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning
from tests.support.weather_loads import (
    WeatherKey,
    complete_horizon,
    seed_held,
    verified_absence,
)

pytestmark = pytest.mark.django_db(transaction=True)

CYCLE = timedelta(seconds=DISPATCH_POLL_SECONDS)
WALK_START = REFERENCE - QUIET_BEFORE
WALK_END = REFERENCE.replace(hour=7, minute=30)
CLOCKS = (
    *WINDOW,
    SEND,
    REFERENCE + QUIET_AFTER,
    *(check for check in CATCH_UP if check < WALK_END),
)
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


def walked_cycles() -> list[datetime]:
    # The production cycles left out here find no work of the morning. Only a cycle changes stored
    # state, so an alarm that rises between two walked cycles still stands at the later reading.
    marks = {
        WALK_START + n * HEARTBEAT_LAG for n in range((WALK_END - WALK_START) // HEARTBEAT_LAG)
    }
    around_clocks = {at + offset for at in CLOCKS for offset in (-CYCLE, timedelta(0), CYCLE)}
    return sorted(marks | around_clocks | {WALK_END})


def late_icon_gate(morning: Morning) -> Callable[[httpx.Request], httpx.Response]:
    def answer(request: httpx.Request) -> httpx.Response:
        if morning.now < ICON_GATE_PUBLISHED and is_gate(request, ICON):
            return verified_absence(request)
        return weather(request)

    return answer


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
    for at in (WALK_START, *CLOCKS, WALK_END):
        worker.cycle(at - DAY)
    assert len(mail.outbox) == 1
    mail.outbox.clear()
    # The seeded day starts too late for its email, which stays listed for a week.
    NotificationDelivery.objects.filter(status="skipped").delete()
    # Overnight collection holds the 18 UTC runs before the 08:30 morning window begins.
    from pyracast.openmeteo.series import Model
    from pyracast.weather_centres.state import record_hosted_arrival

    overnight_start = datetime(2026, 12, 2, 18, tzinfo=morning.now.tzinfo)
    overnight_models = (Model.ECMWF_IFS025, Model.ECMWF_AIFS025_SINGLE, Model.GFS_GLOBAL)
    overnight_at = WALK_START - timedelta(hours=4)
    seed_held(
        morning.plant,
        {WeatherKey(model, overnight_start) for model in overnight_models},
        fetched_at=overnight_at,
    )
    for model in overnight_models:
        record_hosted_arrival(model, overnight_start, overnight_at)
    if weather_run == "late_run":
        morning.transport(late_icon_gate(morning))

    alarms = {}
    for at in walked_cycles():
        alarms[at] = delivery_health(at).alarms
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

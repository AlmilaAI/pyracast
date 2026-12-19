from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Self
from uuid import uuid4

import httpx
import pytest
from django.conf import LazySettings
from django.core import mail
from dramatiq import Actor, Message
from dramatiq.brokers.stub import StubBroker

from pyracast.background.deadlines import DISPATCH_POLL_SECONDS
from pyracast.forecasts.models import CollectionJob
from pyracast.hosted_weather.models import WeatherFeed
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.notifications.models import NotificationDelivery
from pyracast.orchestration.delivery_health import DISPATCH_LAG, delivery_health
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import COLLECTION, KINDS, METHOD_ISSUE, register_actors
from tests.support.history_provider import HistoricalFixture
from tests.support.jobs import calculate, collect
from tests.support.late_morning import SECOND, send_reminders_at
from tests.support.method_issues import pending_slot
from tests.support.morning import (
    CATCH_UP,
    DAY,
    ICON,
    MINUTE,
    REFERENCE,
    TOMORROW,
    WINDOW,
    Morning,
    build_morning,
    is_gate,
    morning_version,
    weather,
)
from tests.support.weather_loads import complete_horizon, seed_held, verified_absence

pytestmark = pytest.mark.django_db(transaction=True)

CYCLE = timedelta(seconds=DISPATCH_POLL_SECONDS)
WALK_START = REFERENCE.replace(minute=30)
WALK_END = REFERENCE.replace(hour=7, minute=30)
ICON_GATE_PUBLISHED = REFERENCE.replace(hour=6, minute=20)
REMINDERS = {
    "08:45": REFERENCE + 5 * MINUTE,
    "09:00": REFERENCE + 20 * MINUTE,
    "10:00": REFERENCE + 80 * MINUTE,
}


@pytest.fixture
def morning(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Morning:
    scenario = build_morning(monkeypatch, settings)
    # recorded_access enables DEBUG; disable it to avoid logging 40k+ queries per walk.
    settings.DEBUG = False
    return scenario


@dataclass
class HealthyWorker:
    """Processes every message a dispatcher cycle publishes at once, as idle workers would."""

    morning: Morning
    attends: Callable[[CollectionJob], bool] = lambda _: True
    collections: dict[int, list[datetime]] = field(default_factory=dict)
    _broker: StubBroker = field(default_factory=StubBroker, init=False, repr=False)
    _actors: dict[str, Actor[[int], None]] = field(init=False, repr=False)
    _workers: dict[str, Callable[[int], None]] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._actors = register_actors(self._broker)
        self._workers = {kind.actor: kind.deliver for kind in KINDS} | {
            COLLECTION.actor: self._collect
        }

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self._broker.close()

    def cycle(self, at: datetime) -> None:
        self.morning.now = at
        for _, operation in phases(self._actors, at):
            assert not operation().error
        messages = [
            Message.decode(queue.get_nowait())
            for queue in self._broker.queues.values()
            for _ in range(queue.qsize())
        ]
        for message in sorted(messages, key=lambda sent: sent.actor_name != METHOD_ISSUE.actor):
            self._workers[message.actor_name](int(message.args[0]))

    def _collect(self, job_id: int) -> None:
        if not self.attends(CollectionJob.objects.get(pk=job_id)):
            return
        now = self.morning.now
        assert collect(job_id, HistoricalFixture(now), calculate, now)
        self.collections.setdefault(job_id, []).append(now)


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


def walk(
    worker: HealthyWorker,
    cycles: Iterable[datetime],
    readings: Iterable[datetime],
    read: Callable[[datetime], object],
) -> dict[datetime, object]:
    """Reads before the cycle of the same moment, when a held job has waited longest."""
    cycle_at, read_at = set(cycles), set(readings)
    seen: dict[datetime, object] = {}
    for at in sorted(cycle_at | read_at):
        if at in read_at:
            seen[at] = read(at)
        if at in cycle_at:
            worker.cycle(at)
    return seen


def morning_slot_collections(morning: Morning) -> list[CollectionJob]:
    return list(
        CollectionJob.objects.filter(binding=morning.system.binding, scheduled_for=REFERENCE)
    )


# Walks a two-hour morning at production cadence with minute-by-minute health reads.
@pytest.mark.timeout(900)
@pytest.mark.parametrize(
    ("weather_run", "first_issue_at", "phase"),
    [("on_time", WINDOW[0], "window"), ("late_run", WINDOW[-1], "catch_up")],
)
def test_a_normal_morning_raises_no_delivery_alarm_at_any_minute(
    morning: Morning, weather_run: str, first_issue_at: datetime, phase: str
) -> None:
    morning_version(morning)
    send_reminders_at(morning, *REMINDERS)
    last_day = WALK_START.date() - 2 * DAY
    seed_held(
        morning.plant,
        complete_horizon(WeatherFeed.objects.get().entry_first_day, last_day),
        fetched_at=WALK_START - DAY - timedelta(hours=6),
    )
    with HealthyWorker(morning) as worker:
        # Prepare yesterday at the window checks and reminder times;
        # poll today at production cadence.
        for at in every(5 * MINUTE, WALK_START - DAY, WALK_END - DAY):
            worker.cycle(at)
        previous = CollectionJob.objects.filter(
            binding=morning.system.binding, scheduled_for=REFERENCE - DAY
        )
        assert dict(previous.values_list("endpoint", "status")) == {
            "forecasts": "succeeded",
            "estimated_actuals": "succeeded",
        }
        assert len(mail.outbox) == len(REMINDERS)
        mail.outbox.clear()
        if weather_run == "late_run":
            morning.transport(late_icon_gate(morning))

        alarms = walk(
            worker,
            production_cycles(WALK_START, WALK_END),
            every(MINUTE, WALK_START, WALK_END),
            lambda at: delivery_health(at).alarms,
        )

    assert {at: raised for at, raised in alarms.items() if raised} == {}
    first = morning.rows().filter(reference_at=REFERENCE, target_date=TOMORROW).first()
    assert first is not None
    assert (first.status, first.issued_at, first.slot_at) == ("issued", first_issue_at, REFERENCE)
    assert morning.job().phase == phase
    collections = morning_slot_collections(morning)
    assert {job.endpoint for job in collections} == {"forecasts", "estimated_actuals"}
    for job in collections:
        assert job.status == "succeeded"
        assert worker.collections[job.pk][0] > first_issue_at
    deliveries = NotificationDelivery.objects.filter(scheduled_for__gte=REFERENCE)
    assert {delivery.scheduled_for: delivery.status for delivery in deliveries} == dict.fromkeys(
        REMINDERS.values(), "sent"
    )
    assert deliveries.get(scheduled_for=REMINDERS["08:45"]).method_issue_id == first.pk
    assert len(mail.outbox) == len(REMINDERS)


def lease_the_morning_job(morning: Morning, until: datetime) -> None:
    job = pending_slot(morning.plant, REFERENCE)
    MethodSlotJob.objects.filter(pk=job.pk).update(
        status="running", lease_token=uuid4(), lease_expires_at=until
    )


@pytest.mark.parametrize(
    ("stall", "last_held_cycle"),
    [
        ("released", WINDOW[-1]),
        ("hold_bound", CATCH_UP[0] - CYCLE),
        ("dispatcher_stopped", REFERENCE + 7 * MINUTE),
    ],
)
def test_a_stalled_morning_collection_is_overdue_one_lag_after_its_last_held_cycle(
    morning: Morning, stall: str, last_held_cycle: datetime
) -> None:
    morning_version(morning)
    morning.transport(late_icon_gate(morning))
    if stall == "hold_bound":
        lease_the_morning_job(morning, REFERENCE + 60 * MINUTE)
    overdue_after = last_held_cycle + DISPATCH_LAG
    end = overdue_after + 5 * MINUTE
    last_cycle = last_held_cycle if stall == "dispatcher_stopped" else end
    readings = {*every(MINUTE, WALK_START, end), overdue_after, overdue_after + SECOND}

    with HealthyWorker(morning, attends=lambda job: job.scheduled_for != REFERENCE) as worker:
        overdue = walk(
            worker,
            every(CYCLE, WALK_START, last_cycle),
            readings,
            lambda at: delivery_health(at).counts["overdue_collections"],
        )

    assert overdue == {at: 2 if at > overdue_after else 0 for at in readings}
    assert {job.status for job in morning_slot_collections(morning)} == {"pending"}

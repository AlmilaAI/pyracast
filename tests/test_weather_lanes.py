import re
from collections.abc import Callable
from datetime import date, datetime, timedelta
from decimal import Decimal
from threading import Barrier, BrokenBarrierError, Event, Lock
from typing import Any
from uuid import uuid4

import httpx
import pytest
from django.conf import LazySettings
from django.db import OperationalError, connection
from django.db.models import QuerySet
from dramatiq import Message
from psycopg.errors import LockNotAvailable

from pyracast.hosted_weather import capacity
from pyracast.hosted_weather.capacity import Admission, admission, item_spec
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunEvidence,
    HostedRunRecheck,
    Usage,
    WeatherFeed,
    WeatherPointSpend,
    WeatherPurchaseAttempt,
    WeatherReceipt,
    WeatherService,
)
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.method_forecasts import retrospective_throttle, weather_lanes
from pyracast.method_forecasts import weather_history_delivery as delivery
from pyracast.method_forecasts.weather_history_reservations import ArmedCall, arm_weather_calls
from pyracast.method_forecasts.weather_lanes import WeatherLanes
from pyracast.openmeteo import fetch
from pyracast.openmeteo.access import Road, configured_access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.child import NOT_READY, RUNS_SIDE_BY_SIDE
from pyracast.openmeteo.series import HourWindow, Model, Point
from pyracast.orchestration import background
from pyracast.orchestration.background import publish_next_weather
from tests.support.rabbitmq import install_fake_rabbitmq
from tests.support.weather_loads import (
    AS_OF,
    DAY,
    ENTRY_START,
    MIDNIGHT_MODELS,
    SECOND,
    TODAY,
    WEATHER_ACTOR,
    WeatherKey,
    WeatherScenario,
    charged,
    midnight,
    missing_keys,
    new_load,
    plant_without_weather,
    read_by_one_reader,
    request_key,
    stored_payload,
    verified_absence,
    weather_answer,
)
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)

APRIL = date(2026, 4, 1)


def _fixed_leads(count: int) -> set[WeatherKey]:
    return {
        WeatherKey(MIDNIGHT_MODELS[at % 4], midnight(APRIL + at // 4 * DAY), "fixed_24h")
        for at in range(count)
    }


def _recent_runs(count: int) -> set[WeatherKey]:
    return {
        WeatherKey(MIDNIGHT_MODELS[at % 4], midnight(ENTRY_START + at // 4 * DAY))
        for at in range(count)
    }


@pytest.fixture
def free_road(weather: WeatherScenario) -> Callable[..., WeatherFeed]:
    """A point that lacks these weather days, with the paid road out of use."""

    def open_load(missing: set[WeatherKey], *, first: date = APRIL) -> WeatherFeed:
        load = new_load(weather, missing_keys(weather, missing, first=first))
        WeatherService.objects.filter(mode="paid").update(in_use=False)
        return load

    return open_load


def test_many_store_runs_share_one_reader_beside_the_calls_of_the_free_service(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    recent, old = _recent_runs(RUNS_SIDE_BY_SIDE + 4), _fixed_leads(5)
    load = free_road(recent | old)
    answered = Event()

    def answer(request: httpx.Request) -> httpx.Response:
        answered.set()
        return weather_answer(request)

    def read(model: Model, point: Point, run: datetime, hours: int) -> dict[str, object]:
        # The first reader ends only after the free service was asked beside it.
        assert answered.wait(10)
        return stored_payload(model, point, run, hours)

    weather.answer = answer
    readers = read_by_one_reader(weather.monkeypatch, read)
    weather.slice(load.pk)

    assert [len(runs) for runs in readers] == [RUNS_SIDE_BY_SIDE, 4]
    assert {WeatherKey(model, run) for runs in readers for model, run in runs} == recent
    assert {request_key(request) for _, request in weather.requests} == old
    load.refresh_from_db()
    assert (load.entry_remaining_items, load.failures, charged(load)) == (0, 0, 5)
    assert load.entry_complete_at is not None
    assert not WeatherReceipt.objects.exclude(status="settled").exists()


def test_free_calls_beside_each_other_leave_places_for_live_work(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    load = free_road(_fixed_leads(9))
    together = Barrier(capacity.FREE_HISTORY_AT_ONCE)
    # None of the three is back before the service was looked at.
    looked = Barrier(capacity.FREE_HISTORY_AT_ONCE)
    under_way, most, counting = 0, 0, Lock()
    live: list[object] = []

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal under_way, most
        with counting:
            under_way += 1
            most = max(most, under_way)
        try:
            if together.wait(0.5) == 0:
                service = WeatherService.objects.select_related("active_terms").get(mode="free")
                access = configured_access().by(Road.FREE)
                live.append(
                    admission(service, access, item_spec("single_run"), Usage.MORNING, AS_OF)
                )
                live.append(admission(service, access, item_spec("single_run"), Usage.ENTRY, AS_OF))
                connection.close()
            looked.wait(10)
        except BrokenBarrierError:
            together.reset()
        with counting:
            under_way -= 1
        return weather_answer(request)

    weather.answer = answer
    weather.slice(load.pk)

    assert len(weather.requests) == 9
    assert most == capacity.FREE_HISTORY_AT_ONCE == 3
    assert isinstance(live[0], Admission)
    assert live[1] == capacity.PROCESSING_BUSY


def test_a_full_minute_is_waited_for_within_the_turn(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    load = free_road(_fixed_leads(7))
    # Four requests of history a minute.
    weather.monkeypatch.setattr(capacity, "FREE_ROAD_SHARE", Decimal("0.0085"))
    weather.slice(load.pk)

    assert [at - AS_OF for at, _ in weather.requests] == [timedelta()] * 4 + [61 * SECOND] * 3
    load.refresh_from_db()
    assert (load.status, load.failures, load.entry_remaining_items) == ("active", 0, 0)


def test_a_full_hour_closes_the_free_lane_and_leaves_the_store_open(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    recent = _recent_runs(3)
    load = free_road(_fixed_leads(6) | recent)
    readers = read_by_one_reader(weather.monkeypatch)
    real = capacity.free_window_usage

    def almost_full(*args: Any) -> tuple[tuple[str, Decimal, int | None], ...]:
        return tuple(
            (name, used + (3198 if name == "hour" else 0), limit)
            for name, used, limit in real(*args)
        )

    weather.monkeypatch.setattr(capacity, "free_window_usage", almost_full)
    weather.slice(load.pk)

    assert len(weather.requests) == 2
    assert [len(runs) for runs in readers] == [3]
    load.refresh_from_db()
    assert (load.status, load.failures, load.entry_remaining_items) == ("active", 0, 4)


def test_a_refusal_counts_once_and_keeps_the_answers_beside_it(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    load = free_road(_fixed_leads(12))
    together = Barrier(3)
    asked: list[int] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(1)
        if len(asked) <= 3:
            return weather_answer(request)
        place = together.wait(10)
        return httpx.Response(429) if place else weather_answer(request)

    weather.answer = answer
    weather.slice(load.pk)

    assert len(weather.requests) == 6
    load.refresh_from_db()
    # Weather came in this turn, so the refusal begins no row of failures.
    assert (load.status, load.failures) == ("active", 0)
    assert load.next_attempt_at is not None
    assert load.next_attempt_at >= AS_OF + timedelta(minutes=1)
    service = WeatherService.objects.get(mode="free")
    assert service.rate_limited_until is not None
    assert service.rate_limited_until >= AS_OF + timedelta(minutes=1)
    outcomes = WeatherPurchaseAttempt.objects.values_list("outcome", flat=True)
    assert sorted(outcomes) == ["rate_limited"] * 2 + ["stored_usable"] * 4


def test_the_store_is_read_to_the_end_when_the_free_service_fails(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    load = free_road(_recent_runs(RUNS_SIDE_BY_SIDE + 4) | _fixed_leads(3))
    weather.answer = lambda _: httpx.Response(503)
    readers = read_by_one_reader(weather.monkeypatch)
    weather.slice(load.pk)

    assert len(weather.requests) == 1
    assert [len(runs) for runs in readers] == [RUNS_SIDE_BY_SIDE, 4]
    load.refresh_from_db()
    assert (load.status, load.failures) == ("active", 0)
    assert load.next_attempt_at == AS_OF + timedelta(minutes=1)


def test_the_free_service_is_asked_one_at_a_time_while_it_is_slow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = HourWindow(midnight(APRIL), midnight(APRIL) + DAY)
    call = ArmedCall(HistoryItem(Model.ICON_GLOBAL, "fixed_24h", None, window), None, False)  # type: ignore[arg-type]

    def refuse(*_: object, **__: object) -> object:
        raise OpenMeteoError("provider_request_failed", retryable=True)

    monkeypatch.setattr(weather_lanes, "fetch_history_item", refuse)
    seen = []
    with WeatherLanes(configured_access(), Point(39, 35), lambda: AS_OF) as lanes:
        for slowest in (3.0, 3.0, 3.0, 0.0, 3.0):
            monkeypatch.setattr(weather_lanes, "SLOW_ANSWER_SECONDS", slowest)
            seen.append(lanes.places(Road.FREE))
            lanes.start(Road.FREE, (call,))
            assert len(lanes.answers()) == 1
    assert seen == [1, 2, 3, 3, 1]


def test_live_work_ends_the_turn_before_the_next_requests(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    load = free_road(_fixed_leads(9) | _recent_runs(20))
    open_now = False

    def read(model: Model, point: Point, run: datetime, hours: int) -> dict[str, object]:
        nonlocal open_now
        open_now = True
        return stored_payload(model, point, run, hours)

    weather.monkeypatch.setattr(retrospective_throttle, "live_work_open", lambda *_, **__: open_now)
    weather.monkeypatch.setattr(retrospective_throttle, "QUIET_KEPT", timedelta())
    weather.monkeypatch.setattr(retrospective_throttle, "QUIET_AFTER_ANSWER", timedelta())
    readers = read_by_one_reader(weather.monkeypatch, read)
    weather.slice(load.pk)

    assert len(readers) == 1
    assert len(weather.requests) < 9
    load.refresh_from_db()
    assert (load.status, load.failures, load.lease_token) == ("active", 0, None)
    assert HostedRun.objects.filter(
        kind="single_run", first_hour__gte=midnight(ENTRY_START)
    ).exists()
    assert not WeatherReceipt.objects.exclude(status="settled").exists()


def test_answers_under_way_are_kept_when_the_turn_breaks(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    recent = _recent_runs(5)
    load = free_road(recent | _fixed_leads(2))
    readers = read_by_one_reader(weather.monkeypatch)

    def locked(*args: Any, road: Road, **options: Any) -> object:
        if road == Road.FREE:
            raise OperationalError from LockNotAvailable()
        return arm_weather_calls(*args, road=road, **options)

    weather.monkeypatch.setattr(delivery, "arm_weather_calls", locked)
    weather.slice(load.pk)

    assert [len(runs) for runs in readers] == [5]
    assert WeatherPurchaseAttempt.objects.filter(outcome="stored_usable").count() == 5
    load.refresh_from_db()
    assert (load.status, load.failures, load.lease_token) == ("active", 0, None)
    assert load.next_attempt_at is not None


@pytest.mark.parametrize("road", ["store", "free"])
def test_a_lost_lease_ends_the_turn_without_another_request(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed], road: str
) -> None:
    load = free_road(_recent_runs(20) if road == "store" else _fixed_leads(9))

    def lose(model: Model, point: Point, run: datetime, hours: int) -> dict[str, object]:
        WeatherFeed.objects.filter(pk=load.pk).update(lease_token=uuid4())
        connection.close()
        raise OpenMeteoError(NOT_READY, retryable=True)

    def lose_free(request: httpx.Request) -> httpx.Response:
        WeatherFeed.objects.filter(pk=load.pk).update(lease_token=uuid4())
        connection.close()
        return weather_answer(request)

    weather.answer = lose_free
    readers = read_by_one_reader(weather.monkeypatch, lose)
    weather.slice(load.pk)

    assert (len(readers), len(weather.requests)) == ((1, 0) if road == "store" else (0, 1))
    load.refresh_from_db()
    assert load.status == "collecting"


def _brought(load: WeatherFeed) -> list[list[str]]:
    """What a point's requests left behind, without its longitude, digests of it and row names."""
    place = {"longitude": load.longitude}
    attempts = WeatherPurchaseAttempt.objects.filter(item__longitude=load.longitude)
    runs = HostedRun.objects.filter(**place)
    tables: list[tuple[QuerySet[Any], tuple[str, ...]]] = [
        (runs, ("id", "sha256")),
        (HostedRunEvidence.objects.filter(run__in=runs), ("run", "provenance_sha256")),
        (HostedRunRecheck.objects.filter(**place), ("id",)),
        (attempts, ("id", "token", "item", "stored_run")),
        (WeatherReceipt.objects.filter(attempt__in=attempts), ("id", "token", "attempt")),
        (WeatherPointSpend.objects.filter(**place), ("id",)),
        (WeatherFeed.objects.filter(pk=load.pk), ("id",)),
    ]
    found = []
    for rows, left_out in tables:
        fields = [field for field in rows.model._meta.concrete_fields if field.name not in left_out]
        values = rows.values_list(*(field.attname for field in fields))
        found.append(
            sorted(re.sub(rf"\b{load.longitude:.0f}\.0+\b", "here", str(row)) for row in values)
        )
    assert all(found)
    return found


def test_both_ways_of_a_turn_leave_the_same_rows(weather: WeatherScenario) -> None:
    first = TODAY - 6 * DAY
    plants = [
        plant_without_weather(weather, name=f"Point {at}", longitude=at, history_from=first)
        for at in (35, 36)
    ]
    weather.reconcile()
    weather.messages()
    loads = [weather.feeds(plant).get() for plant in plants]
    WeatherService.objects.filter(mode="paid").update(in_use=False)
    weather.monkeypatch.setattr(delivery, "SLICE_CALLS", 100)
    # Older runs come from the free service, newer ones from the store.
    weather.monkeypatch.setattr(delivery, "STORE_HISTORY_DAYS", 4 * DAY)
    missed = WeatherKey(Model.GFS_GLOBAL, midnight(TODAY - 2 * DAY))
    absent = WeatherKey(Model.ICON_GLOBAL, midnight(TODAY - 6 * DAY))

    def read(model: Model, point: Point, run: datetime, hours: int) -> dict[str, object]:
        if WeatherKey(model, run) == missed:
            raise OpenMeteoError(NOT_READY, retryable=True)
        return stored_payload(model, point, run, hours)

    weather.answer = lambda request: (
        verified_absence(request) if request_key(request) == absent else weather_answer(request)
    )
    readers = read_by_one_reader(weather.monkeypatch, read)
    weather.monkeypatch.setattr(
        fetch,
        "read_run_apart",
        lambda model, point, run, hours, _seconds: read(model, point, run, hours),
    )
    with weather.monkeypatch.context() as one_by_one:
        one_by_one.setattr(delivery, "_runs_beside", lambda *_: False)
        weather.deliver(loads[0].pk)
    assert not readers
    asked = len(weather.requests)
    weather.deliver(loads[1].pk)

    assert readers
    assert len(weather.requests) == 2 * asked > 10
    assert _brought(loads[0]) == _brought(loads[1])


def test_the_next_point_starts_when_a_turn_that_brought_weather_ends(
    weather: WeatherScenario, settings: LazySettings
) -> None:
    server = install_fake_rabbitmq(weather.monkeypatch)
    weather.monkeypatch.setattr(background, "publish_next_weather", publish_next_weather)
    settings.PYRACAST_RABBITMQ_URL = "amqp://guest:guest@127.0.0.1:5672/%2F"
    first = TODAY - 3 * DAY
    plants = [
        plant_without_weather(weather, name=f"Point {at}", longitude=at, history_from=first)
        for at in (35, 36)
    ]
    weather.reconcile()
    weather.messages()
    one, other = (weather.feeds(plant).get().pk for plant in plants)
    WeatherService.objects.filter(mode="paid").update(in_use=False)

    def sent() -> list[tuple[str, int]]:
        bodies = server.queues.get("retrospective", [])
        messages = [Message.decode(body) for body in bodies]
        bodies.clear()
        return [(message.actor_name, message.args[0]) for message in messages]

    weather.deliver(one)
    assert sent() == [(WEATHER_ACTOR, other)]
    # A place that is taken gets no second message.
    weather.deliver(one)
    assert sent() == []

    WeatherFeed.objects.filter(pk=other).update(dispatched_at=None)
    weather.answer = lambda _: httpx.Response(503)
    weather.deliver(other)
    # Nothing came, so the dispatcher decides when somebody asks again.
    assert sent() == []


def test_a_point_whose_message_is_lost_keeps_no_place(
    weather: WeatherScenario, settings: LazySettings
) -> None:
    load = new_load(weather, plant_without_weather(weather, history_from=TODAY - 3 * DAY))
    weather.messages()
    WeatherFeed.objects.update(dispatched_at=None)
    settings.PYRACAST_RABBITMQ_URL = "amqp://guest:guest@127.0.0.1:5672/%2F"

    def gone(*_: object, **__: object) -> object:
        raise ConnectionError("gone")

    install_fake_rabbitmq(weather.monkeypatch)
    weather.monkeypatch.setattr("dramatiq.Actor.send", gone)
    assert publish_next_weather() == 0
    load.refresh_from_db()
    assert load.dispatched_at is None

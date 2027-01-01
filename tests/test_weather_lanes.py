import re
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import count
from threading import Barrier, BrokenBarrierError, Event, Lock, Thread
from time import sleep
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest
from django.conf import LazySettings
from django.db import OperationalError, connection
from django.db.models import QuerySet
from dramatiq import Message
from dramatiq.middleware import TimeLimitExceeded
from psycopg.errors import LockNotAvailable

from pyracast import outbound
from pyracast.background.deadlines import LAST_REQUEST_START
from pyracast.hosted_weather import capacity
from pyracast.hosted_weather.accounting import ARMED_CLAIM_TTL
from pyracast.hosted_weather.capacity import Admission, admission, item_spec, lock_service
from pyracast.hosted_weather.coordination import sweep_expired_weather_claims
from pyracast.hosted_weather.grid_changes import classify_run_comparability
from pyracast.hosted_weather.models import (
    ACTIVE_CLAIMS,
    HostedRun,
    HostedRunEvidence,
    HostedRunRecheck,
    Usage,
    WeatherFeed,
    WeatherIncident,
    WeatherPointSpend,
    WeatherPurchaseAttempt,
    WeatherReceipt,
    WeatherService,
    WeatherUsage,
)
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.settlement import settle_acquisition_attempt
from pyracast.method_forecasts import retrospective_throttle, weather_lanes
from pyracast.method_forecasts import weather_history_delivery as delivery
from pyracast.method_forecasts import weather_history_reservations as reservations
from pyracast.method_forecasts.background_admission import BackgroundKind
from pyracast.method_forecasts.background_candidates import Candidate, release_background_candidate
from pyracast.method_forecasts.weather_feed_planning import delivery_items
from pyracast.method_forecasts.weather_history_reservations import (
    ArmedCall,
    ArmedCalls,
    ReservationDecision,
    arm_weather_calls,
)
from pyracast.method_forecasts.weather_lanes import WeatherLanes
from pyracast.openmeteo import client, fetch
from pyracast.openmeteo.access import Road, configured_access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.child import NOT_READY, RUNS_SIDE_BY_SIDE, HeldSteps
from pyracast.openmeteo.series import HourWindow, Model, Point
from pyracast.orchestration import background
from pyracast.orchestration.background import publish_next_weather
from pyracast.plants.models import Plant
from pyracast.update_clock import QUIET_BEFORE, update_times
from pyracast.weather_centres.runs import HOSTED_MODELS, Run
from tests.support.country_weather import keep_country_run
from tests.support.rabbitmq import install_fake_rabbitmq
from tests.support.weather_loads import (
    AS_OF,
    DAY,
    ENTRY_START,
    EVENING_MODELS,
    JUNE,
    MIDNIGHT_MODELS,
    REFUSED_RUN,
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
    seed_held,
    stored_payload,
    verified_absence,
    weather_answer,
)
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)

APRIL = date(2026, 4, 1)


def _fixed_leads(count: int) -> set[WeatherKey]:
    """Days that do not follow one another, so each is asked for by a request of its own."""
    return {
        WeatherKey(
            MIDNIGHT_MODELS[at % 4], midnight(APRIL + (1, 3, -1)[at // 4] * DAY), "fixed_24h"
        )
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
    # The time that an answer may take runs by the same clock: no part of the wait counts.
    elapsed = SimpleNamespace(monotonic=lambda: weather.clock.seconds)
    weather.monkeypatch.setattr(outbound, "time", elapsed)
    weather.monkeypatch.setattr(client, "monotonic", elapsed.monotonic)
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
    full = True

    def almost_full(*args: Any) -> tuple[tuple[str, Decimal, int | None], ...]:
        return tuple(
            (name, used + (3198 if name == "hour" and full else 0), limit)
            for name, used, limit in real(*args)
        )

    weather.monkeypatch.setattr(capacity, "free_window_usage", almost_full)
    weather.slice(load.pk)

    assert len(weather.requests) == 2
    assert [len(runs) for runs in readers] == [3]
    load.refresh_from_db()
    assert (load.status, load.failures, load.entry_remaining_items) == ("active", 0, 4)

    # No message goes out for it until the hour has room again.
    weather.clock.advance(timedelta(minutes=30))
    assert weather.publish_weather() == []
    full = False
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.failures, load.entry_remaining_items) == ("active", 0, 0)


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


def _following_days() -> set[WeatherKey]:
    """Five days of each model at the fixed lead."""
    return {
        WeatherKey(model, midnight(APRIL + at * DAY), "fixed_24h")
        for model in MIDNIGHT_MODELS
        for at in range(-1, 4)
    }


def _asked_days(weather: WeatherScenario) -> list[tuple[str, str, str]]:
    return [
        (params["models"], params["start_hour"], params["end_hour"])
        for _, request in weather.requests
        for params in (request.url.params,)
    ]


def test_days_that_follow_one_another_share_one_call(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    load = free_road(_following_days())
    together, turns = Barrier(2), count(1)

    def answer(request: httpx.Request) -> httpx.Response:
        # The first goes alone and makes room for one more, however many days it brought.
        if next(turns) in (2, 3):
            together.wait(10)
        return weather_answer(request)

    weather.answer = answer
    weather.slice(load.pk)

    assert sorted(_asked_days(weather)) == sorted(
        (model, "2026-03-31T01:00", "2026-04-05T00:00") for model in MIDNIGHT_MODELS
    )
    load.refresh_from_db()
    assert (load.failures, load.entry_remaining_items, charged(load)) == (0, 0, 4)
    usage = WeatherUsage.objects.get(service__mode="free", usage_class=Usage.ENTRY)
    assert (usage.calls, float(usage.billed_weight), usage.ambiguous_calls) == (4, 4.0, 0)
    rows = HostedRun.objects.filter(longitude=load.longitude, kind="fixed_24h").select_related(
        "evidence"
    )
    assert {(row.model, row.first_hour) for row in rows} == {
        (key.model, key.first_hour) for key in _following_days()
    }
    assert {classify_run_comparability(row, row.evidence) for row in rows} == {"comparable"}


def test_a_call_asks_for_two_weeks_at_most(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    assert delivery.DAYS_A_REQUEST == 14
    weather.monkeypatch.setattr(delivery, "DAYS_A_REQUEST", 3)
    load = free_road(_following_days())
    weather.slice(load.pk)
    assert sorted(_asked_days(weather)) == sorted(
        (model, *hours)
        for model in MIDNIGHT_MODELS
        for hours in (
            ("2026-03-31T01:00", "2026-04-02T00:00"),
            ("2026-04-02T01:00", "2026-04-05T00:00"),
        )
    )


def test_after_a_failure_each_day_of_its_call_is_asked_alone(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    load = free_road(_following_days())
    weather.answer = lambda _: httpx.Response(500)
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (len(weather.requests), load.failures, charged(load)) == (1, 1, 1)
    outcomes = WeatherPurchaseAttempt.objects.values_list("outcome", flat=True)
    assert list(outcomes) == ["transient_failure"] * 5

    weather.requests.clear()
    weather.answer = weather_answer
    weather.clock.advance(timedelta(minutes=10))
    weather.slice(load.pk)
    load.refresh_from_db()
    hours = [
        datetime.fromisoformat(last) - datetime.fromisoformat(first)
        for _, first, last in _asked_days(weather)
    ]
    assert Counter(hours) == {timedelta(hours=23): 5, timedelta(hours=5 * 24 - 1): 3}
    assert (load.failures, load.entry_remaining_items) == (0, 0)


def _first_day_only(request: httpx.Request) -> httpx.Response:
    reply = weather_answer(request).json()
    reply["hourly"] = {name: column[:24] for name, column in reply["hourly"].items()}
    return httpx.Response(200, json=reply)


def _asks_for_days(request: httpx.Request) -> bool:
    first, last = (request.url.params[name] for name in ("start_hour", "end_hour"))
    return datetime.fromisoformat(last) - datetime.fromisoformat(first) > DAY


WRONG_ANSWERS: dict[str, Callable[[httpx.Request], httpx.Response]] = {
    "refused": lambda _: httpx.Response(400, json={"error": True, "reason": "Too many hours."}),
    "of_another_form": lambda _: httpx.Response(200, json={"hourly": []}),
    "short": _first_day_only,
    "empty": lambda request: weather_answer(request, empty=True),
}


@pytest.mark.parametrize("wrong", WRONG_ANSWERS.values(), ids=WRONG_ANSWERS)
def test_after_a_wrong_answer_for_days_each_of_them_is_asked_alone_at_once(
    weather: WeatherScenario,
    free_road: Callable[..., WeatherFeed],
    wrong: Callable[[httpx.Request], httpx.Response],
) -> None:
    load = free_road({key for key in _following_days() if key.model == Model.ICON_GLOBAL})

    def answer(request: httpx.Request) -> httpx.Response:
        return wrong(request) if _asks_for_days(request) else weather_answer(request)

    weather.answer = answer

    weather.slice(load.pk)

    assert [_asks_for_days(request) for _, request in weather.requests] == [True] + [False] * 5
    load.refresh_from_db()
    assert (load.status, load.failures, load.entry_remaining_items) == ("active", 0, 0)
    rows = HostedRun.objects.filter(longitude=load.longitude, kind="fixed_24h")
    assert rows.filter(model=Model.ICON_GLOBAL).count() == 5
    assert not HostedRunRecheck.objects.filter(due_at__isnull=False).exists()
    assert not WeatherIncident.objects.exists()


@pytest.mark.parametrize(
    ("wrong", "outcome", "status"),
    [
        ("refused", "unsupported_request", "stopped"),
        ("of_another_form", "malformed_response", "active"),
        ("short", "malformed_response", "active"),
    ],
)
def test_only_the_answer_for_one_day_decides_about_it(
    weather: WeatherScenario,
    free_road: Callable[..., WeatherFeed],
    wrong: str,
    outcome: str,
    status: str,
) -> None:
    weather.monkeypatch.setattr(weather_lanes, "FREE_HISTORY_AT_ONCE", 1)
    load = free_road({key for key in _following_days() if key.model == Model.ICON_GLOBAL})

    def answer(request: httpx.Request) -> httpx.Response:
        if wrong == "short" and not _asks_for_days(request):
            return WRONG_ANSWERS["of_another_form"](request)
        return WRONG_ANSWERS[wrong](request)

    weather.answer = answer
    weather.slice(load.pk)

    assert [_asks_for_days(request) for _, request in weather.requests] == [True, False]
    load.refresh_from_db()
    assert load.status == status
    decided = WeatherPurchaseAttempt.objects.exclude(outcome="transient_failure")
    assert [attempt.outcome for attempt in decided] == [outcome]
    assert HostedRunRecheck.objects.exclude(last_validated_outcome="").count() == 1


def test_a_day_of_impossible_light_leaves_the_others_of_its_call(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    weather.monkeypatch.setattr(weather_lanes, "FREE_HISTORY_AT_ONCE", 1)
    load = free_road({key for key in _following_days() if key.model == Model.ICON_GLOBAL})

    def answer(request: httpx.Request) -> httpx.Response:
        reply = weather_answer(request).json()
        hourly = reply["hourly"]
        hourly["shortwave_radiation_previous_day1"] = [
            5000.0 if f"{APRIL}T00:00" < hour <= f"{APRIL + DAY}T00:00" else 15.0
            for hour in hourly["time"]
        ]
        return httpx.Response(200, json=reply)

    weather.answer = answer
    weather.slice(load.pk)
    assert [_asks_for_days(request) for _, request in weather.requests] == [True, False]
    *first, last = WeatherPurchaseAttempt.objects.order_by("pk").values_list(
        "item__first_hour", "outcome"
    )
    # Its day was asked for once more, alone, and only that answer counts.
    assert last == (midnight(APRIL), "malformed_response")
    assert sorted(outcome for _, outcome in first) == ["stored_usable"] * 4 + ["transient_failure"]


def test_a_call_whose_worker_died_is_uncertain_once(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    load = free_road(_following_days())

    class WorkerDiedError(BaseException):
        pass

    def die(*_: object, **__: object) -> None:
        raise WorkerDiedError

    with weather.monkeypatch.context() as dying:
        dying.setattr(delivery, "settle_acquisition_attempt", die)
        with pytest.raises(WorkerDiedError):
            weather.slice(load.pk)
    tokens = list(WeatherPurchaseAttempt.objects.values_list("token", flat=True))
    assert len(tokens) == 5
    end = weather.clock.now + ARMED_CLAIM_TTL
    assert sweep_expired_weather_claims(clock=lambda: end)
    usage = WeatherUsage.objects.get(service__mode="free", usage_class=Usage.ENTRY)
    assert (usage.calls, usage.ambiguous_calls, float(usage.ambiguous_weight)) == (1, 1, 1.0)

    # Its answer arrives after all, with a price that only one of the receipts takes.
    late = OpenMeteoError("provider_request_failed", retryable=True)
    late.reported_cost = Decimal(1)
    for token in tokens:
        settle_acquisition_attempt(token, late, clock=lambda: end)
    usage.refresh_from_db()
    assert (usage.calls, usage.ambiguous_calls, float(usage.ambiguous_weight)) == (1, 0, 0.0)
    assert usage.reported_weight == 1
    assert not WeatherIncident.objects.exists()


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


def test_a_service_that_fails_waits_until_the_open_files_are_read(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    load = free_road(_recent_runs(2 * RUNS_SIDE_BY_SIDE) | _fixed_leads(3))
    asked = Event()

    def fail(_request: httpx.Request) -> httpx.Response:
        asked.set()
        return httpx.Response(503)

    def read(model: Model, point: Point, run: datetime, hours: int) -> dict[str, object]:
        # One reader takes the whole time of a turn, which the call beside it has left by then.
        assert asked.wait(10)
        weather.clock.advance(LAST_REQUEST_START / RUNS_SIDE_BY_SIDE)
        return stored_payload(model, point, run, hours)

    weather.answer = fail
    readers = read_by_one_reader(weather.monkeypatch, read)
    weather.slice(load.pk)
    load.refresh_from_db()
    assert [len(runs) for runs in readers] == [RUNS_SIDE_BY_SIDE]
    assert (load.status, load.failures, load.next_attempt_at) == ("active", 0, None)

    asked.clear()
    weather.slice(load.pk)
    load.refresh_from_db()
    assert [len(runs) for runs in readers] == [RUNS_SIDE_BY_SIDE] * 2
    assert len(weather.requests) == 2
    assert [item.kind for item in delivery_items(load, weather.clock.now)] == ["fixed_24h"] * 3
    assert load.next_attempt_at == weather.clock.now + timedelta(minutes=1)


def _june_load(
    free_road: Callable[..., WeatherFeed],
) -> tuple[WeatherFeed, set[tuple[Model, datetime]]]:
    """A point that lacks four runs of June, of which the public store has none and our own copy
    those of ECMWF."""
    load = free_road({WeatherKey(model, midnight(JUNE)) for model in MIDNIGHT_MODELS})
    held = {(model, midnight(JUNE)) for model in EVENING_MODELS}
    for source, model in HOSTED_MODELS.items():
        if model in EVENING_MODELS:
            keep_country_run(Run(source, midnight(JUNE)))
    return load, held


@pytest.fixture
def draining(weather: WeatherScenario) -> Event:
    told = Event()
    weather.monkeypatch.setattr(delivery, "DRAINING", told)
    return told


def test_a_worker_told_to_stop_keeps_what_is_under_way_and_asks_for_no_more(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed], draining: Event
) -> None:
    load = free_road(_recent_runs(2 * RUNS_SIDE_BY_SIDE) | _fixed_leads(3))
    reading = Event()

    def answer(request: httpx.Request) -> httpx.Response:
        assert reading.wait(10)
        draining.set()
        return weather_answer(request)

    def read(model: Model, point: Point, run: datetime, hours: int) -> dict[str, object]:
        reading.set()
        assert draining.wait(10)
        return stored_payload(model, point, run, hours)

    weather.answer = answer
    readers = read_by_one_reader(weather.monkeypatch, read)
    weather.slice(load.pk)

    assert ([len(runs) for runs in readers], len(weather.requests)) == ([RUNS_SIDE_BY_SIDE], 1)
    load.refresh_from_db()
    assert (load.status, load.failures, load.next_attempt_at) == ("active", 0, None)
    assert load.entry_remaining_items == RUNS_SIDE_BY_SIDE + 2
    assert not WeatherReceipt.objects.exclude(status="settled").exists()

    # The next worker goes on at once.
    draining.clear()
    weather.answer = weather_answer
    read_by_one_reader(weather.monkeypatch)
    weather.slice(load.pk)
    load.refresh_from_db()
    assert load.entry_remaining_items == 0


def test_a_worker_told_to_stop_ends_a_turn_of_one_request_after_the_other(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed], draining: Event
) -> None:
    load = free_road(_fixed_leads(3))
    weather.monkeypatch.setattr(delivery, "_runs_beside", lambda *_: False)

    def answer(request: httpx.Request) -> httpx.Response:
        draining.set()
        return weather_answer(request)

    weather.answer = answer
    weather.slice(load.pk)

    assert len(weather.requests) == 1
    load.refresh_from_db()
    assert (load.status, load.failures, load.entry_remaining_items) == ("active", 0, 2)
    draining.clear()
    weather.answer = weather_answer
    weather.slice(load.pk)
    load.refresh_from_db()
    assert load.entry_remaining_items == 0


@pytest.mark.parametrize("beside", [True, False], ids=["two_lanes", "one_by_one"])
@pytest.mark.parametrize("free_is_open", [True, False])
def test_a_turn_that_begins_when_its_worker_stops_costs_its_point_no_wait(
    weather: WeatherScenario,
    free_road: Callable[..., WeatherFeed],
    draining: Event,
    beside: bool,
    free_is_open: bool,
) -> None:
    load = free_road(_recent_runs(2))
    weather.monkeypatch.setattr(delivery, "_runs_beside", lambda *_: beside)
    if not free_is_open:
        weather.monkeypatch.setattr(
            capacity, "free_window_usage", lambda *_: (("hour", Decimal(5000), 5000),)
        )
    readers = read_by_one_reader(weather.monkeypatch)
    draining.set()
    weather.slice(load.pk)

    assert (readers, weather.requests) == ([], [])
    load.refresh_from_db()
    assert (load.status, load.failures, load.next_attempt_at) == ("active", 0, None)
    draining.clear()
    weather.slice(load.pk)
    load.refresh_from_db()
    assert load.entry_remaining_items == 0


@pytest.mark.parametrize("beside", [True, False], ids=["two_lanes", "one_by_one"])
def test_older_runs_of_the_country_need_no_call(
    weather: WeatherScenario,
    free_road: Callable[..., WeatherFeed],
    beside: bool,
) -> None:
    load, country = _june_load(free_road)
    held: dict[tuple[Model, datetime], HeldSteps] = {}
    readers = read_by_one_reader(weather.monkeypatch, held=held)
    if not beside:
        weather.monkeypatch.setattr(delivery, "_runs_beside", lambda *_: False)
    weather.slice(load.pk)

    assert {run for runs in readers for run in runs} == set(held) == country
    assert {request_key(request) for _, request in weather.requests} == {
        WeatherKey(model, midnight(JUNE)) for model in (Model.ICON_GLOBAL, Model.GFS_GLOBAL)
    }
    load.refresh_from_db()
    assert (load.entry_remaining_items, load.failures, charged(load)) == (0, 0, 2)
    rows = HostedRun.objects.filter(
        longitude=load.longitude, first_hour=midnight(JUNE)
    ).select_related("evidence")
    assert {row.request["host"] for row in rows if (row.model, row.first_hour) in country} == {
        "storage.googleapis.com"
    }
    assert {classify_run_comparability(row, row.evidence) for row in rows} == {"comparable"}


def test_older_runs_of_the_country_go_on_while_the_free_service_is_closed(
    weather: WeatherScenario,
    free_road: Callable[..., WeatherFeed],
) -> None:
    load, country = _june_load(free_road)
    WeatherService.objects.filter(mode="free").update(rate_limited_until=AS_OF + timedelta(hours=3))
    readers = read_by_one_reader(weather.monkeypatch)
    weather.slice(load.pk)

    assert {run for runs in readers for run in runs} == country
    assert weather.requests == []
    load.refresh_from_db()
    assert (load.status, load.failures, load.entry_remaining_items) == ("active", 0, 2)
    # Nothing is left that needs no service.
    weather.clock.advance(timedelta(minutes=30))
    assert weather.publish_weather() == []


def test_the_free_service_is_asked_one_at_a_time_while_it_is_slow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    window = HourWindow(midnight(APRIL), midnight(APRIL) + DAY)
    item = HistoryItem(Model.ICON_GLOBAL, "fixed_24h", None, window)

    def refuse(*_: object, before_send: Callable[[], None], **__: object) -> object:
        before_send()
        raise OpenMeteoError("provider_request_failed", retryable=True)

    monkeypatch.setattr(weather_lanes, "fetch_history_item", refuse)
    seen = []
    with WeatherLanes(configured_access(), Point(39, 35), lambda: AS_OF) as lanes:
        for slowest in (3.0, 3.0, 3.0, 0.0, 3.0):
            monkeypatch.setattr(weather_lanes, "SLOW_ANSWER_SECONDS", slowest)
            seen.append(lanes.places(Road.FREE))
            lanes.start(Road.FREE, (item,))
            lanes.wait()
            (ready,) = lanes.departures()
            ready.calls.set_result((ArmedCall(item, uuid4(), recheck=False),))
            lanes.wait()
            assert len(lanes.answers()) == 1
    assert seen == [1, 2, 3, 3, 1]


def test_no_request_leaves_closed_lanes(monkeypatch: pytest.MonkeyPatch) -> None:
    window = HourWindow(midnight(APRIL), midnight(APRIL) + DAY)
    early = HistoryItem(Model.ICON_GLOBAL, "fixed_24h", None, window)
    late = HistoryItem(Model.GFS_GLOBAL, "fixed_24h", None, window)
    closed, left = Event(), []

    def ask(item: HistoryItem, *_: object, before_send: Callable[[], None], **__: object) -> None:
        assert item == early or closed.wait(10)
        before_send()
        left.append(item)

    monkeypatch.setattr(weather_lanes, "fetch_history_item", ask)
    with WeatherLanes(configured_access(), Point(39, 35), lambda: AS_OF) as lanes:
        lanes.start(Road.FREE, (early,))
        lanes.start(Road.FREE, (late,))
        # The early one stands at the wire, the late one still prepares.
        lanes.wait()
        lanes.close()
        closed.set()
        while lanes.under_way:
            lanes.wait()
            assert lanes.answers() == []
    assert left == []


def _look_for_live_work_each_time(weather: WeatherScenario) -> None:
    weather.monkeypatch.setattr(retrospective_throttle, "QUIET_KEPT", timedelta())
    weather.monkeypatch.setattr(retrospective_throttle, "QUIET_AFTER_ANSWER", timedelta())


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
    _look_for_live_work_each_time(weather)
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
    load = free_road(_recent_runs(5) | _fixed_leads(2))
    asked, reading, broken = Event(), Event(), Event()

    def answer(request: httpx.Request) -> httpx.Response:
        asked.set()
        assert reading.wait(10)
        return weather_answer(request)

    def read(model: Model, point: Point, run: datetime, hours: int) -> dict[str, object]:
        assert asked.wait(10)
        reading.set()
        assert broken.wait(10)
        return stored_payload(model, point, run, hours)

    def locked(*args: Any, road: Road, **options: Any) -> object:
        if road == Road.FREE and reading.is_set():
            broken.set()
            raise OperationalError from LockNotAvailable()
        return arm_weather_calls(*args, road=road, **options)

    weather.answer = answer
    readers = read_by_one_reader(weather.monkeypatch, read)
    weather.monkeypatch.setattr(delivery, "arm_weather_calls", locked)
    weather.slice(load.pk)

    assert ([len(runs) for runs in readers], len(weather.requests)) == ([5], 1)
    assert WeatherPurchaseAttempt.objects.filter(outcome="stored_usable").count() == 6
    load.refresh_from_db()
    assert (load.status, load.failures, load.lease_token) == ("active", 0, None)
    assert load.next_attempt_at is not None


def test_a_request_without_a_place_does_not_leave_after_the_turn_broke(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    load = free_road(_recent_runs(5) | _fixed_leads(2))
    full = Event()

    def no_place(*args: Any, road: Road, **options: Any) -> object:
        if road == Road.FREE:
            full.set()
            return ArmedCalls(end=ReservationDecision.WAIT)
        return arm_weather_calls(*args, road=road, **options)

    def read(model: Model, point: Point, run: datetime, hours: int) -> dict[str, object]:
        assert full.wait(10)
        return stored_payload(model, point, run, hours)

    def gone(*_: object, **__: object) -> object:
        raise OperationalError from LockNotAvailable()

    read_by_one_reader(weather.monkeypatch, read)
    weather.monkeypatch.setattr(delivery, "arm_weather_calls", no_place)
    weather.monkeypatch.setattr(delivery, "settle_acquisition_attempt", gone)
    weather.slice(load.pk)

    assert weather.requests == []
    load.refresh_from_db()
    assert (load.status, load.failures, load.lease_token) == ("active", 0, None)


def test_the_time_limit_ends_a_turn_whose_request_waits_for_a_place(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    load = free_road(_fixed_leads(1))

    def interrupted(_seconds: float) -> None:
        raise TimeLimitExceeded

    weather.monkeypatch.setattr(
        delivery,
        "arm_weather_calls",
        lambda *_, **__: ArmedCalls(end=ReservationDecision.WAIT),
    )
    with pytest.raises(TimeLimitExceeded):
        delivery.deliver_weather_feed(load.pk, sleep=interrupted)

    assert weather.requests == []


def test_a_road_without_a_place_is_asked_again_once_a_second(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    load = free_road(_fixed_leads(3))
    asked: list[timedelta] = []

    def no_place(*args: Any, **options: Any) -> object:
        asked.append(weather.clock.now - AS_OF)
        if len(asked) <= 5:
            return ArmedCalls(end=ReservationDecision.WAIT)
        return arm_weather_calls(*args, **options)

    weather.monkeypatch.setattr(delivery, "arm_weather_calls", no_place)
    weather.slice(load.pk)

    assert asked[:6] == [at * SECOND for at in range(6)]
    assert len(weather.requests) == 3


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
    with weather.monkeypatch.context() as one_by_one:
        one_by_one.setattr(delivery, "_runs_beside", lambda *_: False)
        weather.deliver(loads[0].pk)
    read_beside, asked = len(readers), len(weather.requests)
    weather.deliver(loads[1].pk)

    assert {len(runs) for runs in readers[:read_beside]} == {1}
    assert min(len(runs) for runs in readers[read_beside:]) > 1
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


def test_a_lost_message_of_other_work_frees_no_point_of_the_same_number(
    weather: WeatherScenario,
) -> None:
    load = new_load(weather, plant_without_weather(weather, history_from=TODAY - 3 * DAY))
    WeatherFeed.objects.update(dispatched_at=AS_OF)
    release_background_candidate(Candidate(BackgroundKind.PRODUCTION_IMPORT, load.pk, 1))
    load.refresh_from_db()
    assert load.dispatched_at == AS_OF


def test_two_points_at_once_leave_the_places_of_live_work(weather: WeatherScenario) -> None:
    first = TODAY - 3 * DAY
    plants = [
        plant_without_weather(weather, name=f"Point {at}", longitude=at, history_from=first)
        for at in (35, 36)
    ]
    weather.reconcile()
    weather.messages()
    loads = [weather.feeds(plant).get().pk for plant in plants]
    # The paid road has places for two points; after a failure each turns to the free one.
    weather.places(2)
    WeatherFeed.objects.update(failures=1)
    weather.monkeypatch.setattr(delivery, "STORE_HISTORY_DAYS", timedelta())
    # Both points have their first answer at the same moment and then ask for more than one.
    first_answers, asked = Barrier(2), count()
    counting, under_way, most, claimed = Lock(), 0, 0, 0

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal under_way, most, claimed
        with counting:
            under_way += 1
            most = max(most, under_way)
            claimed = max(claimed, WeatherReceipt.objects.filter(status__in=ACTIVE_CLAIMS).count())
        if next(asked) < 2:
            first_answers.wait(10)
        else:
            sleep(0.5)
        with counting:
            under_way -= 1
        connection.close()
        return weather_answer(request)

    def work(load: int) -> None:
        weather.deliver(load)
        connection.close()

    weather.answer = answer
    with ThreadPoolExecutor(2) as workers:
        list(workers.map(work, loads))

    terms = WeatherService.objects.get(mode="free").active_terms
    assert terms is not None
    assert most == claimed == terms.max_pending_queue - capacity.LIVE_QUEUE_PLACES


@pytest.fixture
def preparing(weather: WeatherScenario) -> Callable[[Callable[[], object]], None]:
    """What happens after a request was chosen and before it leaves."""

    def prepare(happens: Callable[[], object]) -> None:
        opened: Callable[..., httpx.Client] = getattr(fetch, "open_client")  # noqa: B009

        def slowly(*args: Any, **options: Any) -> httpx.Client:
            happens()
            return opened(*args, **options)

        weather.monkeypatch.setattr(fetch, "open_client", slowly)

    return prepare


def test_a_call_counts_from_the_moment_it_leaves(
    weather: WeatherScenario,
    free_road: Callable[..., WeatherFeed],
    preparing: Callable[[Callable[[], object]], None],
) -> None:
    load = free_road(_fixed_leads(1))
    preparing(lambda: weather.clock.advance(2 * SECOND))
    weather.slice(load.pk)

    assert [at for at, _ in weather.requests] == [AS_OF + 2 * SECOND]
    assert WeatherReceipt.objects.get().armed_at == AS_OF + 2 * SECOND
    assert WeatherPurchaseAttempt.objects.get().armed_at == AS_OF + 2 * SECOND


@pytest.mark.parametrize("closed", ["the morning opens", "the share is taken", "live work opens"])
def test_a_call_that_may_not_leave_any_more_costs_nothing(
    weather: WeatherScenario,
    free_road: Callable[..., WeatherFeed],
    preparing: Callable[[Callable[[], object]], None],
    closed: str,
) -> None:
    weather.clock.now = morning = update_times(AS_OF)[-1] - QUIET_BEFORE - SECOND
    load = free_road(_fixed_leads(1))
    live = False
    weather.monkeypatch.setattr(retrospective_throttle, "live_work_open", lambda *_, **__: live)
    _look_for_live_work_each_time(weather)

    def close() -> None:
        nonlocal live
        if closed == "the morning opens":
            weather.clock.advance(SECOND)
        elif closed == "the share is taken":
            weather.monkeypatch.setattr(capacity, "FREE_ROAD_SHARE", Decimal(0))
        else:
            live = True

    preparing(close)
    weather.slice(load.pk)

    assert weather.requests == []
    assert not WeatherReceipt.objects.exists()
    load.refresh_from_db()
    assert (load.status, load.failures, load.entry_remaining_items) == ("active", 0, 1)
    assert charged(load) == 0
    assert load.next_work_at is not None
    assert load.next_work_at > morning


def test_a_call_that_never_starts_costs_its_point_nothing(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    load = free_road(_fixed_leads(1))
    weather.limits(1, 100)

    def full(_thread: Thread) -> None:
        raise RuntimeError("can't start new thread")

    with weather.monkeypatch.context() as crowded:
        crowded.setattr(Thread, "start", full)
        weather.slice(load.pk)
    load.refresh_from_db()
    assert (weather.requests, load.status, load.failures) == ([], "active", 1)

    weather.clock.advance(timedelta(minutes=2))
    weather.reconcile()
    assert not WeatherReceipt.objects.exists()
    load.refresh_from_db()
    assert not load.entry_limit_reached
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (len(weather.requests), charged(load), load.entry_remaining_items) == (1, 1, 0)


@pytest.mark.parametrize("passed", ["the morning opens", "a day ends"])
def test_no_call_leaves_whose_time_passed_while_it_waited_for_the_service(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed], passed: str
) -> None:
    opening = update_times(AS_OF)[-1] - QUIET_BEFORE
    weather.clock.now = (opening if passed == "the morning opens" else midnight(TODAY)) - SECOND
    load = free_road(_fixed_leads(1))

    def after_others(*args: Any) -> WeatherService:
        weather.clock.advance(SECOND)
        return lock_service(*args)

    with weather.monkeypatch.context() as waiting:
        waiting.setattr(reservations, "lock_service", after_others)
        weather.slice(load.pk)

    assert weather.requests == []
    assert not WeatherReceipt.objects.exists()
    load.refresh_from_db()
    assert (load.status, load.failures, load.entry_remaining_items) == ("active", 0, 1)
    assert charged(load) == 0


def test_weather_that_came_meanwhile_is_not_asked_for(
    weather: WeatherScenario,
    free_road: Callable[..., WeatherFeed],
    preparing: Callable[[Callable[[], object]], None],
) -> None:
    load = free_road(_fixed_leads(1))

    def held() -> None:
        seed_held(Plant.objects.get(), _fixed_leads(1))
        connection.close()

    preparing(held)
    weather.slice(load.pk)

    assert weather.requests == []
    assert not WeatherReceipt.objects.exists()
    load.refresh_from_db()
    assert (load.status, load.failures, load.entry_remaining_items) == ("active", 0, 0)


def test_a_call_whose_worker_died_is_asked_again_when_its_claim_has_ended(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    load = free_road(_fixed_leads(1))

    def die(*_: object, **__: object) -> object:
        raise KeyboardInterrupt

    with weather.monkeypatch.context() as dying:
        dying.setattr(delivery, "settle_acquisition_attempt", die)
        with pytest.raises(KeyboardInterrupt):
            weather.slice(load.pk)
    assert len(weather.requests) == 1

    # Another worker has the point before a cycle has ended the claim.
    WeatherFeed.objects.filter(pk=load.pk).update(
        status="active", lease_token=None, lease_expires_at=None
    )
    weather.clock.advance(ARMED_CLAIM_TTL)
    weather.deliver(load.pk)
    assert len(weather.requests) == 1
    load.refresh_from_db()
    assert (load.status, load.failures) == ("active", 0)

    weather.reconcile()
    weather.slice(load.pk)
    assert len(weather.requests) == 2
    load.refresh_from_db()
    assert (load.failures, load.entry_remaining_items, charged(load)) == (0, 0, 2)


def test_a_request_that_was_ready_when_another_failed_does_not_leave(
    weather: WeatherScenario,
    free_road: Callable[..., WeatherFeed],
    preparing: Callable[[Callable[[], object]], None],
) -> None:
    load = free_road(_fixed_leads(9))
    prepared, settled, failed = count(), count(), Event()

    def prepare() -> None:
        # One of the two that follow the first answer is ready only after the other has failed.
        if next(prepared) == 2:
            assert failed.wait(10)

    def settle(*args: Any, **options: Any) -> WeatherPurchaseAttempt:
        attempt = settle_acquisition_attempt(*args, **options)
        if next(settled) == 1:
            failed.set()
        return attempt

    preparing(prepare)
    weather.answer = lambda request: (
        weather_answer(request) if len(weather.requests) == 1 else httpx.Response(503)
    )
    weather.monkeypatch.setattr(delivery, "settle_acquisition_attempt", settle)
    weather.slice(load.pk)

    assert len(weather.requests) == WeatherReceipt.objects.count() == 2
    load.refresh_from_db()
    assert (load.status, load.failures, charged(load)) == ("active", 0, 2)


def test_runs_go_to_the_free_service_when_the_store_closes(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    runs = _recent_runs(3)
    load = free_road(runs)

    def closed(*args: Any, road: Road, **options: Any) -> object:
        if road == Road.STORE:
            WeatherService.objects.filter(mode="store").update(in_use=False)
        return arm_weather_calls(*args, road=road, **options)

    readers = read_by_one_reader(weather.monkeypatch)
    weather.monkeypatch.setattr(delivery, "arm_weather_calls", closed)
    weather.slice(load.pk)

    assert readers == []
    assert {request_key(request) for _, request in weather.requests} == runs
    load.refresh_from_db()
    assert (load.status, load.failures, load.entry_remaining_items) == ("active", 0, 0)


def test_a_day_that_another_stored_with_other_values_does_not_end_the_turn(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    load = free_road(_fixed_leads(5))

    def answer(request: httpx.Request) -> httpx.Response:
        if len(weather.requests) == 1:
            seed_held(Plant.objects.get(), {request_key(request)})
            connection.close()
        return weather_answer(request)

    weather.answer = answer
    weather.slice(load.pk)

    assert len(weather.requests) == 5
    outcomes = WeatherPurchaseAttempt.objects.values_list("outcome", flat=True)
    assert sorted(outcomes) == ["fixed_conflict_retained"] + ["stored_usable"] * 4
    load.refresh_from_db()
    assert (load.status, load.failures, load.entry_remaining_items) == ("active", 0, 0)


def test_weather_after_empty_answers_ends_their_count(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    load = free_road(_fixed_leads(4))
    WeatherFeed.objects.filter(pk=load.pk).update(no_data_count=3)
    weather.answer = lambda request: weather_answer(request, empty=len(weather.requests) == 1)
    weather.slice(load.pk)

    assert len(weather.requests) == 4
    load.refresh_from_db()
    assert (load.status, load.failures, load.no_data_count) == ("active", 0, 0)


def test_answers_that_arrive_after_the_lease_was_lost_are_kept(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    load = free_road(_recent_runs(2) | _fixed_leads(3))
    # The next weather ends this count, for which the turn needs its lease.
    WeatherFeed.objects.filter(pk=load.pk).update(no_data_count=1)
    reading, noticed = Event(), Event()

    def answer(request: httpx.Request) -> httpx.Response:
        assert reading.wait(10)
        WeatherFeed.objects.filter(pk=load.pk).update(lease_token=uuid4())
        connection.close()
        return weather_answer(request)

    def read(model: Model, point: Point, run: datetime, hours: int) -> dict[str, object]:
        reading.set()
        assert noticed.wait(10)
        return stored_payload(model, point, run, hours)

    applied = delivery._apply_response

    def apply(*args: Any, **options: Any) -> object:
        outcome = applied(*args, **options)
        noticed.set()
        return outcome

    weather.answer = answer
    read_by_one_reader(weather.monkeypatch, read)
    weather.monkeypatch.setattr(delivery, "_apply_response", apply)
    weather.slice(load.pk)

    assert len(weather.requests) == 1
    assert WeatherPurchaseAttempt.objects.filter(outcome="stored_usable").count() == 3
    load.refresh_from_db()
    assert (load.status, load.no_data_count) == ("collecting", 1)


@pytest.mark.parametrize("first", ["passing", "lasting"])
@pytest.mark.parametrize("broken", [False, True])
def test_a_lasting_refusal_wins_over_a_passing_failure_beside_it(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed], first: str, broken: bool
) -> None:
    load = free_road(_fixed_leads(9))
    together, asked = Barrier(2), count()

    def answer(request: httpx.Request) -> httpx.Response:
        if next(asked) == 0:
            return weather_answer(request)
        lasting = together.wait(10) == 0
        if lasting == (first == "passing"):
            # The other answer is back and applied by then.
            sleep(0.5)
        return httpx.Response(400, json=REFUSED_RUN) if lasting else httpx.Response(503)

    weather.answer = answer
    if broken:
        settled = count()

        def failing(*args: Any, **options: Any) -> WeatherPurchaseAttempt:
            attempt = settle_acquisition_attempt(*args, **options)
            if next(settled) == 1:
                raise OperationalError("gone")
            return attempt

        weather.monkeypatch.setattr(delivery, "settle_acquisition_attempt", failing)
    weather.slice(load.pk)

    assert len(weather.requests) == 3
    load.refresh_from_db()
    assert (load.status, load.stop_reason, load.lease_token) == ("stopped", "request_refused", None)


def test_the_last_paid_right_leaves_the_store_to_the_end(
    weather: WeatherScenario, free_road: Callable[..., WeatherFeed]
) -> None:
    load = free_road(_recent_runs(RUNS_SIDE_BY_SIDE + 2) | _fixed_leads(3))
    weather.limits(1, 100)
    answered = Event()

    def answer(request: httpx.Request) -> httpx.Response:
        answered.set()
        return weather_answer(request)

    def read(model: Model, point: Point, run: datetime, hours: int) -> dict[str, object]:
        if not answered.is_set():
            # The free service has its last answer and is refused another before the store is back.
            assert answered.wait(10)
            sleep(1)
        return stored_payload(model, point, run, hours)

    weather.answer = answer
    readers = read_by_one_reader(weather.monkeypatch, read)
    weather.slice(load.pk)

    assert len(weather.requests) == 1
    assert [len(runs) for runs in readers] == [RUNS_SIDE_BY_SIDE, 2]
    load.refresh_from_db()
    assert (load.entry_limit_reached, load.entry_remaining_items, load.failures) == (True, 2, 0)

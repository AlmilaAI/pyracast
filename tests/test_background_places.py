from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import groupby
from typing import Any
from uuid import uuid4

import httpx
import pytest
from django.db import OperationalError

from pyracast.background.deadlines import DISPATCH_RESERVATION, LEASE
from pyracast.hosted_weather.models import WeatherFeed, WeatherPointSpend
from pyracast.metering.models import (
    MarketAccount,
    MeterCollection,
    MeterPeriod,
    MeterRequirement,
)
from pyracast.method_forecasts import (
    background_admission,
    retrospective_throttle,
    weather_history_reservations,
)
from pyracast.method_forecasts import weather_history_delivery as delivery
from pyracast.method_forecasts.background_admission import Resource, free_places
from pyracast.method_forecasts.models import MethodSlotJob, RetrospectiveUnit
from pyracast.method_forecasts.weather_feeds import PointFields, new_feed
from pyracast.method_forecasts.weather_history_delivery import SLICE_CALLS, UNSENT_REST
from pyracast.openmeteo.access import Mode
from pyracast.openmeteo.client import RequestNotSentError
from pyracast.orchestration import background
from pyracast.orchestration.background import BackgroundRefill
from pyracast.orchestration.dispatcher import _background_actors
from tests.support.concurrency import (
    behind_open_transaction,
    row_locked_elsewhere,
    short_lock_timeout,
)
from tests.support.domain import NOW
from tests.support.meter_acquisition import install_store
from tests.support.retrospective import DAY as TARGET
from tests.support.retrospective import NOW as AFTER_TARGET
from tests.support.retrospective import TIMES, retrospective_plant
from tests.support.weather_loads import (
    WeatherScenario,
    request_key,
    shorten_history,
    weather_answer,
)
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)
PLACES = background_admission.WEATHER_POINTS
SECOND = timedelta(seconds=1)


def silent_points(weather: WeatherScenario, count: int) -> list[int]:
    weather.places(PLACES)
    points = [
        PointFields(latitude=Decimal("38"), longitude=Decimal(30 + i), mode=Mode.PAID)
        for i in range(count)
    ]
    WeatherPointSpend.objects.bulk_create([WeatherPointSpend(**point) for point in points])
    feeds = WeatherFeed.objects.bulk_create(
        [new_feed(point, "Europe/Istanbul", weather.clock.now) for point in points]
    )
    return [feed.pk for feed in feeds]


def published(weather: WeatherScenario) -> list[int]:
    return [message.args[0] for message in weather.publish_weather()]


def test_a_customer_registered_today_leads_49_silent_points(weather: WeatherScenario) -> None:
    silent = silent_points(weather, 49)
    customer = weather.feeds(weather.plant()).get().pk

    assert published(weather) == [customer, silent[0]]


def test_the_history_of_one_point_is_whole_before_the_next_begins(
    weather: WeatherScenario,
) -> None:
    shorten_history(weather, weather.clock.now.date() - timedelta(days=5))
    plants = [weather.plant(str(i), longitude=35 + i) for i in range(3)]

    while messages := weather.publish_weather():
        for message in messages:
            weather.deliver(message.args[0])

    asked = [float(request.url.params["longitude"]) for _, request in weather.requests]
    assert len(asked) > len(plants) * delivery.SLICE_CALLS
    assert [longitude for longitude, _ in groupby(asked)] == [35, 36, 37]
    assert not WeatherFeed.objects.filter(entry_complete_at=None).exists()


def test_a_point_whose_worker_died_goes_on_after_the_lease_without_losing_a_request(
    weather: WeatherScenario,
) -> None:
    weather.places(2)
    shorten_history(weather, weather.clock.now.date() - timedelta(days=5))
    first, second = [
        weather.feeds(weather.plant(str(i), longitude=35 + i)).get().pk for i in range(2)
    ]

    def dies(request: httpx.Request) -> httpx.Response:
        if len(weather.requests) == 3:
            raise SystemExit
        return weather_answer(request)

    weather.answer = dies
    assert published(weather) == [first, second]
    with pytest.raises(SystemExit):
        weather.deliver(first)
    lost = request_key(weather.requests[-1][1])
    weather.deliver(first)
    assert len(weather.requests) == 3

    while messages := published(weather):
        assert messages == [second]
        weather.deliver(second)
    weather.clock.advance(LEASE + SECOND)
    while messages := published(weather):
        for feed in messages:
            weather.deliver(feed)

    asked = Counter(
        (request.url.params["longitude"], request_key(request)) for _, request in weather.requests
    )
    assert [key for (_, key), times in asked.items() if times > 1] == [lost]
    assert not WeatherFeed.objects.filter(entry_complete_at=None).exists()


def test_a_point_that_sends_nothing_holds_no_other_point_back(weather: WeatherScenario) -> None:
    shorten_history(weather, weather.clock.now.date() - timedelta(days=5))
    stuck, other = [weather.feeds(weather.plant(str(i), longitude=35 + i)).get() for i in range(2)]
    arm = weather_history_reservations.arm_history

    def refused(feed_id: int, *args: Any) -> None:
        if feed_id == stuck.pk:
            raise RequestNotSentError
        arm(feed_id, *args)

    with weather.monkeypatch.context() as refusing:
        refusing.setattr(delivery, "arm_history", refused)
        for _ in range(6):
            for feed in published(weather):
                weather.deliver(feed)
    other.refresh_from_db()
    assert other.entry_complete_at
    assert {request.url.params["longitude"] for _, request in weather.requests} == {"36.0"}

    weather.clock.advance(UNSENT_REST)
    assert published(weather) == [stuck.pk]


def test_a_finished_point_gets_its_new_run_before_unfinished_ones_go_on(
    weather: WeatherScenario,
) -> None:
    nearly, uncounted, finished = silent_points(weather, 3)
    now = weather.clock.now
    WeatherFeed.objects.filter(pk=nearly).update(entry_remaining_items=1)
    WeatherFeed.objects.filter(pk=finished).update(
        entry_remaining_items=0,
        entry_complete_at=now,
        recent_entry_complete_at=now,
        last_served_at=now,
    )

    assert published(weather) == [finished, nearly]
    WeatherFeed.objects.filter(pk__in=(finished, nearly)).update(
        next_attempt_at=now + timedelta(minutes=1), dispatched_at=None
    )
    assert published(weather) == [uncounted]


def test_two_dispatchers_fill_the_places_once(weather: WeatherScenario) -> None:
    silent_points(weather, 5)

    behind_open_transaction(
        lambda: weather.phase("background"),
        lambda: weather.phase("background"),
        expect_waiter="returns",
    )

    assert WeatherFeed.objects.filter(dispatched_at__isnull=False).count() == 2
    assert len(weather.messages()) == 2


def test_a_place_is_refilled_between_cycles(weather: WeatherScenario) -> None:
    first, second, third = silent_points(weather, 3)
    refill = BackgroundRefill(_background_actors(weather.actors))
    assert published(weather) == [first, second]
    refill()
    assert weather.messages() == []

    WeatherFeed.objects.filter(pk=first).update(
        dispatched_at=None, next_work_at=weather.clock.now + timedelta(days=1)
    )
    refill()
    assert [message.args[0] for message in weather.messages()] == [third]


def test_past_readings_follow_each_other_between_cycles_until_none_is_left(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_store(monkeypatch)
    now = weather.clock.now
    feed = MeterCollection.objects.create(
        eic="40W000000000001A",
        provider_plant_id=1,
        source_kind="realtime_generation",
        opened_at=NOW,
    )
    first, second, third = [
        MeterRequirement.objects.create(
            period=MeterPeriod.objects.create(
                collection=feed,
                period_start=now.date() - timedelta(days=9 + age),
                period_end=now.date() - timedelta(days=9 + age),
            ),
            check_key="initial",
            reason="initial",
            background=True,
            scheduled_for=now,
            available_at=now,
        ).pk
        for age in range(3)
    ]
    from pyracast.orchestration.dispatcher import _publish_market_turn

    def sent() -> list[int]:
        _publish_market_turn(weather.actors)
        return [message.args[0] for message in weather.messages("epias")]

    def ends(reading: int) -> None:
        MeterRequirement.objects.filter(pk=reading).update(status="superseded", dispatched_at=None)
        MarketAccount.objects.update(kind="", work_id=None, reserved_until=None)

    assert sent() == [first]
    assert sent() == []
    ends(first)
    for pause in ("provider_pause_until", "history_paused_until"):
        MarketAccount.objects.update(**{pause: now + SECOND})
        assert sent() == []
        MarketAccount.objects.update(**{pause: None})
    last = MeterRequirement.objects.filter(pk=third)
    last.update(background=False)
    assert sent() == [third]
    ends(third)
    assert sent() == [second]
    ends(second)
    assert sent() == []


def test_the_weather_accounts_own_limit_bounds_the_points_at_work(
    weather: WeatherScenario,
) -> None:
    silent_points(weather, 5)

    # The seeded account processes two requests at a time.
    assert PLACES > 2
    assert len(published(weather)) == 2


def test_live_work_stops_a_full_background_before_its_next_request(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant()
    silent_points(weather, 3)
    waiting = published(weather)
    assert len(waiting) == 2
    MethodSlotJob.objects.create(
        plant=plant, slot_at=weather.clock.now, available_at=weather.clock.now
    )

    for feed in waiting:
        weather.deliver(feed)
    assert weather.requests == []
    assert published(weather) == []


def test_places_of_a_dead_worker_open_again(
    weather: WeatherScenario,
) -> None:
    lost = silent_points(weather, 2)
    assert published(weather) == lost
    assert not free_places(weather.clock.now, Resource.WEATHER)

    weather.clock.advance(DISPATCH_RESERVATION + SECOND)
    assert published(weather) == lost


def test_a_computation_whose_worker_died_frees_the_processor_at_the_end_of_its_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.method_forecasts.retrospective import start_retrospective
    from tests.support.method_issues import capacity_of

    system, plant, facts = retrospective_plant(monkeypatch)
    start_retrospective(
        system.admin,
        plant.region_id,
        TARGET,
        TARGET,
        TIMES,
        expected_facts=facts.pk,
        expected_capacity=capacity_of(plant).pk,
        now=AFTER_TARGET,
    )
    RetrospectiveUnit.objects.update(
        status="running", lease_token=uuid4(), lease_expires_at=AFTER_TARGET + LEASE
    )

    assert not free_places(AFTER_TARGET, Resource.COMPUTATION)
    assert free_places(AFTER_TARGET, Resource.WEATHER)
    assert free_places(AFTER_TARGET + LEASE + SECOND, Resource.COMPUTATION)


def test_every_point_is_finished_within_a_day_beside_customers_that_go_first(
    weather: WeatherScenario,
) -> None:
    silent = silent_points(weather, 9)
    slices = dict.fromkeys(silent, 8)
    customers = [weather.feeds(weather.plant(str(i), longitude=35 + i)).get().pk for i in range(3)]
    slices |= dict.fromkeys(customers, 8)
    finished: list[int] = []

    for _ in range(96):
        for feed in published(weather):
            slices[feed] -= 1
            state = {
                "dispatched_at": None,
                "last_served_at": weather.clock.now,
                "entry_remaining_items": slices[feed] * SLICE_CALLS,
            }
            if not slices[feed]:
                finished.append(feed)
                state["next_work_at"] = weather.clock.now + timedelta(days=2)
            WeatherFeed.objects.filter(pk=feed).update(**state)
        weather.clock.advance(timedelta(minutes=15))

    assert set(finished[:3]) == set(customers)
    assert finished[3:] == silent


def test_a_round_starts_no_more_units_than_places_were_free(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    weather.places(PLACES)
    ended_at_once: list[Resource] = []

    def dispatch(resource: Resource, *_: object, **__: object) -> bool:
        ended_at_once.append(resource)
        return True

    monkeypatch.setattr(background, "_dispatch_unit", dispatch)
    actors = _background_actors(weather.actors)

    assert background._fill(Resource.COMPUTATION, actors, now=weather.clock.now) == 1
    # The seeded account processes two requests at a time.
    assert background._fill(Resource.WEATHER, actors, now=weather.clock.now) == 2
    assert ended_at_once == [Resource.COMPUTATION, Resource.WEATHER, Resource.WEATHER]


def test_only_the_absence_of_live_work_is_remembered_between_weather_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers = [False, True, True, False]
    monkeypatch.setattr(
        retrospective_throttle, "live_work_open", lambda _now, *, market: answers.pop(0)
    )
    quiet = datetime(2026, 11, 10, 12, tzinfo=UTC)

    asked = [
        retrospective_throttle.live_priority_beside_requests(quiet + timedelta(seconds=second))
        for second in (0, 4, 5, 6, 7, 8)
    ]

    assert asked == [False, False, True, True, False, False]
    assert answers == []
    morning = quiet.replace(hour=5, minute=30)
    monkeypatch.setattr(retrospective_throttle._Quiet, "since", morning - SECOND)
    assert retrospective_throttle.live_priority_beside_requests(morning)


@pytest.mark.parametrize(("took", "kept"), [(0.1, 5), (3.5, 5), (4.5, 5.5), (8, 9)])
def test_a_slow_no_still_serves_those_who_ask_right_after_it(
    monkeypatch: pytest.MonkeyPatch, took: float, kept: float
) -> None:
    clock = 100.0
    questions = 0

    def no_live_work(_now: datetime, *, market: bool) -> bool:
        nonlocal clock, questions
        clock += took
        questions += 1
        return False

    monkeypatch.setattr(retrospective_throttle, "monotonic", lambda: clock)
    monkeypatch.setattr(retrospective_throttle, "live_work_open", no_live_work)
    asked = datetime(2026, 11, 10, 12, tzinfo=UTC)
    retrospective_throttle.live_priority_beside_requests(asked)

    until = asked + timedelta(seconds=kept)
    retrospective_throttle.live_priority_beside_requests(until - timedelta(milliseconds=1))
    assert questions == 1
    retrospective_throttle.live_priority_beside_requests(until)
    assert questions == 2


def test_a_no_is_not_kept_when_live_work_was_found_while_it_was_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = datetime(2026, 11, 10, 12, tzinfo=UTC)
    beside = retrospective_throttle.live_priority_beside_requests

    def live_work_arrives(now: datetime, *, market: bool) -> bool:
        if now > asked:
            return True
        assert beside(asked + timedelta(seconds=2))
        return False

    monkeypatch.setattr(retrospective_throttle, "live_work_open", live_work_arrives)

    assert not beside(asked)
    assert beside(asked + timedelta(seconds=3))


@pytest.mark.parametrize("resource", Resource)
def test_no_background_unit_starts_in_a_morning_window(resource: Resource) -> None:
    morning = datetime(2026, 11, 10, 5, 30, tzinfo=UTC)

    assert not background_admission.may_start(morning, resource)
    assert background_admission.may_start(morning.replace(hour=12), resource)


def test_a_refill_that_fails_rests_until_the_next_cycle(
    weather: WeatherScenario,
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    waiting = silent_points(weather, 2)
    refill = BackgroundRefill(_background_actors(weather.actors))

    def broken(*_: object) -> int:
        raise ValueError

    with monkeypatch.context() as failing:
        failing.setattr(background, "free_places", broken)
        refill()
    refill()

    assert (
        sum(
            isinstance(r.msg, dict)
            and r.msg.get("event") == "background_refill_failed"
            and r.msg.get("resource") == "weather"
            for r in pyracast_logs.records
        )
        == 1
    )
    assert weather.messages() == []
    assert published(weather) == waiting


def test_a_locked_market_account_leaves_the_reading_to_the_next_cycle_without_an_error(
    weather: WeatherScenario,
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    install_store(monkeypatch)
    day = weather.clock.now.date() - timedelta(days=9)
    feed = MeterCollection.objects.create(
        eic="40W000000000001A",
        provider_plant_id=1,
        source_kind="realtime_generation",
        opened_at=NOW,
    )
    reading = MeterRequirement.objects.create(
        period=MeterPeriod.objects.create(collection=feed, period_start=day, period_end=day),
        check_key="initial",
        reason="initial",
        background=True,
        scheduled_for=weather.clock.now,
        available_at=weather.clock.now,
    )
    account, _ = MarketAccount.objects.get_or_create(pk=1)

    with row_locked_elsewhere(MarketAccount, account.pk), short_lock_timeout():
        weather.phase("metering")
    assert weather.messages("epias") == []

    weather.phase("metering")
    assert [message.args[0] for message in weather.messages("epias")] == [reading.pk]


def test_a_fault_of_the_database_in_dispatch_stays_an_error(
    weather: WeatherScenario,
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    silent_points(weather, 1)

    def broken(*_: object, **__: object) -> bool:
        raise OperationalError

    monkeypatch.setattr(background, "reserve_background_candidate", broken)
    BackgroundRefill(_background_actors(weather.actors))()

    assert any(
        isinstance(r.msg, dict)
        and r.msg.get("event") == "background_refill_failed"
        and r.msg.get("resource") == "weather"
        for r in pyracast_logs.records
    )
    assert weather.messages() == []


def test_lock_contention_during_background_reservation_leaves_work_unclaimed(
    weather: WeatherScenario,
    monkeypatch: pytest.MonkeyPatch,
    pyracast_logs: pytest.LogCaptureFixture,
) -> None:
    from psycopg.errors import LockNotAvailable

    silent_points(weather, 1)

    def contended(*_: object, **__: object) -> bool:
        error = OperationalError("lock not available")
        error.__cause__ = LockNotAvailable("lock not available")
        raise error

    monkeypatch.setattr(background, "reserve_background_candidate", contended)
    BackgroundRefill(_background_actors(weather.actors))()

    assert "background_refill_failed" not in pyracast_logs.text
    assert weather.messages() == []

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from pyracast.background.deadlines import DISPATCH_RESERVATION, LEASE
from pyracast.hosted_weather.models import WeatherFeed, WeatherPointSpend
from pyracast.metering.models import (
    MarketAccount,
    MeterCollection,
    MeterPeriod,
    MeterRequirement,
)
from pyracast.method_forecasts import background_admission, retrospective_throttle
from pyracast.method_forecasts.background_admission import Resource, free_places
from pyracast.method_forecasts.models import MethodSlotJob, RetrospectiveUnit
from pyracast.method_forecasts.weather_feeds import PointFields, new_feed
from pyracast.openmeteo.access import Mode
from pyracast.orchestration import background
from pyracast.orchestration.background import BackgroundRefill
from pyracast.orchestration.dispatcher import _background_actors
from tests.support.concurrency import behind_open_transaction
from tests.support.domain import NOW
from tests.support.meter_acquisition import install_store
from tests.support.retrospective import DAY as TARGET
from tests.support.retrospective import NOW as AFTER_TARGET
from tests.support.retrospective import TIMES, retrospective_plant
from tests.support.weather_loads import WeatherScenario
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
    refill = BackgroundRefill(_background_actors(weather.actors))

    def sent() -> list[int]:
        refill()
        return [message.args[0] for message in weather.messages("epias")]

    def ends(reading: int) -> None:
        MeterRequirement.objects.filter(pk=reading).update(status="completed", dispatched_at=None)
        MarketAccount.objects.update(kind="", work_id=None, reserved_until=None)

    assert sent() == [first]
    assert sent() == []
    ends(first)
    MarketAccount.objects.update(provider_pause_until=now + SECOND)
    assert sent() == []
    MarketAccount.objects.update(provider_pause_until=None)
    last = MeterRequirement.objects.filter(pk=third)
    last.update(background=False)
    assert sent() == []
    last.update(background=True, available_at=now + timedelta(minutes=5))
    assert sent() == [second]
    ends(second)
    assert sent() == []
    last.update(available_at=now)
    assert sent() == []
    refill = BackgroundRefill(_background_actors(weather.actors))
    assert sent() == [third]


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


def test_every_point_is_served_within_a_day_beside_customers_that_go_first(
    weather: WeatherScenario,
) -> None:
    slices = dict.fromkeys(silent_points(weather, 9), 8)
    customers = [weather.feeds(weather.plant(str(i), longitude=35 + i)).get().pk for i in range(3)]
    slices |= dict.fromkeys(customers, 8)
    finished: list[int] = []

    for _ in range(96):
        for feed in published(weather):
            slices[feed] -= 1
            state = {"dispatched_at": None, "last_served_at": weather.clock.now}
            if not slices[feed]:
                finished.append(feed)
                state["next_work_at"] = weather.clock.now + timedelta(days=2)
            WeatherFeed.objects.filter(pk=feed).update(**state)
        weather.clock.advance(timedelta(minutes=15))

    assert set(finished[:3]) == set(customers)
    assert set(finished) == set(slices)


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

    assert background._fill(Resource.MARKET, actors, now=weather.clock.now) == 1
    # The seeded account processes two requests at a time.
    assert background._fill(Resource.WEATHER, actors, now=weather.clock.now) == 2
    assert ended_at_once == [Resource.MARKET, Resource.WEATHER, Resource.WEATHER]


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

    assert pyracast_logs.text.count("background_refill_failed resource=weather") == 1
    assert weather.messages() == []
    assert published(weather) == waiting

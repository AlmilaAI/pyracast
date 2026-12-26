from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from threading import Event
from typing import Any
from uuid import uuid4

import httpx
import pytest
from django.db import IntegrityError, connection, transaction
from django.db.models import QuerySet

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership
from pyracast.background.deadlines import LAST_REQUEST_START, LEASE
from pyracast.background.failures import BACK_OFF, ItemsFailedError
from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.models import HostedRun, WeatherFeed, WeatherService
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.hosted_weather.rechecks import HISTORY_RECHECK_INTERVAL
from pyracast.metering.jobs import expire_meter_jobs
from pyracast.metering.models import EpiasCollectionJob, EpiasJobStatus, MeterRequirement
from pyracast.method_forecasts import weather_history_delivery as delivery
from pyracast.method_forecasts import weather_history_reconcile as planner
from pyracast.method_forecasts import weather_history_reservations as reservations
from pyracast.method_forecasts.weather_feed_planning import delivery_items, refresh_progress
from pyracast.method_forecasts.weather_history_planning import (
    WeatherScope,
    quote_scope,
)
from pyracast.method_forecasts.weather_history_progress import weather_history_progress
from pyracast.method_forecasts.weather_history_reservations import (
    BusyItem,
    ReservationDecision,
    ReservedCall,
)
from pyracast.method_forecasts.weather_history_spending import allowance_used
from pyracast.openmeteo.series import HourWindow, Model
from pyracast.orchestration.dispatcher import dispatch_cycle, phases
from pyracast.plants.models import Plant
from pyracast.plants.production_changes import ObservationInput
from tests.support.concurrency import (
    committed_elsewhere,
    paused_in,
    row_locked_elsewhere,
    short_lock_timeout,
)
from tests.support.delivery_health import alarm_count
from tests.support.production_files import enter_observations
from tests.support.weather_loads import (
    AS_OF,
    DAY,
    ENTRY_START,
    HOUR,
    MIDNIGHT_MODELS,
    SECOND,
    TODAY,
    WEATHER_ACTOR,
    WeatherKey,
    WeatherScenario,
    charged,
    complete_horizon,
    held_plant,
    history_rows,
    midnight,
    missing_weather,
    request_key,
    seed_held,
    shorten_history,
    store_answer,
    weather_answer,
    weather_feed,
)
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)

FIRST_DAY = TODAY - 12 * DAY
NO_DATA_ALARM = "weather_history_no_data"
LOAD_CALLS_UPDATE = 'UPDATE "hosted_weather_weatherpointspend" SET "entry_calls"'
RECEIPT_TABLE = '"hosted_weather_hostedrunrecheck"'


class InterruptedWorker(BaseException):
    pass


def _keys(count: int) -> list[WeatherKey]:
    offsets = range((count + len(MIDNIGHT_MODELS) - 1) // len(MIDNIGHT_MODELS))
    return [
        WeatherKey(model, midnight(TODAY - (3 + offset) * DAY))
        for offset in offsets
        for model in MIDNIGHT_MODELS
    ][:count]


def _plant(
    weather: WeatherScenario,
    missing: list[WeatherKey],
    *,
    longitude: float = 35,
    first: date = FIRST_DAY,
    measured: bool = True,
) -> Plant:
    opened = min(first, ENTRY_START)
    if not Plant.objects.exists():
        return held_plant(weather, missing, first=first, opened=opened, measured=measured)
    plant = weather.plant(first=first, longitude=longitude)
    weather.connect(plant, measured=measured)
    seed_held(plant, complete_horizon(opened).difference(missing))
    return plant


def _record_production(plant: Plant, day: date) -> None:
    start = datetime(day.year, day.month, day.day, 9, tzinfo=UTC)
    assert plant.current_configuration_id is not None
    tenant_id = plant.region.tenant_id
    user = Membership.objects.get(tenant_id=tenant_id).user
    result = enter_observations(
        Member(user),
        tenant_id,
        plant.region_id,
        plant.pk,
        configuration_id=plant.current_configuration_id,
        unit="MWh",
        observations=[ObservationInput(start, start + HOUR, Decimal(1), "valid")],
    )
    assert result["count"] == 1


def _load(weather: WeatherScenario, plant: Plant) -> WeatherFeed:
    weather.reconcile()
    return weather.feeds(plant).get()


def _sent(weather: WeatherScenario) -> list[WeatherKey]:
    return [request_key(request) for _, request in weather.requests]


def _pinned(load: WeatherFeed, weather: WeatherScenario) -> list[WeatherKey]:
    return [
        WeatherKey(item.model, item.window.start, item.kind)
        for item in delivery_items(load, weather.clock.now)
    ]


def _alarm(weather: WeatherScenario) -> int:
    return alarm_count(NO_DATA_ALARM, weather.clock.now)


def _assert_charges(weather: WeatherScenario, *loads: WeatherFeed, total: int) -> None:
    calls = sum(charged(load) for load in loads)
    assert calls == allowance_used(weather.clock.now) == total


def _breaker(load: WeatherFeed) -> tuple[int, datetime | None]:
    row = history_rows("WeatherFeed").get(pk=load.pk)
    return int(row.no_data_count), row.next_trial_at


def test_only_the_immediately_preceding_contract_at_the_point_passes_on_trial_state(
    weather: WeatherScenario,
) -> None:
    plant = _plant(weather, _keys(1))
    due = AS_OF + HOUR
    predecessor = weather_feed(plant, no_data_count=20, next_trial_at=due)
    weather.feeds(plant).update(contract_sha256="a" * 64)
    current = _load(weather, plant)
    assert current.pk != predecessor.pk
    assert _breaker(current) == (20, due)
    weather.feeds(plant).update(contract_sha256="b" * 64, no_data_count=19, next_trial_at=None)
    assert _breaker(_load(weather, plant)) == (19, None)
    other = weather.plant("Elsewhere", longitude=36)
    assert _breaker(_load(weather, other)) == (0, None)


def test_database_rejects_inconsistent_weather_history_trial_state(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant()
    load = weather_feed(plant, "active")
    rows = weather.feeds(plant).filter(pk=load.pk)
    for count, deadline in ((-1, None), (21, AS_OF), (20, None), (19, AS_OF)):
        with pytest.raises(IntegrityError), transaction.atomic():
            rows.update(no_data_count=count, next_trial_at=deadline)
    assert _breaker(load) == (0, None)


def _short_claim(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch, load_id: int, calls: int
) -> None:
    sleep = weather.clock.sleep
    last_request = len(weather.requests) + calls

    def reach_actor_deadline(seconds: float) -> None:
        sleep(seconds)
        if len(weather.requests) == last_request:
            weather.clock.seconds += LAST_REQUEST_START.total_seconds()

    with monkeypatch.context() as short:
        short.setattr(weather.clock, "sleep", reach_actor_deadline)
        weather.slice(load_id)


def _first_misses(
    weather: WeatherScenario,
    monkeypatch: pytest.MonkeyPatch,
    count: int,
    pending: int,
    *,
    measured: bool = True,
) -> tuple[Plant, WeatherFeed, list[WeatherKey]]:
    keys = _keys(count + pending)
    plant = _plant(weather, keys, measured=measured)
    if not measured:
        assert EpiasCollectionJob.objects.filter(plant=plant).update(
            available_at=weather.clock.now + HOUR, retry_until=weather.clock.now + DAY
        )
    load = _load(weather, plant)
    assert _pinned(load, weather) == keys
    weather.answer = missing_weather
    _short_claim(weather, monkeypatch, load.pk, count)
    assert _sent(weather) == keys[:count]
    _assert_charges(weather, load, total=count)
    assert _pinned(load, weather) == keys[count:]
    return plant, load, keys[count:]


def _trip(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> tuple[Plant, WeatherFeed, list[WeatherKey]]:
    plant, load, keys = _first_misses(weather, monkeypatch, 20, 2)
    weather.clock.now = weather.requests[-1][0] + HOUR
    weather.requests.clear()
    return plant, load, keys


def test_weather_history_trials_limit_spending_until_data_returns(weather: WeatherScenario) -> None:
    keys = _keys(23)
    plant = _plant(weather, keys)
    load = _load(weather, plant)
    assert _pinned(load, weather) == keys
    ready_before = weather_history_progress(plant, weather.clock.now).ready
    weather.answer = missing_weather
    weather.slice(load.pk)

    assert _sent(weather) == keys[:20]
    _assert_charges(weather, load, total=20)
    assert weather_history_progress(plant, weather.clock.now).ready == ready_before
    first_trial = weather.requests[-1][0] + HOUR
    weather.clock.now = first_trial - SECOND
    assert weather.publish() == []
    weather.deliver(load.pk)
    assert _sent(weather) == keys[:20]
    assert _alarm(weather) == 1
    assert _breaker(load) == (20, first_trial)

    neighbor = _plant(weather, keys[:1], longitude=36)
    neighbor_load = _load(weather, neighbor)
    weather.answer = weather_answer
    weather.slice(neighbor_load.pk)
    assert _alarm(weather) == 1
    _assert_charges(weather, load, neighbor_load, total=21)

    weather.clock.now = first_trial
    weather.answer = missing_weather
    weather.slice(load.pk)
    assert _sent(weather)[21:] == keys[20:21]
    _assert_charges(weather, load, neighbor_load, total=22)
    next_trial = first_trial + HOUR
    weather.clock.now = next_trial - SECOND
    assert weather.publish() == []
    weather.deliver(load.pk)
    _assert_charges(weather, load, neighbor_load, total=22)
    assert _alarm(weather) == 1

    weather.clock.now = next_trial
    weather.answer = weather_answer
    weather.slice(load.pk)
    assert _sent(weather)[22:] == keys[21:22]
    assert _alarm(weather) == 0
    assert _breaker(load) == (0, None)

    weather.slice(load.pk)
    assert _sent(weather)[22:] == keys[21:]
    load.refresh_from_db()
    assert load.entry_complete_at is not None
    assert (load.status, load.failures, load.attempts) == ("active", 0, 4)
    _assert_charges(weather, load, neighbor_load, total=24)
    assert weather_history_progress(plant, weather.clock.now).ready == ready_before + 2


def test_finished_twentieth_miss_preserves_the_breaker_for_forward_work(
    weather: WeatherScenario,
) -> None:
    initial = _keys(20)
    additional = WeatherKey(Model.ICON_GLOBAL, midnight(TODAY + DAY))
    keys = [*initial, additional]
    production_days = sorted({key.first_hour.date() + DAY for key in initial})
    shorten_history(weather)
    plant = weather.plant(first=FIRST_DAY)
    seed_held(plant, complete_horizon(ENTRY_START).difference(keys))
    for day in production_days:
        _record_production(plant, day)
    load = _load(weather, plant)
    assert _pinned(load, weather) == initial
    weather.answer = missing_weather
    weather.slice(load.pk)
    load.refresh_from_db()
    assert load.entry_complete_at is not None
    assert (load.status, load.attempts, charged(load), load.failures) == ("active", 1, 20, 0)
    assert load.lease_token is None
    due = weather.requests[-1][0] + HOUR
    assert _alarm(weather) == 1
    assert _breaker(load) == (20, due)

    weather.clock.advance(SECOND)
    _record_production(plant, TODAY - DAY)
    successor = _load(weather, plant)
    assert successor == load
    assert _pinned(successor, weather) == []
    assert _breaker(successor) == (20, due)
    weather.clock.now = due - SECOND
    assert weather.publish() == []
    weather.deliver(successor.pk)
    _assert_charges(weather, load, total=20)
    weather.clock.now = AS_OF.replace(hour=10) + DAY
    seed_held(
        plant,
        complete_horizon(ENTRY_START, TODAY + DAY) - complete_horizon(ENTRY_START) - {additional},
    )
    assert _pinned(successor, weather) == [additional]
    weather.answer = weather_answer
    weather.slice(successor.pk)
    assert _sent(weather) == keys
    assert _alarm(weather) == 0
    assert charged(successor) == 20
    assert allowance_used(weather.clock.now) == 21


@pytest.mark.parametrize("positive_after_nineteen", [False, True], ids=["trips", "resets"])
def test_single_request_slices_share_the_weather_history_response_count(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch, positive_after_nineteen: bool
) -> None:
    first = date(2026, 4, 4)
    first_named = date(2026, 9, 1)
    production_days = [first, *(first_named + 3 * offset * DAY for offset in range(20))]
    fixed = WeatherKey(Model.ICON_GLOBAL, midnight(first - DAY), "fixed_24h")
    sequence = [
        fixed,
        *(WeatherKey(Model.ICON_GLOBAL, midnight(day)) for day in production_days[1:]),
    ]
    shorten_history(weather, first)
    plant = weather.plant(first=first)
    sequence.reverse()
    seed_held(plant, complete_horizon(first).difference(sequence))
    original = weather.feeds(plant).get()

    for index, (key, day) in enumerate(zip(sequence, production_days, strict=True), 1):
        if index > 1:
            weather.clock.advance(SECOND)
        _record_production(plant, day)
        load = _load(weather, plant)
        assert load == original
        assert _pinned(load, weather) == sequence[index - 1 :]
        assert sequence[index - 1] == key
        if index == 20 and positive_after_nineteen:
            weather.answer = weather_answer
        elif index % 2 == 0:
            weather.answer = lambda request: weather_answer(request, empty=True)
        else:
            weather.answer = missing_weather
        if index == 21 and not positive_after_nineteen:
            assert weather.publish() == []
            break
        _short_claim(weather, monkeypatch, load.pk, 1)
        load.refresh_from_db()
        assert (load.entry_complete_at is not None) == (index == 21)
        assert (load.status, charged(load), load.failures) == ("active", index, 0)
        assert _sent(weather) == sequence[:index]
        assert _alarm(weather) == int(index == 20 and not positive_after_nineteen)
        assert _breaker(load)[0] == (
            index if index <= 19 or not positive_after_nineteen else index - 20
        )

    _assert_charges(weather, original, total=21 if positive_after_nineteen else 20)


def test_short_claims_across_days_trip_before_buying_the_next_key(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = _keys(23)
    plant = _plant(weather, keys)
    load = _load(weather, plant)
    assert _pinned(load, weather) == keys
    weather.answer = missing_weather
    seed_held(plant, complete_horizon(ENTRY_START, TODAY + 4 * DAY) - complete_horizon(ENTRY_START))
    for sent in (6, 12, 18, 19):
        _short_claim(weather, monkeypatch, load.pk, 1 if sent == 19 else 6)
        assert _sent(weather) == keys[:sent]
        _assert_charges(weather, load, total=sent)
        assert _alarm(weather) == 0
        assert _breaker(load) == (sent, None)
        weather.clock.advance(DAY)

    weather.slice(load.pk)
    assert _sent(weather) == keys[:20]
    _assert_charges(weather, load, total=20)
    assert _alarm(weather) == 1
    assert _breaker(load) == (20, weather.requests[-1][0] + HOUR)


def _due_named_receipts(plant: Plant, keys: list[WeatherKey], now: datetime) -> None:
    for key in keys:
        history_rows("HostedRunRecheck").create(
            contract_sha256=contract_sha256("paid", key.model, key.kind),
            latitude=plant.region.latitude,
            longitude=plant.region.longitude,
            mode="paid",
            model=key.model,
            kind=key.kind,
            first_hour=key.first_hour,
            recorded_at=now - HISTORY_RECHECK_INTERVAL,
            cause="mature_confirmed_absence",
            due_at=now,
        )


def test_due_rechecks_that_miss_leave_the_response_count_alone(weather: WeatherScenario) -> None:
    keys = _keys(22)
    plant = _plant(weather, keys)
    _due_named_receipts(plant, keys, weather.clock.now)
    load = _load(weather, plant)
    assert _pinned(load, weather) == keys
    weather.answer = missing_weather

    weather.slice(load.pk)
    assert _sent(weather) == keys[:20]
    assert _breaker(load) == (0, None)
    assert _alarm(weather) == 0

    weather.slice(load.pk)
    assert _sent(weather) == keys
    load.refresh_from_db()
    assert load.entry_complete_at is not None
    assert (load.status, charged(load), load.failures) == ("active", 0, 0)
    assert history_rows("WeatherPointRepairAllowance").get().calls == 22
    assert allowance_used(weather.clock.now) == 22
    assert _breaker(load) == (0, None)
    assert _alarm(weather) == 0
    renewed = _receipt_rows(plant).filter(recorded_at__gt=weather.clock.now - DAY)
    assert renewed.count() == 22


def test_recheck_misses_between_first_misses_neither_add_nor_reset(
    weather: WeatherScenario,
) -> None:
    keys = _keys(23)
    plant = _plant(weather, keys)
    _due_named_receipts(plant, keys[19:], weather.clock.now)
    load = _load(weather, plant)
    assert _pinned(load, weather) == keys
    weather.answer = missing_weather

    weather.slice(load.pk)
    assert _sent(weather) == keys[:20]
    assert _breaker(load) == (19, None)
    assert _alarm(weather) == 0

    weather.slice(load.pk)
    assert _sent(weather) == keys
    assert _breaker(load) == (19, None)
    assert charged(load) == 19
    assert history_rows("WeatherPointRepairAllowance").get().calls == 4
    weather.clock.now = AS_OF.replace(hour=10) + 2 * DAY
    seed_held(
        plant,
        complete_horizon(ENTRY_START, TODAY + 2 * DAY) - complete_horizon(ENTRY_START, TODAY + DAY),
    )
    weather.slice(load.pk)
    assert _breaker(load) == (20, weather.requests[-1][0] + HOUR)
    assert _alarm(weather) == 1


def test_first_load_after_the_upgrade_does_not_trip_on_converted_fixed_markers(
    weather: WeatherScenario,
) -> None:
    first = date(2026, 3, 30)
    fixed = [key for key in complete_horizon(first) if key.kind == "fixed_24h"][:22]
    plant = _plant(weather, fixed, first=first)
    converted_at = (AS_OF - 40 * DAY + HISTORY_RECHECK_INTERVAL).isoformat()
    predecessor = weather_feed(plant)
    weather.feeds(plant).update(contract_sha256="f" * 64)
    _due_named_receipts(plant, fixed, datetime.fromisoformat(converted_at))
    history_rows("HostedRunRecheck").update(cause="legacy_ambiguous_recheck")
    load = _load(weather, plant)
    assert load.pk != predecessor.pk
    assert set(_pinned(load, weather)) == set(fixed)
    weather.answer = missing_weather

    weather.slice(load.pk)
    weather.slice(load.pk)
    assert len(_sent(weather)) == len(fixed)
    assert set(_sent(weather)) == set(fixed)
    load.refresh_from_db()
    assert load.entry_complete_at is not None
    assert (load.status, charged(load)) == ("active", 0)
    assert history_rows("WeatherPointRepairAllowance").get().calls == 22
    assert _breaker(load) == (0, None)
    assert _alarm(weather) == 0


def test_due_rechecks_are_paced_while_tripped_and_data_clears_the_alarm(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    shorten_history(weather)
    plant, load, keys = _trip(weather, monkeypatch)
    trial_at = weather.clock.now
    _due_named_receipts(plant, keys, trial_at)

    def deny_later(request: httpx.Request) -> httpx.Response:
        weather.clock.advance(SECOND)
        return missing_weather(request)

    weather.answer = deny_later
    weather.slice(load.pk)
    assert _sent(weather) == keys[:1]
    assert _breaker(load) == (20, trial_at + HOUR)
    assert _alarm(weather) == 1
    weather.clock.now = trial_at + HOUR - SECOND
    assert weather.publish() == []

    weather.clock.now = trial_at + HOUR
    weather.answer = weather_answer
    weather.slice(load.pk)
    assert _sent(weather) == keys
    assert _breaker(load) == (0, None)
    assert _alarm(weather) == 0


@pytest.mark.usefixtures("paid_road_only")
@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("tripped", [False, True], ids=["normal", "trial"])
def test_weather_faults_preserve_their_longer_retry_and_scope(
    weather: WeatherScenario, status: int, tripped: bool
) -> None:
    keys = _keys(23)
    plant = _plant(weather, keys)
    load = _load(weather, plant)
    weather.answer = missing_weather
    if tripped:
        weather.slice(load.pk)
        weather.clock.now = weather.requests[-1][0] + HOUR
        assert _alarm(weather) == 1
    else:
        weather.limits(1, 10000)
        weather.slice(load.pk)
        weather.limits(2500, 10000)
        weather.reconcile()
        assert _alarm(weather) == 0
    weather.answer = lambda _: httpx.Response(status, headers={"Retry-After": "7200"})
    fault_at = weather.clock.now
    weather.slice(load.pk)
    load.refresh_from_db()
    due = fault_at + 2 * HOUR
    expected_calls = 21 if tripped else 2
    assert (load.status, charged(load), load.failures, load.next_attempt_at) == (
        "active",
        expected_calls,
        1,
        due,
    )
    assert _breaker(load)[0] == (20 if tripped else 1)
    assert WeatherService.objects.get(mode="paid").rate_limited_until == (
        due if status == 429 else None
    )
    neighbor = _plant(weather, keys[:1], longitude=36)
    neighbor_load = _load(weather, neighbor)
    weather.answer = weather_answer
    if status == 503:
        weather.slice(neighbor_load.pk)
        expected_calls += 1
    else:
        assert weather.publish() == []
        weather.deliver(neighbor_load.pk)

    weather.clock.now = due - SECOND
    weather.deliver(load.pk)
    _assert_charges(weather, load, neighbor_load, total=expected_calls)
    assert len(weather.requests) == expected_calls
    weather.clock.now = due
    messages = weather.publish()
    assert len(messages) == 1
    assert messages[0].actor_name == WEATHER_ACTOR
    assert messages[0].args[0] in {load.pk, neighbor_load.pk}


@pytest.mark.usefixtures("paid_road_only")
def test_validated_held_response_clears_no_data_count_but_not_a_transient_streak(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant, load, (held, transient) = _first_misses(weather, monkeypatch, 1, 2)
    weather.feeds(plant).filter(pk=load.pk).update(failures=5)

    def answer(request: httpx.Request) -> httpx.Response:
        if request_key(request) == held:
            committed_elsewhere(lambda: store_answer(request, weather.clock.now))
            return weather_answer(request)
        return httpx.Response(503, headers={"Retry-After": "75"})

    weather.answer = answer
    weather.slice(load.pk)

    assert _sent(weather)[1:] == [held, transient]
    load.refresh_from_db()
    assert (load.status, load.stop_reason, load.failures) == ("stopped", "provider_unavailable", 6)
    assert load.next_attempt_at is None
    assert _breaker(load) == (0, None)
    assert _held_for(plant, held).count() == 1
    _assert_charges(weather, load, total=3)


def test_young_trial_defers_its_key_and_preserves_the_hourly_delay(
    weather: WeatherScenario,
) -> None:
    observed = weather.clock.now
    young = WeatherKey(Model.ICON_GLOBAL, midnight(TODAY))
    (mature,) = _keys(1)
    plant = _plant(weather, [young, mature])
    weather_feed(plant, "active", no_data_count=20, next_trial_at=observed)
    load = _load(weather, plant)
    assert _pinned(load, weather) == [young, mature]
    weather.answer = missing_weather
    weather.slice(load.pk)

    assert _sent(weather) == [young]
    due = observed + HOUR
    assert _breaker(load) == (20, due)
    load.refresh_from_db()
    assert (load.status, load.failures, load.lease_token) == ("active", 0, None)
    assert (
        history_rows("HostedRunRecheck").get(cause="young_deferral").due_at
        == young.first_hour + DAY + 5 * HOUR
    )
    assert not _receipt_rows(plant).exists()
    _assert_charges(weather, load, total=1)
    weather.clock.now = due - SECOND
    assert weather.publish() == []

    weather.clock.now = due
    weather.answer = weather_answer
    weather.slice(load.pk)
    assert _sent(weather) == [young, mature]
    load.refresh_from_db()
    assert load.entry_complete_at is None
    assert not _pinned(load, weather)
    assert (load.status, load.failures) == ("active", 0)
    assert _breaker(load) == (0, None)
    _assert_charges(weather, load, total=2)


def test_refused_item_stays_settled_when_cap_interrupts_the_load(weather: WeatherScenario) -> None:
    keys = _keys(2)
    plant = _plant(weather, keys)
    weather.limits(1, 10000)
    load = _load(weather, plant)
    weather.answer = missing_weather
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, charged(load)) == ("active", 1)
    assert load.entry_limit_reached
    assert _sent(weather) == keys[:1]
    _assert_charges(weather, load, total=1)

    weather.limits(2500, 10000)
    weather.reconcile()
    weather.clock.advance(HOUR)
    weather.slice(load.pk)
    assert _sent(weather) == keys
    load.refresh_from_db()
    assert load.entry_complete_at is not None
    assert (load.status, load.failures, load.attempts) == ("active", 0, 2)
    _assert_charges(weather, load, total=2)
    assert weather.feeds(plant).count() == 1


def _interrupt() -> None:
    raise InterruptedWorker


def _interrupt_at_write(
    table: str,
    command: str,
    *,
    committed: bool,
    interrupt: Callable[[], None] = _interrupt,
) -> Callable[..., Any]:
    def at_write(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        result = execute(sql, params, many, context)
        if (
            sql.startswith(command)
            and table in sql
            and (table != RECEIPT_TABLE or '"recorded_at" =' in sql)
        ):
            if committed:
                transaction.on_commit(interrupt)
            else:
                interrupt()
        return result

    return at_write


@pytest.mark.parametrize("committed", [False, True], ids=["before-commit", "after-commit"])
def test_refusal_receipt_commit_controls_redelivery(
    weather: WeatherScenario, committed: bool
) -> None:
    keys = _keys(2)
    plant = _plant(weather, keys)
    load = _load(weather, plant)
    weather.answer = missing_weather

    with (
        connection.execute_wrapper(
            _interrupt_at_write(RECEIPT_TABLE, "UPDATE", committed=committed)
        ),
        pytest.raises(InterruptedWorker),
    ):
        weather.slice(load.pk)

    assert _sent(weather) == keys[:1]
    _assert_charges(weather, load, total=1)
    load.refresh_from_db()
    weather.clock.now = load.lease_expires_at or weather.clock.now
    weather.slice(load.pk)
    assert _sent(weather) == (keys if committed else [keys[0], *keys])
    load.refresh_from_db()
    assert load.entry_complete_at is not None
    assert (load.status, load.attempts, load.failures) == ("active", 2, 0)
    assert _breaker(load) == (2, None)
    _assert_charges(weather, load, total=2 if committed else 3)
    assert _receipt_rows(plant).count() == 2
    assert not _held_for(plant, keys[0]).exists()
    assert not _held_for(plant, keys[1]).exists()


def test_trip_and_final_disposition_survive_a_crash_after_the_twentieth_receipt(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant, load, (key,) = _first_misses(weather, monkeypatch, 19, 1)
    observed = weather.clock.now
    with (
        connection.execute_wrapper(_interrupt_at_write(RECEIPT_TABLE, "UPDATE", committed=True)),
        pytest.raises(InterruptedWorker),
    ):
        weather.slice(load.pk)

    load.refresh_from_db()
    assert load.status == "collecting"
    assert load.pending_attempt_token
    weather.clock.now = observed + LEASE
    weather.reconcile()
    load.refresh_from_db()
    assert load.entry_complete_at is not None
    assert (load.status, charged(load), load.attempts, load.lease_token) == ("active", 20, 2, None)
    assert _breaker(load) == (20, observed + HOUR)
    assert _alarm(weather) == 1
    assert (
        _receipt_rows(plant).get(model=key.model, first_hour=key.first_hour).recorded_at == observed
    )
    weather.clock.advance(HOUR)
    weather.deliver(load.pk)
    assert weather.publish() == []
    assert _sent(weather) == _keys(20)
    _assert_charges(weather, load, total=20)
    load.refresh_from_db()
    assert load.attempts == 2


def test_lease_expiring_during_remaining_work_check_rolls_back_the_trip(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant, load, (key,) = _first_misses(weather, monkeypatch, 19, 1)

    def check_remaining_work(candidate: WeatherFeed, now: datetime) -> Any:
        refresh_progress(candidate, now)
        assert _sent(weather)[-1] == key
        assert candidate.entry_complete_at
        assert _receipt_rows(plant).count() == 20
        assert _breaker(load) == (20, now + HOUR)
        assert candidate.lease_expires_at is not None
        weather.clock.now = candidate.lease_expires_at

    with monkeypatch.context() as query:
        query.setattr(delivery, "refresh_progress", check_remaining_work)
        weather.slice(load.pk)

    load.refresh_from_db()
    assert (load.status, load.attempts, load.lease_expires_at) == (
        "collecting",
        2,
        weather.clock.now,
    )
    assert _breaker(load) == (19, None)
    assert _alarm(weather) == 0
    assert _receipt_rows(plant).count() == 20
    _assert_charges(weather, load, total=20)
    observed = weather.requests[-1][0]
    weather.reconcile()
    load.refresh_from_db()
    assert load.entry_complete_at is not None
    assert (load.status, load.attempts, load.lease_token) == ("active", 2, None)
    assert _sent(weather) == _keys(20)
    assert _breaker(load) == (20, observed + HOUR)
    assert _receipt_rows(plant).count() == 20
    _assert_charges(weather, load, total=20)


def _history_item(key: WeatherKey) -> HistoryItem:
    return HistoryItem(
        key.model,
        "single_run",
        key.first_hour,
        HourWindow(key.first_hour, key.first_hour + 3 * DAY),
    )


def test_two_trial_reservations_share_one_hourly_slot(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, load, keys = _trip(weather, monkeypatch)
    trial_at = weather.clock.now
    token = uuid4()
    WeatherFeed.objects.filter(pk=load.pk).update(
        status="collecting", lease_token=token, lease_expires_at=trial_at + LEASE
    )

    def reserve(key: WeatherKey) -> ReservedCall | BusyItem | ReservationDecision:
        return reservations.reserve_weather_call(
            load.pk, token, _history_item(key), now=lambda: trial_at
        )

    first, second = paused_in(
        monkeypatch,
        reservations,
        "pending_purchase",
        lambda: reserve(keys[0]),
        lambda: reserve(keys[1]),
        after=True,
        require_blocking=True,
    )
    assert isinstance(first, ReservedCall)
    assert second is ReservationDecision.PAUSE
    _assert_charges(weather, load, total=21)
    assert _breaker(load) == (20, trial_at + HOUR)
    assert weather.requests == []


@pytest.mark.parametrize("interruption", ["before-http", "before-receipt", "actor-deadline"])
def test_only_an_armed_trial_preserves_its_charge_and_defers_redelivery(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch, interruption: str
) -> None:
    shorten_history(weather)
    plant, load, keys = _trip(weather, monkeypatch)
    trial_at = weather.clock.now
    before_http = interruption != "before-receipt"
    weather.answer = missing_weather

    def reach_actor_deadline() -> None:
        weather.clock.seconds += LAST_REQUEST_START.total_seconds()

    write = (
        _interrupt_at_write(
            "hosted_weather_weatherpointspend",
            LOAD_CALLS_UPDATE,
            committed=True,
            interrupt=reach_actor_deadline if interruption == "actor-deadline" else _interrupt,
        )
        if before_http
        else _interrupt_at_write(RECEIPT_TABLE, "UPDATE", committed=False)
    )
    with (
        connection.execute_wrapper(write),
        nullcontext() if interruption == "actor-deadline" else pytest.raises(InterruptedWorker),
    ):
        weather.slice(load.pk)

    if interruption == "actor-deadline":
        load.refresh_from_db()
        assert (load.status, load.lease_token) == ("active", None)
    if before_http:
        assert _sent(weather) == []
        weather.clock.now = trial_at + LEASE
        weather.reconcile()
        _assert_charges(weather, load, total=20)
        assert _breaker(load) == (20, trial_at)
        weather.slice(load.pk)
        assert _sent(weather) == keys[:1]
        _assert_charges(weather, load, total=21)
        assert _breaker(load) == (20, trial_at + LEASE + HOUR)
        return
    _assert_charges(weather, load, total=21)
    assert _sent(weather) == keys[:1]
    due = trial_at + HOUR
    weather.clock.now = due - SECOND
    assert weather.publish() == []
    weather.deliver(load.pk)
    _assert_charges(weather, load, total=21)
    assert _breaker(load) == (20, due)
    assert _receipt_rows(plant).count() == 20

    weather.clock.now = due
    weather.slice(load.pk)
    assert _sent(weather) == [keys[0], keys[0]]
    _assert_charges(weather, load, total=22)
    assert _breaker(load) == (20, due + HOUR)
    assert _receipt_rows(plant).count() == 21


def test_rolled_back_trial_debit_leaves_the_slot_available(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, load, keys = _trip(weather, monkeypatch)

    def expire_after_debit(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        result = execute(sql, params, many, context)
        if sql.startswith(LOAD_CALLS_UPDATE):
            weather.clock.advance(LEASE)
        return result

    weather.answer = missing_weather
    with connection.execute_wrapper(expire_after_debit):
        weather.slice(load.pk)
    _assert_charges(weather, load, total=20)
    assert weather.requests == []

    next_start = weather.clock.now
    weather.slice(load.pk)
    assert _sent(weather) == keys[:1]
    _assert_charges(weather, load, total=21)
    assert _breaker(load) == (20, next_start + HOUR)


def _receipt_rows(plant: Plant) -> QuerySet[Any]:
    return history_rows("HostedRunRecheck").filter(
        cause__in=["mature_unusable_stored", "mature_confirmed_absence"],
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        mode="paid",
    )


def _held_for(plant: Plant, key: WeatherKey) -> QuerySet[HostedRun]:
    return HostedRun.objects.filter(
        latitude=coordinate_decimal(plant.region.latitude),
        longitude=coordinate_decimal(plant.region.longitude),
        mode="paid",
        model=key.model,
        kind=key.kind,
        first_hour=key.first_hour,
    )


def test_history_retries_a_locked_weather_service_without_spending_a_failure(
    weather: WeatherScenario,
    caplog: pytest.LogCaptureFixture,
    retry_jitter: Callable[[int], None],
) -> None:
    shorten_history(weather)
    load = _load(weather, _plant(weather, _keys(1)))
    weather.answer = weather_answer
    service = WeatherService.objects.get(mode="paid")
    retry_jitter(7)

    [message] = weather.publish_weather()
    assert tuple(message.args) == (load.pk,)
    with row_locked_elsewhere(WeatherService, service.pk), short_lock_timeout():
        weather.deliver(load.pk)

    assert "weather_history_delivery_failed" not in caplog.text
    assert "error_type=LockNotAvailable" in caplog.text
    load.refresh_from_db()
    retry_at = AS_OF + timedelta(seconds=37)
    assert (load.status, load.lease_token, load.failures, load.next_attempt_at) == (
        "active",
        None,
        0,
        retry_at,
    )
    assert not weather.requests
    assert charged(load) == 0
    assert not weather.publish_weather()
    weather.clock.now = retry_at
    with row_locked_elsewhere(WeatherService, service.pk), short_lock_timeout():
        assert "background" in dispatch_cycle(weather.actors, retry_at)
    assert "dispatch_phase_failed phase=background" in caplog.text

    weather.slice(load.pk)
    assert _sent(weather) == _keys(1)


@pytest.mark.parametrize(
    "collision",
    ["insert", "update", "acquisition"],
)
@pytest.mark.parametrize("expires", [False, True], ids=["current", "expired"])
def test_contended_history_reservation_rechecks_committed_evidence(
    weather: WeatherScenario,
    monkeypatch: pytest.MonkeyPatch,
    collision: str,
    expires: bool,
) -> None:
    shorten_history(weather)
    plant, load, (key,) = _first_misses(weather, monkeypatch, 19, 1)
    started = weather.clock.now
    fields = {"model": key.model, "kind": key.kind, "first_hour": key.first_hour}
    rows = _receipt_rows(plant).filter(**fields)
    recorded = started if collision == "acquisition" else started + SECOND
    expected = 20 if collision == "acquisition" else 19

    def create_receipt(at: datetime) -> None:
        rows.create(
            contract_sha256=contract_sha256("paid", key.model, key.kind),
            latitude=plant.region.latitude,
            longitude=plant.region.longitude,
            mode="paid",
            recorded_at=at,
            cause="mature_confirmed_absence",
            due_at=at + 30 * DAY,
            **fields,
        )

    if collision == "update":
        create_receipt(started - 30 * DAY)
    competing_write = Event()

    def write_competing_evidence() -> None:
        with transaction.atomic():
            if collision == "acquisition":
                from pyracast.hosted_weather.store import store_series
                from pyracast.openmeteo.access import configured_access
                from pyracast.openmeteo.fetch import fetch_run
                from pyracast.openmeteo.series import Point

                item = _history_item(key)
                point = Point(39, 35)
                result = fetch_run(
                    configured_access(),
                    item.model,
                    point,
                    key.first_hour,
                    item.window,
                    now=lambda: recorded,
                    transport=httpx.MockTransport(weather_answer),
                )
                assert store_series(item, result, point, clock=lambda: recorded) == "stored"
            elif collision == "update":
                rows.filter(**fields).update(recorded_at=recorded, due_at=recorded + 30 * DAY)
            else:
                create_receipt(recorded)
            # paused_in resumes the holder only once the worker is blocked on its lock.
            competing_write.set()
            assert len(weather.requests) == expected
            if expires:
                weather.clock.now = started + LEASE

    weather.answer = weather_answer if collision == "acquisition" else missing_weather
    paused_in(
        monkeypatch,
        competing_write,
        "set",
        write_competing_evidence,
        lambda: weather.slice(load.pk),
        after=True,
        require_blocking=True,
    )

    assert _sent(weather) == _keys(expected)
    _assert_charges(weather, load, total=expected)
    load.refresh_from_db()
    assert load.status == ("collecting" if expires else "active")
    assert (load.entry_complete_at is None) == expires
    if collision == "acquisition":
        assert not rows.exists()
        assert list(_held_for(plant, key).values_list("fetched_at", "version")) == [(recorded, 1)]
        assert _breaker(load) == (19 if expires else 0, None)
    else:
        assert list(rows.values_list("first_hour", "recorded_at")) == [(key.first_hour, recorded)]
        assert not _held_for(plant, key).exists()
        assert _breaker(load) == (19, None)


@pytest.mark.parametrize("answer", ["refusal", "acquisition"])
def test_platform_observation_survives_lost_production_coverage(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    shorten_history(weather)
    plant, load, (key,) = _first_misses(weather, monkeypatch, 1, 1, measured=False)
    deadline = weather.clock.now + SECOND
    jobs = EpiasCollectionJob.objects.filter(plant=plant)
    checks = MeterRequirement.objects.filter(epiascollectionjob__in=jobs)
    assert checks.update(status="pending", available_at=deadline, retry_until=deadline)
    assert jobs.update(
        status=EpiasJobStatus.PENDING, background=True, available_at=deadline, retry_until=deadline
    )
    table = RECEIPT_TABLE if answer == "refusal" else f'"{HostedRun._meta.db_table}"'

    def expire_meter_evidence(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        result = execute(sql, params, many, context)
        if table in sql and (
            sql.startswith("INSERT")
            if answer == "acquisition"
            else sql.startswith("UPDATE") and '"recorded_at" =' in sql
        ):
            weather.clock.now = deadline
            committed_elsewhere(lambda: expire_meter_jobs(deadline))
        return result

    weather.answer = missing_weather if answer == "refusal" else weather_answer
    with connection.execute_wrapper(expire_meter_evidence):
        weather.slice(load.pk)

    assert checks.filter(status="failed").exists()
    assert jobs.filter(status=EpiasJobStatus.SUPERSEDED).exists()
    assert _sent(weather) == _keys(2)
    load.refresh_from_db()
    assert load.status == "active"
    assert load.lease_expires_at is None
    assert weather.clock.now == deadline
    assert _pinned(load, weather) == []
    assert _breaker(load) == (2 if answer == "refusal" else 0, None)
    assert _receipt_rows(plant).count() == (2 if answer == "refusal" else 1)
    assert _held_for(plant, key).exists() == (answer == "acquisition")
    _assert_charges(weather, load, total=2)

    weather.clock.advance(LEASE)
    assert weather.publish() == []
    load.refresh_from_db()
    assert load.entry_complete_at is not None
    assert (load.status, load.lease_token) == ("active", None)
    assert _sent(weather) == _keys(2)
    _assert_charges(weather, load, total=2)


def test_concurrently_held_data_skips_a_due_trial_without_consuming_it(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    plant, load, keys = _trip(weather, monkeypatch)
    trial_at = weather.clock.now

    def fill_first_after_listing(candidate: WeatherFeed, now: datetime) -> tuple[HistoryItem, ...]:
        items = delivery_items(candidate, now)
        if not weather.requests:
            committed_elsewhere(lambda: seed_held(plant, keys[:1]))
        return items

    weather.answer = missing_weather
    with monkeypatch.context() as concurrent:
        concurrent.setattr(delivery, "delivery_items", fill_first_after_listing)
        weather.slice(load.pk)
    assert _sent(weather) == keys[1:]
    _assert_charges(weather, load, total=21)
    assert _breaker(load) == (20, trial_at + HOUR)
    assert _alarm(weather) == 1
    assert _receipt_rows(plant).filter(model=keys[1].model, first_hour=keys[1].first_hour).exists()


def _reconcile_phase(weather: WeatherScenario) -> str:
    return dict(phases(weather.actors, weather.clock.now))["reconcile"]().error


def test_discovery_failure_backs_off_without_opening_a_feed(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    keys = _keys(1)
    affected = _plant(weather, keys)
    healthy = _plant(weather, keys, longitude=36)
    weather.feeds(affected).delete()
    monkeypatch.setattr(planner, "_admissions", planner._Rotation())
    checks: list[datetime] = []

    def unavailable(plant: Plant, now: datetime) -> bool:
        assert plant.pk == affected.pk
        checks.append(now)
        raise RuntimeError("failed qualification")

    with monkeypatch.context() as mismatch:
        mismatch.setattr(planner, "qualifying_feed_site", unavailable)
        with pytest.raises(ItemsFailedError) as error:
            _reconcile_phase(weather)
        assert not weather.feeds(affected).exists()
        assert error.value.count == 1
        assert "weather_feed_reconcile_failed" in caplog.text
        assert _reconcile_phase(weather) == ""
        healthy_load = weather.feeds(healthy).get()
        weather.slice(healthy_load.pk)
        assert weather.publish() == []
        for elapsed in (SECOND, BACK_OFF - SECOND):
            weather.clock.now = AS_OF + elapsed
            assert _reconcile_phase(weather) == ""
            assert weather.publish() == []
        assert not weather.feeds(affected).exists()
        assert checks == [AS_OF]
        assert allowance_used(weather.clock.now) == 1
    weather.clock.now = AS_OF + BACK_OFF
    assert _reconcile_phase(weather) == ""
    load = weather.feeds(affected).get()
    weather.slice(load.pk)
    assert weather.feeds(affected).count() == 1
    load.refresh_from_db()
    assert load.entry_complete_at is not None
    assert (load.status, allowance_used(weather.clock.now)) == ("active", 2)


@pytest.mark.parametrize("already_created", [False, True], ids=["planning", "active"])
def test_concurrent_fill_resolves_an_empty_weather_scope_without_planning_failure(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch, already_created: bool
) -> None:
    keys = _keys(1)
    plant = _plant(weather, keys)
    if already_created:
        load = _load(weather, plant)
        committed_elsewhere(lambda: seed_held(plant, keys))
        weather.slice(load.pk)
        load.refresh_from_db()
        assert load.entry_complete_at is not None
        assert (load.status, charged(load)) == ("active", 0)
    else:
        checks: list[datetime] = []

        def fill(load: WeatherFeed, now: datetime) -> None:
            checks.append(now)
            refresh_progress(load, now)
            if len(checks) == 1:
                assert load.entry_complete_at is None
                committed_elsewhere(lambda: seed_held(plant, keys))

        monkeypatch.setattr(planner, "refresh_progress", fill)
        assert _reconcile_phase(weather) == ""
        assert weather.feeds(plant).get().entry_complete_at is None
        assert _reconcile_phase(weather) == ""
        assert weather.feeds(plant).get().entry_complete_at == AS_OF
        assert checks == [AS_OF, AS_OF]
    weather.reconcile()
    assert weather.publish() == []
    assert not weather.requests
    assert allowance_used(weather.clock.now) == 0


def test_reconcile_does_not_open_a_feed_when_quiet_time_ends_during_qualification(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    weather.clock.now = AS_OF.replace(hour=5, minute=24, second=59)
    plant = _plant(weather, _keys(1))

    weather.feeds(plant).delete()
    from pyracast.method_forecasts.weather_feeds import qualifying_feed_site as qualify

    def qualify_at_quiet_boundary(candidate: Plant, now: datetime) -> bool:
        eligible = qualify(candidate, now)
        assert eligible
        weather.clock.advance(SECOND)
        return eligible

    with monkeypatch.context() as advancing:
        advancing.setattr(planner, "qualifying_feed_site", qualify_at_quiet_boundary)
        assert _reconcile_phase(weather) == ""
    assert not weather.feeds(plant).exists()
    assert weather.publish() == []
    assert not weather.requests
    assert allowance_used(weather.clock.now) == 0

    weather.clock.now = AS_OF
    load = _load(weather, plant)
    assert len(delivery_items(load, weather.clock.now)) == 1


def _irradiance_gap(request: httpx.Request, *, wind: bool) -> httpx.Response:
    data = weather_answer(request).json()
    for name, values in data["hourly"].items():
        if name != "time" and not (wind and name.startswith("wind_speed")):
            data["hourly"][name] = [None] * len(values)
    return httpx.Response(200, json=data)


@pytest.mark.parametrize("wind", [False, True])
def test_unusable_trial_keeps_the_alarm_and_defers_the_named_run(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch, wind: bool
) -> None:
    shorten_history(weather)
    plant, load, keys = _trip(weather, monkeypatch)
    now = weather.clock.now
    weather.answer = lambda request: _irradiance_gap(request, wind=wind)
    weather.slice(load.pk)
    assert _sent(weather) == keys[:1]
    assert _held_for(plant, keys[0]).count() == 1
    assert _breaker(load) == (20, now + HOUR)
    assert _alarm(weather) == 1
    assert _pinned(load, weather) == keys[1:]
    assert (
        _receipt_rows(plant)
        .filter(model=keys[0].model, first_hour=keys[0].first_hour, recorded_at=now)
        .exists()
    )


@pytest.mark.parametrize("fixed", [False, True])
@pytest.mark.parametrize("wind", [False, True])
def test_occupied_unusable_weather_is_neither_ready_nor_immediately_buyable(
    weather: WeatherScenario, fixed: bool, wind: bool
) -> None:
    from pyracast.method_forecasts.weather_history_planning import quote_weather_history

    first = date(2026, 4, 3) if fixed else FIRST_DAY
    key = WeatherKey(Model.ICON_GLOBAL, midnight(first), "fixed_24h") if fixed else _keys(1)[0]
    plant = _plant(weather, [key], first=first)
    load = _load(weather, plant)
    before = quote_weather_history(plant, weather.clock.now)
    weather.answer = lambda request: _irradiance_gap(request, wind=wind)
    weather.slice(load.pk)
    after = quote_weather_history(plant, weather.clock.now)
    assert _sent(weather) == [key]
    assert after.planned == 0
    assert after.ready == before.ready
    assert after.awaiting_recheck == int(not fixed)
    assert _receipt_rows(plant).count() == int(not fixed)
    weather.reconcile()
    assert weather.publish_weather() == []


@pytest.mark.parametrize("reverse", [False, True])
def test_history_needs_no_purchase_when_two_young_versions_cover_opposite_days(
    weather: WeatherScenario, reverse: bool
) -> None:
    from pyracast.hosted_weather.fetching import fetch_history_item
    from pyracast.hosted_weather.store import store_series
    from pyracast.method_forecasts.weather_history_planning import quote_weather_history
    from pyracast.openmeteo.access import configured_access
    from tests.support.hosted_weather import POINT

    key = _keys(1)[0]
    item = _history_item(key)
    plant = _plant(weather, [key])
    load = _load(weather, plant)
    for version, index in enumerate((10, 34) if reverse else (34, 10), 1):

        def answer(request: httpx.Request, index: int = index) -> httpx.Response:
            data = weather_answer(request).json()
            data["hourly"]["direct_normal_irradiance"][index] = None
            return httpx.Response(200, json=data)

        at = key.first_hour + (6 + version) * HOUR

        def clock(at: datetime = at) -> datetime:
            return at

        series = fetch_history_item(
            item,
            configured_access(),
            POINT,
            now=clock,
            transport=httpx.MockTransport(answer),
        )
        assert store_series(item, series, POINT, version=version) == "stored"
    quote = quote_weather_history(plant, weather.clock.now)
    assert quote.keys == ()
    assert quote.ready == quote.total
    token = uuid4()
    WeatherFeed.objects.filter(pk=load.pk).update(
        status="collecting", lease_token=token, lease_expires_at=AS_OF + LEASE
    )
    assert (
        reservations.reserve_weather_call(load.pk, token, item, now=lambda: AS_OF)
        == ReservationDecision.SKIP
    )
    weather.clock.advance(LEASE + SECOND)
    weather.deliver(load.pk)
    assert _sent(weather) == []
    _assert_charges(weather, load, total=0)


def test_late_lower_weather_id_invalidates_an_idle_history_plan(weather: WeatherScenario) -> None:
    from tests.support.concurrency import behind_open_transaction

    lower = WeatherKey(Model.ICON_GLOBAL, midnight(FIRST_DAY - 4 * DAY))
    higher = WeatherKey(Model.ICON_GLOBAL, midnight(FIRST_DAY - 3 * DAY))

    plant = _plant(weather, [lower, higher])

    def plan() -> object:
        seed_held(plant, [higher])
        planner.reconcile_weather_feeds(AS_OF)
        return weather.feeds(plant).get().entry_complete_at

    _, cached = behind_open_transaction(
        lambda: seed_held(plant, [lower]), plan, expect_waiter="returns"
    )
    assert _held_for(plant, lower).get().pk < _held_for(plant, higher).get().pk
    planner.reconcile_weather_feeds(AS_OF)
    assert cached is None
    assert weather.feeds(plant).get().entry_complete_at == AS_OF


@pytest.mark.parametrize("case", ["night", "altitude", "night_zeros"])
def test_only_usable_daylight_closes_a_young_trial(weather: WeatherScenario, case: str) -> None:
    now = weather.clock.now
    key = WeatherKey(Model.ICON_GLOBAL, midnight(TODAY))
    plant = _plant(weather, [key])
    weather_feed(plant, "active", no_data_count=20, next_trial_at=now)
    load = _load(weather, plant)

    def answer(request: httpx.Request) -> httpx.Response:
        data = weather_answer(request).json()
        if case == "altitude":
            data["elevation"] = 50000
        if case == "night":
            for name, values in data["hourly"].items():
                if name != "time":
                    data["hourly"][name] = [
                        0.0 if i % 24 == 1 else None for i in range(len(values))
                    ]
        else:
            data["hourly"]["shortwave_radiation"][1::24] = [0.0] * 3
        return httpx.Response(200, json=data)

    weather.answer = answer
    weather.slice(load.pk)
    assert _sent(weather) == [key]
    row = _held_for(plant, key).get()
    assert row.ghi[0] == 0.0
    assert not _receipt_rows(plant).exists()
    load.refresh_from_db()
    if case == "night_zeros":
        assert _breaker(load) == (0, None)
        assert history_rows("HostedRunRecheck").get().due_at is None
    else:
        assert _breaker(load) == (20, now + HOUR)
        assert (
            history_rows("HostedRunRecheck").get(cause="young_deferral").due_at
            == key.first_hour + DAY + 5 * HOUR
        )


def test_a_held_run_after_the_cutoff_cannot_trigger_a_duplicate_purchase(
    weather: WeatherScenario,
) -> None:
    from pyracast.method_forecasts.weather_history_planning import quote_weather_history

    (key,) = _keys(1)
    plant = _plant(weather, [key])
    now = weather.clock.now
    seed_held(plant, [key], fetched_at=now + SECOND)
    planner.reconcile_weather_feeds(now)
    assert not weather.feeds(plant).get().entry_complete_at
    assert weather.feeds(plant).get().next_work_at == now + SECOND
    pending = quote_weather_history(plant, now)
    assert pending.ready + 1 == pending.total
    assert not pending.keys
    weather.clock.advance(SECOND)
    planner.reconcile_weather_feeds(weather.clock.now)
    assert weather.feeds(plant).filter(next_work_at__gt=weather.clock.now).exists()
    assert quote_weather_history(plant, weather.clock.now).ready == pending.total
    assert not weather.requests


def test_a_stored_unusable_recheck_renews_the_receipt_without_another_miss(
    weather: WeatherScenario,
) -> None:
    keys = _keys(1)
    plant = _plant(weather, keys)
    now = weather.clock.now
    _due_named_receipts(plant, keys, now)
    load = _load(weather, plant)
    weather.answer = lambda request: _irradiance_gap(request, wind=True)
    weather.slice(load.pk)
    assert _sent(weather) == keys
    assert _breaker(load) == (0, None)
    assert _receipt_rows(plant).get().recorded_at == now
    assert _held_for(plant, keys[0]).get().version == 1
    assert not _pinned(load, weather)


def test_summer_history_counts_a_complete_run_after_its_permanent_leading_gap(
    weather: WeatherScenario,
) -> None:
    from pyracast.method_forecasts.weather_history_planning import quote_weather_history

    day = date(2026, 6, 21)
    key = WeatherKey(Model.ECMWF_AIFS025_SINGLE, midnight(day))
    weather.clock.now = midnight(day + 2 * DAY) + 9 * HOUR
    shorten_history(weather, day)
    plant = weather.plant(first=day)
    weather.connect(plant)
    keys = complete_horizon(day, day + 2 * DAY)
    annual = complete_horizon(weather.feeds(plant).get().entry_first_day, day + 2 * DAY)
    seed_held(plant, annual - {key}, fetched_at=weather.clock.now)

    def answer(request: httpx.Request) -> httpx.Response:
        payload = weather_answer(request).json()
        for name, values in payload["hourly"].items():
            if name != "time":
                values[:4] = [None] * 4
        return httpx.Response(200, json=payload)

    weather.answer = answer
    weather.slice(_load(weather, plant).pk)

    assert _sent(weather) == [key]
    assert _held_for(plant, key).get().ghi[:3] == [None] * 3
    quote = quote_weather_history(plant, weather.clock.now)
    assert quote.ready == quote.total == len(keys)
    assert weather_history_progress(plant, weather.clock.now).state == "ready"


def test_an_isolated_day_needs_only_the_midnight_runs_available_that_morning(
    weather: WeatherScenario,
) -> None:
    from pyracast.method_forecasts.weather_history_planning import quote_weather_history

    day = date(2026, 6, 21)
    plant = weather.plant(first=day)
    _record_production(plant, day)
    quote = quote_weather_history(plant, AS_OF)
    assert {item.model for item in quote.keys if item.run_time == midnight(day)} == {
        Model.ICON_GLOBAL,
        Model.GFS_GLOBAL,
    }


@pytest.mark.parametrize("young", [True, False])
def test_invalid_named_metadata_waits_for_its_recorded_retry(
    weather: WeatherScenario, young: bool
) -> None:
    from pyracast.method_forecasts.weather_history_planning import quote_weather_history

    key = WeatherKey(Model.ICON_GLOBAL, midnight(TODAY)) if young else _keys(1)[0]
    plant = _plant(weather, [key])
    load = _load(weather, plant)

    def invalid_height(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={**weather_answer(request).json(), "elevation": 50000})

    weather.answer = invalid_height
    weather.slice(load.pk)
    assert _sent(weather) == [key]
    assert _breaker(load) == (1, None)
    retry_at = key.first_hour + DAY + 5 * HOUR if young else AS_OF + HISTORY_RECHECK_INTERVAL
    quote = quote_weather_history(plant, weather.clock.now)
    assert quote.ready + 1 == quote.total
    assert quote.planned == 0
    assert quote.deferred_until == retry_at
    assert quote.awaiting_recheck == int(not young)
    weather.clock.now = retry_at - SECOND
    assert key not in _pinned(load, weather)
    weather.clock.now = retry_at
    assert key in _pinned(load, weather)
    assert _sent(weather) == [key]


@pytest.mark.parametrize("young", [True, False])
def test_invalid_named_metadata_alone_does_not_authorize_a_purchase(
    weather: WeatherScenario, young: bool
) -> None:
    from dataclasses import replace

    from pyracast.hosted_weather.fetching import fetch_history_item
    from pyracast.hosted_weather.store import store_series
    from pyracast.method_forecasts.weather_history_planning import quote_weather_history
    from pyracast.openmeteo.access import configured_access
    from tests.support.hosted_weather import POINT

    key = WeatherKey(Model.ICON_GLOBAL, midnight(TODAY)) if young else _keys(1)[0]
    plant = _plant(weather, [key])
    item = _history_item(key)
    series = fetch_history_item(
        item,
        configured_access(),
        POINT,
        now=lambda: AS_OF,
        transport=httpx.MockTransport(weather_answer),
    )
    invalid = replace(series, cell=replace(series.cell, elevation_m=50000))
    assert store_series(item, invalid, POINT) == "stored"
    quote = quote_weather_history(plant, AS_OF + SECOND)
    assert quote.ready + 1 == quote.total
    assert quote.planned == quote.awaiting_recheck == 0
    assert quote.deferred_until is None


def test_a_fixed_window_ending_at_local_midnight_does_not_serve_the_next_day(
    weather: WeatherScenario,
) -> None:
    from dataclasses import replace
    from zoneinfo import ZoneInfo

    from pyracast.method_forecasts.weather_history_eligibility import history_site

    first = date(2026, 3, 20)
    plant = weather.plant(first=first)
    site = history_site(plant, AS_OF)
    assert site is not None
    days = frozenset({first, first + 2 * DAY})
    scope = WeatherScope(replace(site, zone=ZoneInfo("UTC")), days)
    quote = quote_scope(scope, AS_OF)
    assert {item.window.start.date() for item in quote.keys} == days


@pytest.mark.parametrize("hours", [1, 3])
def test_a_feed_resumes_by_itself_once_the_provider_answers_again(
    weather: WeatherScenario, hours: int
) -> None:
    keys = _keys(1)
    plant = _plant(weather, keys)
    load = _load(weather, plant)
    began = weather.clock.now
    failed: list[int] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if weather.clock.now < began + hours * HOUR:
            failed.append(round((weather.clock.now - began) / (60 * SECOND)))
            return httpx.Response(503)
        return weather_answer(request)

    weather.answer = answer
    while weather.clock.now < began + (hours + 4) * HOUR:
        weather.reconcile()
        for message in weather.publish():
            weather.deliver(message.args[0])
        weather.clock.advance(600 * SECOND)
    weather.reconcile()

    load.refresh_from_db()
    assert (load.status, load.stop_reason) == ("active", ""), failed
    assert load.entry_complete_at is not None

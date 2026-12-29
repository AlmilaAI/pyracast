import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from importlib import import_module, util
from threading import Barrier
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from django.db import connection as database
from django.db import connections
from django.utils.html import strip_tags

from pyracast.hosted_weather.models import (
    WeatherFeed,
    WeatherPointSpend,
    WeatherPurchaseAttempt,
    WeatherService,
)
from pyracast.hosted_weather.plan import HistoryItem, Kind
from pyracast.method_forecasts.retrospective_throttle import QUIET_KEPT
from pyracast.method_forecasts.weather_feed_planning import delivery_items
from pyracast.method_forecasts.weather_feeds import point_fields
from pyracast.method_forecasts.weather_history_reservations import (
    BusyItem,
    ReservationDecision,
    ReservedCall,
    reserve_weather_call,
)
from pyracast.method_forecasts.weather_history_spending import allowance_used
from pyracast.openmeteo.series import HourWindow, Model
from pyracast.orchestration.kinds import METHOD_ISSUE
from pyracast.plants.models import (
    Plant,
)
from tests.support.concurrency import behind_open_transaction, committed_elsewhere
from tests.support.method_issues import fake_version, pending_slot
from tests.support.weather_accounts import (
    deny_access,
    history_usage,
    seed_calls,
    seed_services,
)
from tests.support.weather_loads import (
    AS_OF,
    DAY,
    ENTRY_START,
    GATE_DAY,
    HOUR,
    SECOND,
    TODAY,
    WeatherKey,
    WeatherScenario,
    addressed_to,
    charged,
    complete_horizon,
    dispatch_slice,
    history_rows,
    midnight,
    new_load,
    observe_missing_run,
    plant_without_weather,
    quote_has,
    quote_history,
    record_day,
    request_key,
    seed_facts,
    seed_held,
    shorten_history,
    weather_answer,
)
from tests.support.weather_loads import (
    weather as weather,
)

pytestmark = pytest.mark.django_db(transaction=True)


def _settle_caps(weather: WeatherScenario) -> None:
    for _ in range(2):
        messages = weather.publish()
        if messages:
            (message,) = messages
            weather.deliver(message.args[0])


def _race_weather_publications(weather: WeatherScenario) -> None:
    rendezvous = Barrier(2, timeout=10)

    def dispatch() -> None:
        try:
            rendezvous.wait()
            weather.phase("background")
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        contenders = [pool.submit(dispatch) for _ in range(2)]
        for contender in contenders:
            contender.result(timeout=20)


def _morning_check(weather: WeatherScenario, plant: Plant, at: datetime) -> dict[WeatherKey, str]:
    from pyracast.method_forecasts.models import MethodCheck

    weather.clock.now = at
    weather.phase("method")
    messages = weather.messages(METHOD_ISSUE.queue)
    if weather.feeds(plant).exists():
        point, message = messages
        assert point.actor_name == "collect_morning_weather"
        weather.actors[point.actor_name](*point.args)
    else:
        (message,) = messages
    assert message.actor_name == METHOD_ISSUE.actor
    (identifier,) = message.args
    weather.actors[message.actor_name](identifier)
    check = MethodCheck.objects.get(job_id=identifier, job__plant=plant, check_at=at)
    return {
        WeatherKey(Model(run["member"]), datetime.fromisoformat(run["run"])): run["outcome"]
        for run in check.runs
        if run["outcome"] in {"held", "complete"}
    }


def _caught_up(weather: WeatherScenario) -> Plant:
    first = TODAY - 3 * DAY
    shorten_history(weather)
    plant = weather.plant(first=first)
    weather.connect(plant)
    seed_facts(weather, plant, first)
    seed_held(plant, complete_horizon(ENTRY_START))
    fake_version(weather.monkeypatch)
    return plant


def _prepare_next_day(weather: WeatherScenario, plant: Plant) -> None:
    weather.clock.now = GATE_DAY + DAY + 5 * HOUR + timedelta(minutes=39)
    record_day(plant, TODAY)


def test_weather_per_load_limit_resumes_the_same_load_after_an_increase(
    weather: WeatherScenario,
) -> None:
    from pyracast.method_forecasts.weather_history_progress import weather_history_progress

    plant = plant_without_weather(weather)
    weather.limits(40, 10000)
    load = new_load(weather, plant)
    assert len(delivery_items(load, weather.clock.now)) == 268
    for _ in range(2):
        weather.slice(load.pk)
    _settle_caps(weather)
    load.refresh_from_db()
    assert (load.status, charged(load), allowance_used(AS_OF), len(weather.requests)) == (
        "active",
        40,
        40,
        40,
    )
    assert load.entry_limit_reached
    assert weather.publish() == []
    assert allowance_used(weather.clock.now) == 40
    weather.limits(2500, 10000)
    weather.reconcile()
    assert weather_history_progress(plant, weather.clock.now).state == "queued"
    weather.slice(load.pk)
    assert weather.feeds(plant).get().pk == load.pk
    assert charged(weather.feeds(plant).get()) == 60
    assert allowance_used(weather.clock.now) == 60


def test_weather_monthly_allowance_matches_every_send_and_resets_at_utc_month(
    weather: WeatherScenario,
) -> None:
    weather.limits(40, 50)
    first = plant_without_weather(weather, name="First plant")
    one = new_load(weather, first)
    second = plant_without_weather(weather, name="Second plant", longitude=36)
    two = new_load(weather, second)
    assert allowance_used(AS_OF) == 0

    def check_commit(request: httpx.Request) -> httpx.Response:
        assert not database.in_atomic_block
        owner = first if addressed_to(first, request) else second
        used, calls = committed_elsewhere(
            lambda: (allowance_used(AS_OF), charged(weather.feeds(owner).get()))
        )
        assert used == len(weather.requests)
        assert calls == sum(addressed_to(owner, sent) for _, sent in weather.requests)
        if used == 49:
            weather.clock.advance(100 * SECOND)
        return weather_answer(request)

    weather.answer = check_commit
    for _ in range(3):
        dispatch_slice(weather)
    one.refresh_from_db()
    two.refresh_from_db()
    assert (charged(one), charged(two), allowance_used(AS_OF)) == (40, 9, 49)
    _race_weather_publications(weather)
    (final,) = weather.messages()
    weather.deliver(final.args[0])
    _settle_caps(weather)
    one.refresh_from_db()
    two.refresh_from_db()
    assert charged(one) + charged(two) == allowance_used(AS_OF) == len(weather.requests) == 50
    assert (one.status, two.status) == ("active", "active")
    assert not weather.publish()
    assert history_usage().count() == 1
    weather.clock.now = datetime(2027, 1, 1, tzinfo=UTC)
    weather.answer = weather_answer
    for _ in range(2):
        dispatch_slice(weather)
    assert allowance_used(weather.clock.now) == 40
    assert allowance_used(AS_OF) == 50


def test_history_waits_through_the_final_minute_of_the_utc_month(weather: WeatherScenario) -> None:
    weather.limits(1, 1)
    load = new_load(weather, plant_without_weather(weather))
    midnight_utc = datetime(2027, 1, 1, tzinfo=UTC)
    weather.clock.now = midnight_utc - timedelta(seconds=60)
    assert weather.publish() == []
    load.refresh_from_db()
    assert (load.status, charged(load), allowance_used(weather.clock.now)) == ("active", 0, 0)
    assert weather.requests == []
    weather.clock.now = midnight_utc
    weather.slice(load.pk)
    assert [at for at, _ in weather.requests] == [midnight_utc]
    assert allowance_used(midnight_utc) == 1


def test_a_month_rollover_before_handoff_refunds_the_original_month(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.openmeteo import fetch
    from pyracast.openmeteo.client import open_client

    weather.limits(1, 1)
    first = new_load(weather, plant_without_weather(weather))
    second = new_load(weather, plant_without_weather(weather, name="Second plant", longitude=36))
    next_month = datetime(2027, 1, 1, tzinfo=UTC)
    weather.clock.now = next_month - timedelta(seconds=61)

    def open_at_midnight(transport: httpx.BaseTransport | None, **hooks: Any) -> httpx.Client:
        client = open_client(transport or httpx.MockTransport(weather.transport), **hooks)
        weather.clock.now = next_month
        return client

    with monkeypatch.context() as rollover:
        rollover.setattr(fetch, "open_client", open_at_midnight)
        weather.slice(first.pk)
    assert not weather.requests
    assert (allowance_used(next_month - SECOND), allowance_used(next_month)) == (0, 0)
    weather.slice(second.pk)
    assert len(weather.requests) == 1
    assert (allowance_used(next_month - SECOND), allowance_used(next_month)) == (0, 1)


@pytest.mark.parametrize("statement", ["SELECT", "UPDATE"], ids=["lock-allowance", "charge-call"])
@pytest.mark.parametrize("boundary", ["guard", "new-month", "full-new-month"])
def test_history_admission_rechecks_the_month_while_spending(
    weather: WeatherScenario, statement: str, boundary: str
) -> None:
    weather.limits(1, 1)
    load = new_load(weather, plant_without_weather(weather))
    next_month = datetime(2027, 1, 1, tzinfo=UTC)
    before_guard = next_month - 61 * SECOND
    weather.clock.now = before_guard
    allowances = history_usage()
    if boundary == "full-new-month":
        seed_calls(month=next_month.date(), calls=1)

    def advance_during_admission(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        result = execute(sql, params, many, context)
        if (
            weather.clock.now == before_guard
            and sql.startswith(statement)
            and (
                WeatherService._meta.db_table
                if statement == "SELECT"
                else allowances.model._meta.db_table
            )
            in sql
            and (statement == "UPDATE" or "FOR UPDATE" in sql)
        ):
            weather.clock.advance(SECOND if boundary == "guard" else 61 * SECOND)
        return result

    (message,) = weather.publish()
    assert (message.actor_name, tuple(message.args), message.kwargs) == (
        "deliver_weather_feed",
        (load.pk,),
        {},
    )
    with database.execute_wrapper(advance_during_admission):
        weather.deliver(load.pk)
    load.refresh_from_db()
    assert allowance_used(before_guard) == 0
    assert allowance_used(next_month) == (0 if boundary == "guard" else 1)
    if boundary == "new-month":
        assert charged(load) == 0
        assert request_key(weather.requests[0][1]).first_hour > GATE_DAY
        assert [at for at, _ in weather.requests] == [next_month]
    else:
        assert (charged(load), load.status) == (0, "active")
        assert weather.requests == []


def test_weather_reservation_observes_a_concurrently_lowered_limit(
    weather: WeatherScenario,
) -> None:
    weather.limits(1, 150)
    load = new_load(weather, plant_without_weather(weather))
    weather.slice(load.pk)
    weather.limits(100, 150)
    weather.reconcile()
    assert len(weather.publish()) == 1
    behind_open_transaction(lambda: weather.limits(1, 150), lambda: weather.deliver(load.pk))
    load.refresh_from_db()
    assert load.entry_limit_reached
    assert (load.status, charged(load), allowance_used(AS_OF), len(weather.requests)) == (
        "active",
        1,
        1,
        1,
    )


@pytest.mark.parametrize(
    ("kind", "first_hour", "duration"),
    [
        pytest.param("fixed_48h", midnight(date(2026, 4, 3)), DAY, id="retired-fixed-lead"),
        pytest.param("single_run", GATE_DAY - 6 * HOUR, 3 * DAY, id="unsupported-icon-cycle"),
        pytest.param("single_run", GATE_DAY, DAY, id="short-named-window"),
        pytest.param("single_run", GATE_DAY + DAY, 3 * DAY, id="after-horizon"),
    ],
)
def test_weather_reservation_skips_keys_outside_the_purchase_inventory(
    weather: WeatherScenario, kind: Kind, first_hour: datetime, duration: timedelta
) -> None:
    from pyracast.method_forecasts.weather_history_reservations import (
        ReservationDecision,
        reserve_weather_call,
    )

    load = new_load(weather, plant_without_weather(weather))
    token = uuid4()
    WeatherFeed.objects.filter(pk=load.pk).update(
        status="collecting", lease_token=token, lease_expires_at=AS_OF + 300 * SECOND
    )
    item = HistoryItem(
        Model.ICON_GLOBAL,
        kind,
        first_hour if kind == "single_run" else None,
        HourWindow(first_hour, first_hour + duration),
    )

    assert reserve_weather_call(load.pk, token, item, now=lambda: AS_OF) is ReservationDecision.SKIP
    load.refresh_from_db()
    assert charged(load) == 0
    assert allowance_used(AS_OF) == 0
    assert not history_usage().exists()
    assert weather.requests == []


def test_weather_dispatchers_share_one_first_month_reservation(weather: WeatherScenario) -> None:
    weather.limits(1, 1)
    first = new_load(weather, plant_without_weather(weather, name="First month plant"))
    other = new_load(
        weather, plant_without_weather(weather, name="Other month plant", longitude=36)
    )
    _race_weather_publications(weather)
    (message,) = weather.messages()
    assert message.args[0] in {first.pk, other.pk}
    weather.deliver(message.args[0])
    _settle_caps(weather)
    assert [row.calls for row in history_usage()] == [1]
    assert len(weather.requests) == 1


@pytest.mark.parametrize(
    ("admission_time", "monthly_limit", "starting_calls", "prior_month_full", "second_delay"),
    [
        pytest.param(AS_OF, 150, (0, 0), False, 0, id="first-reservation"),
        pytest.param(AS_OF, 150, (74, 75), False, 0, id="last-reservation"),
        pytest.param(datetime(2027, 1, 1, tzinfo=UTC), 1, (0, 0), True, 0, id="new-month"),
        pytest.param(
            datetime(2026, 12, 31, 23, 58, 59, tzinfo=UTC), 1, (0, 0), False, 61, id="both-months"
        ),
    ],
)
def test_weather_reservation_serializes_distinct_plant_leases_in_one_utc_month(
    weather: WeatherScenario,
    admission_time: datetime,
    monthly_limit: int,
    starting_calls: tuple[int, int],
    prior_month_full: bool,
    second_delay: int,
) -> None:
    weather.limits(min(100, monthly_limit), monthly_limit)
    first = new_load(weather, plant_without_weather(weather, name="West plant"))
    second = new_load(weather, plant_without_weather(weather, name="East plant", longitude=36))
    allowances = history_usage()
    if prior_month_full:
        seed_calls(month=(admission_time - SECOND).date().replace(day=1), calls=monthly_limit)
    if used := sum(starting_calls):
        seed_calls(month=admission_time.date().replace(day=1), calls=used)
    leases = [(first.pk, uuid4()), (second.pk, uuid4())]
    for (identifier, token), calls in zip(leases, starting_calls, strict=True):
        WeatherPointSpend.objects.filter(
            **point_fields(WeatherFeed.objects.get(pk=identifier))
        ).update(entry_calls=calls)
        history_rows("WeatherFeed").filter(pk=identifier).update(
            status="collecting",
            lease_token=token,
            lease_expires_at=admission_time + 300 * SECOND,
            attempts=1,
        )
    name = "pyracast.method_forecasts.weather_history_reservations"
    assert util.find_spec(name) is not None, "Reserve weather spending in a database transaction."
    reserve_weather_call = import_module(name).reserve_weather_call
    item = HistoryItem(
        Model.ICON_GLOBAL, "single_run", GATE_DAY, HourWindow(GATE_DAY, GATE_DAY + 3 * DAY)
    )
    rendezvous = Barrier(2, timeout=10)

    def reserve(identifier: int, token: UUID, at: datetime) -> None:
        try:
            rendezvous.wait()
            reserve_weather_call(identifier, token, item, now=lambda: at)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        times = (admission_time, admission_time + second_delay * SECOND)
        contenders = [
            pool.submit(reserve, *lease, at) for lease, at in zip(leases, times, strict=True)
        ]
        for contender in contenders:
            contender.result(timeout=20)
    first.refresh_from_db()
    second.refresh_from_db()
    if second_delay:
        assert (charged(first), charged(second)) == (1, 1)
        assert list(allowances.order_by("utc_date").values_list("utc_date", "calls")) == [
            (at.date(), 1) for at in times
        ]
        assert weather.requests == []
        return
    assert allowances.dates("utc_date", "month").count() == (2 if prior_month_full else 1)
    if prior_month_full:
        assert allowance_used(admission_time - SECOND) == monthly_limit
    assert (
        charged(first) + charged(second)
        == allowance_used(admission_time)
        == min(monthly_limit, used + 2)
    )
    if monthly_limit - used == 1:
        west, east = starting_calls
        assert (charged(first), charged(second)) in {(west + 1, east), (west, east + 1)}
        assert sum(feed.pending_attempt_token is None for feed in (first, second)) == 1
    else:
        assert (charged(first), charged(second)) == (1, 1)
    assert weather.requests == []


@pytest.mark.parametrize(
    ("change", "decision"),
    [
        ("missing-load", "LOST"),
        ("concurrent-delete", "LOST"),
        ("different-lease", "LOST"),
        ("retired-scope", "LOST"),
        ("provider-hold", "PAUSE"),
        ("recheck-not-due", "SKIP"),
    ],
)
def test_weather_reservation_requires_a_current_lease_scope_and_purchase(
    weather: WeatherScenario, change: str, decision: str
) -> None:
    plant = plant_without_weather(weather)
    load = new_load(weather, plant)
    item = HistoryItem(
        Model.ICON_GLOBAL, "single_run", GATE_DAY, HourWindow(GATE_DAY, GATE_DAY + 3 * DAY)
    )
    token = uuid4()
    load_id = load.pk
    rows = weather.feeds(plant)
    rows.update(status="collecting", lease_token=token, lease_expires_at=AS_OF + 300 * SECOND)
    if change == "missing-load":
        rows.delete()
    elif change == "different-lease":
        token = uuid4()
    elif change == "retired-scope":
        rows.update(contract_sha256="e" * 64)
    elif change == "provider-hold":
        deny_access(AS_OF)
    elif change == "recheck-not-due":
        observe_missing_run(plant, WeatherKey(item.model, item.window.start), AS_OF - DAY)

    def reserve() -> ReservationDecision | ReservedCall | BusyItem:
        return reserve_weather_call(load_id, token, item, now=lambda: AS_OF)

    if change == "concurrent-delete":
        _, result = behind_open_transaction(rows.delete, reserve)
    else:
        result = reserve()
    assert result is ReservationDecision[decision]
    if change == "retired-scope":
        assert not rows.exists()
        assert charged(load) == 0
    assert allowance_used(AS_OF) == sum(charged(feed) for feed in rows) == 0
    assert weather.requests == []


def test_a_stored_history_limit_cannot_spend_the_operational_reserve(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.hosted_weather import models

    assert models.monthly_history_limit(5_000_000) == models.HISTORY_MAX_MONTHLY_CALLS == 1_000_000
    weather.limits(2, 2)
    load = new_load(weather, plant_without_weather(weather))
    assert (
        models.HISTORY_MAX_MONTHLY_CALLS
        <= models.SUBSCRIPTION_MONTHLY_CALLS - models.OPERATIONS_RESERVE
    )
    assert models.OPERATIONS_RESERVE == models.SUBSCRIPTION_MONTHLY_CALLS // 5
    monkeypatch.setattr(models, "HISTORY_MAX_MONTHLY_CALLS", 1)
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, charged(load), allowance_used(AS_OF), len(weather.requests)) == (
        "active",
        1,
        1,
        1,
    )
    assert weather.publish() == []


def test_a_full_history_allowance_leaves_the_morning_forecast_requests_open(
    weather: WeatherScenario,
) -> None:
    plant = _caught_up(weather)
    _prepare_next_day(weather, plant)
    morning = GATE_DAY + DAY + 5 * HOUR + timedelta(minutes=40)
    weather.limits(1, 1)
    seed_calls(month=morning.date().replace(day=1), calls=1)
    outcomes = _morning_check(weather, plant, morning)
    assert len(weather.requests) == 4
    assert all(outcomes[request_key(request)] == "complete" for _, request in weather.requests)
    assert allowance_used(morning) == 1


@pytest.mark.parametrize("opened_during_morning", [False, True])
def test_forward_collection_preserves_the_morning_request_sequence(
    weather: WeatherScenario,
    opened_during_morning: bool,
) -> None:
    from django.core.management import call_command

    from tests.support.api import verified_admin

    tomorrow = GATE_DAY + DAY
    gate = tomorrow + timedelta(hours=5, minutes=40)

    def morning(with_feed: bool) -> list[WeatherKey]:
        weather.clock.now = tomorrow + 3 * HOUR if opened_during_morning else AS_OF
        weather.requests.clear()
        plant = _caught_up(weather)
        if not with_feed:
            weather.feeds(plant).delete()
        else:
            weather.reconcile()
            assert weather.publish() == []
            for offset in (300, 330) if opened_during_morning else (30, 120, 300, 330):
                published = tomorrow + timedelta(minutes=offset)
                for at in (published - SECOND, published):
                    weather.clock.now = at
                    weather.reconcile()
                    assert weather.publish() == []
                    assert allowance_used(AS_OF) == 0
        _prepare_next_day(weather, plant)
        outcomes = _morning_check(weather, plant, gate)
        requested = [request_key(request) for _, request in weather.requests]
        assert len(requested) == (4 if with_feed else 0)
        assert all(outcomes[key] == "complete" for key in requested)
        assert allowance_used(AS_OF) == 0
        if with_feed:
            aifs = WeatherKey(Model.ECMWF_AIFS025_SINGLE, tomorrow)
            ifs = WeatherKey(Model.ECMWF_IFS025, tomorrow)
            weather.clock.now = tomorrow + timedelta(hours=6, minutes=30)
            quote = quote_history(plant, weather.clock.now)
            assert quote_has(quote, aifs)
            assert not quote_has(quote, ifs)
            deadline = tomorrow + timedelta(hours=9, minutes=25)
            for at in (
                weather.clock.now,
                tomorrow + 8 * HOUR - SECOND,
                tomorrow + 8 * HOUR,
                deadline - SECOND,
            ):
                weather.clock.now = at
                weather.reconcile()
                assert weather.publish() == []
                assert allowance_used(AS_OF) == 0
            weather.clock.now = deadline
            assert dispatch_slice(weather) == weather.feeds(plant).get().pk
            assert allowance_used(AS_OF) == 2
            assert [request_key(r) for _, r in weather.requests] == [*requested, ifs, aifs]
        return requested

    assert morning(False) == []
    call_command("flush", interactive=False, verbosity=0)
    seed_services()
    WeatherService.objects.get(mode="paid")
    history_rows("WeatherHistorySettings").get_or_create()
    weather.client, weather.admin = verified_admin()
    assert len(morning(True)) == 4


@pytest.mark.parametrize("another_plant_fills_a_gap", [False, True])
def test_history_after_the_morning_buys_only_remaining_weather_keys(
    weather: WeatherScenario, another_plant_fills_a_gap: bool
) -> None:
    plant = _caught_up(weather)
    after_midnight = GATE_DAY + DAY
    _prepare_next_day(weather, plant)
    morning = after_midnight + 5 * HOUR + timedelta(minutes=40)
    outcomes = _morning_check(weather, plant, morning)
    gate_keys = {
        WeatherKey(Model.ICON_GLOBAL, after_midnight),
        WeatherKey(Model.GFS_GLOBAL, after_midnight),
        WeatherKey(Model.ECMWF_AIFS025_SINGLE, GATE_DAY + 18 * HOUR),
        WeatherKey(Model.ECMWF_IFS025, GATE_DAY + 18 * HOUR),
    }
    assert len(weather.requests) == 4
    assert {request_key(request) for _, request in weather.requests} == gate_keys
    assert all(outcomes[key] == "complete" for key in gate_keys)
    assert allowance_used(AS_OF) == 0
    weather.clock.now = after_midnight + 8 * HOUR
    load = new_load(weather, plant)
    assert delivery_items(load, weather.clock.now) == ()
    weather.clock.now = after_midnight + timedelta(hours=9, minutes=25)
    assert len(delivery_items(load, weather.clock.now)) == 2
    aifs = WeatherKey(Model.ECMWF_AIFS025_SINGLE, after_midnight)
    ifs = WeatherKey(Model.ECMWF_IFS025, after_midnight)
    (message,) = weather.publish()
    assert tuple(message.args) == (load.pk,)
    if another_plant_fills_a_gap:
        neighbor = weather.plant("Plant on the same point")
        committed_elsewhere(lambda: seed_held(neighbor, {ifs}, fetched_at=weather.clock.now))
    weather.deliver(load.pk)
    load.refresh_from_db()
    history_requests = [request_key(request) for _, request in weather.requests[4:]]
    assert history_requests == ([aifs] if another_plant_fills_a_gap else [ifs, aifs])
    assert load.status == "active"
    assert load.entry_complete_at is not None
    assert charged(load) == 0
    assert allowance_used(AS_OF) == len(history_requests)
    if not another_plant_fills_a_gap:
        plain = re.sub(r"\s+", " ", strip_tags(weather.page(plant)))
        assert "40 of 40 records ready" in plain
        assert "Calls in previous load" not in plain


def test_history_yields_when_a_morning_becomes_due_during_http(
    weather: WeatherScenario,
) -> None:
    plant = plant_without_weather(weather)
    load = new_load(weather, plant)

    sent: list[datetime] = []

    def release_live_work(request: httpx.Request) -> httpx.Response:
        if not sent:
            committed_elsewhere(lambda: pending_slot(plant, weather.clock.now))
        sent.append(weather.clock.now)
        return weather_answer(request)

    weather.answer = release_live_work
    weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, load.failures, charged(load)) == ("active", 0, len(sent))
    assert sent[-1] - sent[0] < QUIET_KEPT


def test_a_morning_that_opens_while_the_account_is_locked_stops_the_request_unsent(
    weather: WeatherScenario,
) -> None:
    plant = plant_without_weather(weather)
    load = new_load(weather, plant)
    opened = False

    def open_a_morning_while_count_is_locked(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        nonlocal opened
        result = execute(sql, params, many, context)
        if not opened and "hosted_weather_weatherservice" in sql and "FOR UPDATE" in sql:
            opened = True
            committed_elsewhere(lambda: pending_slot(plant, AS_OF))
            weather.clock.advance(QUIET_KEPT)
        return result

    [message] = weather.publish_weather()
    with database.execute_wrapper(open_a_morning_while_count_is_locked):
        weather.deliver(message.args[0])

    assert opened
    assert weather.requests == []
    assert allowance_used(AS_OF) == charged(load) == 0
    assert WeatherPurchaseAttempt.objects.get().status == "cancelled_unsent"


@pytest.mark.parametrize("stage", ["before-claim", "after-claim", "after-reservation"])
def test_weather_worker_observes_the_morning_boundary_after_a_slow_database_step(
    weather: WeatherScenario, stage: str
) -> None:
    from pyracast.method_forecasts import weather_history_delivery as delivery

    weather.clock.now = AS_OF.replace(hour=5, minute=24, second=59)
    load = new_load(weather, plant_without_weather(weather))
    assert len(weather.publish()) == 1
    weather.clock.now = AS_OF.replace(hour=5, minute=29, second=59)

    def enter_morning_after(operation: Callable[..., Any]) -> Callable[..., Any]:
        def perform(*args: Any, **kwargs: Any) -> Any:
            result = operation(*args, **kwargs)
            weather.clock.advance(SECOND)
            return result

        return perform

    step = {
        "before-claim": "lock_admission",
        "after-claim": "delivery_items",
        "after-reservation": "reserve_weather_call",
    }[stage]
    weather.monkeypatch.setattr(delivery, step, enter_morning_after(getattr(delivery, step)))
    weather.deliver(load.pk)
    load.refresh_from_db()
    assert load.status == "active"
    assert load.dispatched_at is None
    assert charged(load) == allowance_used(AS_OF) == 0
    assert weather.requests == []


def test_weather_delivery_yields_on_the_morning_boundary(weather: WeatherScenario) -> None:
    load = new_load(weather, plant_without_weather(weather))
    weather.clock.now = AS_OF.replace(hour=5, minute=24, second=59) + DAY
    (message,) = weather.publish()
    assert tuple(message.args) == (load.pk,)
    weather.clock.now = AS_OF.replace(hour=5, minute=29, second=50) + DAY

    def slow_answer(request: httpx.Request) -> httpx.Response:
        weather.clock.advance(timedelta(seconds=10))
        return weather_answer(request)

    weather.answer = slow_answer
    weather.deliver(load.pk)
    assert len(weather.requests) <= 1
    assert all(
        started < AS_OF.replace(hour=5, minute=30, second=0) + DAY
        for started, _ in weather.requests
    )
    load.refresh_from_db()
    assert (load.status, load.failures, charged(load)) == ("active", 0, len(weather.requests))

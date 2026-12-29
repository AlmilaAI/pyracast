from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

import httpx
import pytest
from django.db import connection as database
from django.db import transaction

from pyracast.accounts.authorization import Platform
from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunRecheck,
    WeatherFeed,
    WeatherService,
)
from pyracast.metering.models import (
    EpiasConnection,
)
from pyracast.method_forecasts import (
    retrospective_throttle,
)
from pyracast.method_forecasts.weather_history_spending import allowance_used
from pyracast.openmeteo.series import Model
from pyracast.orchestration.background import BackgroundRefill
from pyracast.orchestration.dispatcher import _background_actors
from pyracast.plants.models import (
    Plant,
)
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.operations import correct_location
from pyracast.trash import RETENTION, purge_expired, restore_region, trash_region
from tests.support.concurrency import behind_open_transaction, committed_elsewhere
from tests.support.weather_accounts import (
    refused,
)
from tests.support.weather_loads import (
    AS_OF,
    DAY,
    ENTRY_START,
    EVENING_MODELS,
    GATE_DAY,
    HOUR,
    MIDNIGHT_MODELS,
    REFUSED_RUN,
    SECOND,
    TODAY,
    InterruptedDeliveryError,
    WeatherKey,
    WeatherScenario,
    charged,
    complete_horizon,
    midnight,
    missing_keys,
    new_load,
    plant_member,
    plant_without_weather,
    quote_history,
    request_key,
    seed_held,
    store_answer,
    weather_answer,
)
from tests.support.weather_loads import (
    weather as weather,
)

pytestmark = pytest.mark.django_db(transaction=True)

RECENT_START = TODAY - 30 * DAY


def test_weather_delivery_buys_recent_keys_first(
    weather: WeatherScenario,
) -> None:
    plant = plant_without_weather(weather)
    load = new_load(weather, plant)
    for _ in range(10):
        before = len(weather.requests)
        weather.slice(load.pk)
        assert len(weather.requests) - before == 20
    first_twenty = [request_key(request) for _, request in weather.requests[:20]]
    expected = [
        WeatherKey(model, GATE_DAY - offset * DAY + hour * HOUR)
        for offset, hour, models in (
            (0, 0, MIDNIGHT_MODELS),
            (1, 18, EVENING_MODELS),
            (1, 0, MIDNIGHT_MODELS),
            (2, 18, EVENING_MODELS),
            (2, 0, MIDNIGHT_MODELS),
            (3, 18, EVENING_MODELS),
            (3, 0, MIDNIGHT_MODELS[:2]),
        )
        for model in models
    ]
    assert first_twenty == expected
    recent = complete_horizon(RECENT_START)
    assert len(recent) == 196
    observed = [request_key(request) for _, request in weather.requests]
    assert set(observed[:196]) == recent
    assert recent.isdisjoint(observed[196:])
    assert all(request.method == "GET" for _, request in weather.requests)
    load.refresh_from_db()
    assert (charged(load), allowance_used(AS_OF)) == (200, 200)


@pytest.mark.parametrize(("paid", "pause"), [(True, timedelta()), (False, SECOND)])
def test_only_the_free_host_is_asked_with_a_pause(
    weather: WeatherScenario, paid: bool, pause: timedelta
) -> None:
    missing = {
        WeatherKey(Model.ICON_GLOBAL, midnight(date(2026, 4, 1 + day)), "fixed_24h")
        for day in range(3)
    }
    load = new_load(weather, missing_keys(weather, missing, first=date(2026, 4, 1)))
    WeatherService.objects.filter(mode="paid").update(in_use=paid)

    weather.slice(load.pk)

    assert {request_key(request) for _, request in weather.requests} == missing
    assert {request.url.host.startswith("customer-") for _, request in weather.requests} == {paid}
    assert [at for at, _ in weather.requests] == [AS_OF + index * pause for index in range(3)]


def test_live_work_is_never_looked_for_inside_a_transaction(weather: WeatherScenario) -> None:
    """The weather account's row and the publishing lock wait for nothing that reads much."""
    load = new_load(weather, plant_without_weather(weather))
    asked = 0

    def outside(*_: object, **__: object) -> bool:
        nonlocal asked
        asked += 1
        assert not database.in_atomic_block
        weather.clock.advance(retrospective_throttle.QUIET_KEPT)
        return False

    weather.monkeypatch.setattr(retrospective_throttle, "live_work_open", outside)
    BackgroundRefill(_background_actors(weather.actors))()
    (message,) = weather.messages()
    assert (message.args, asked) == ((load.pk,), 1)
    weather.deliver(load.pk)

    # Once at the claim, then before the reservation and before the sending of each request.
    assert weather.requests
    assert asked > 1 + 2 * len(weather.requests)


@pytest.mark.parametrize("boundary", ["remaining-lease", "latest-start"])
def test_weather_delivery_checks_time_again_after_claim(
    weather: WeatherScenario, boundary: str
) -> None:
    load = new_load(weather, plant_without_weather(weather))

    def advance_after_claim(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        result = execute(sql, params, many, context)
        if (
            sql.startswith("UPDATE")
            and load._meta.db_table in sql
            and params
            and "collecting" in params
        ):
            if boundary == "remaining-lease":
                weather.clock.now += timedelta(seconds=245)
            else:
                weather.clock.seconds += 100
        return result

    with database.execute_wrapper(advance_after_claim):
        weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, charged(load), load.failures) == ("active", 0, 0)
    assert weather.requests == []


def test_expired_weather_worker_stores_the_answer_and_cannot_start_again(
    weather: WeatherScenario,
) -> None:
    load = new_load(weather, plant_without_weather(weather))

    def lose_lease(request: httpx.Request) -> httpx.Response:
        weather.clock.advance(timedelta(seconds=301))
        return weather_answer(request)

    weather.answer = lose_lease
    weather.slice(load.pk)
    assert len(weather.requests) == 1
    assert HostedRun.objects.count() == 1
    load.refresh_from_db()
    assert (charged(load), load.failures, allowance_used(AS_OF)) == (1, 0, 1)


def test_trash_and_restore_during_http_preserve_the_same_weather_feed(
    weather: WeatherScenario,
) -> None:
    ready = WeatherKey(Model.ICON_GLOBAL, GATE_DAY)
    still_missing = WeatherKey(Model.GFS_GLOBAL, GATE_DAY)
    plant = missing_keys(weather, {ready, still_missing})
    load = new_load(weather, plant)
    access = plant_member(plant)
    tenant_id, region_id = plant.region.tenant_id, plant.region_id
    weather.limits(1, 10000)
    weather.slice(load.pk)
    assert len(weather.requests) == 1
    weather.limits(2500, 10000)

    weather.reconcile()
    restored_page = ""

    def trash_and_restore(request: httpx.Request) -> httpx.Response:
        nonlocal restored_page

        def trash_committed() -> str:
            trash_region(access, tenant_id, region_id)
            return str(weather.feeds(plant).get().status)

        assert committed_elsewhere(trash_committed) == "collecting"
        assert (
            committed_elsewhere(lambda: restore_region(access, tenant_id, region_id).deleted_at)
            is None
        )
        weather.reconcile()
        assert not weather.feeds(plant).filter(status="active").exists()
        assert not EpiasConnection.objects.get(plant=plant).enabled
        restored_page = weather.page(plant)
        weather.connect(plant, measured=False)
        weather.reconcile()
        assert not weather.feeds(plant).filter(status="active").exists()
        assert weather.publish() == []
        return weather_answer(request)

    weather.answer = trash_and_restore
    weather.slice(load.pk)
    assert "Waiting for production data" in restored_page
    load.refresh_from_db()
    assert (load.status, charged(load), allowance_used(AS_OF), len(weather.requests)) == (
        "active",
        2,
        2,
        2,
    )
    assert HostedRun.objects.filter(model=ready.model, first_hour=ready.first_hour).exists()
    assert HostedRun.objects.filter(
        model=still_missing.model, first_hour=still_missing.first_hour
    ).exists()
    weather.reconcile()
    assert weather.feeds(plant).count() == 1
    assert weather.publish_weather() == []
    assert [request_key(request) for _, request in weather.requests] == [ready, still_missing]


@pytest.mark.parametrize(
    "change", ["moved-cell", "new-revision", "suspended", "source-disconnected"]
)
def test_weather_stays_at_its_original_point_after_a_plant_change(
    weather: WeatherScenario, change: str
) -> None:
    from tests.support.metering import disconnect

    plant = plant_without_weather(weather)
    load = new_load(weather, plant)

    def invalidate(request: httpx.Request) -> httpx.Response:
        def update_scope() -> None:
            if change == "source-disconnected":
                assert disconnect(plant, weather.admin)
            elif change == "suspended":
                Region.objects.filter(pk=plant.region_id).update(status=RegionStatus.SUSPENDED)
            else:
                longitude = 36 if change == "moved-cell" else 35.001
                correct_location(
                    Platform(weather.admin),
                    plant.region_id,
                    expected_revision=plant.region.revision,
                    latitude=39,
                    longitude=longitude,
                    reason="Correct the recorded location",
                )

        if len(weather.requests) == 1:
            committed_elsewhere(update_scope)
        assert float(request.url.params["longitude"]) == 35
        return weather_answer(request)

    weather.answer = invalidate
    weather.slice(load.pk)
    weather.reconcile()
    load.refresh_from_db()
    assert (load.status, charged(load), allowance_used(AS_OF), len(weather.requests)) == (
        "active",
        20,
        20,
        20,
    )


def test_pinned_weather_continues_after_the_horizon_and_purge_preserves_shared_evidence(
    weather: WeatherScenario,
) -> None:

    key = WeatherKey(Model.ICON_GLOBAL, GATE_DAY)
    plant = missing_keys(weather, {key})
    load = new_load(weather, plant)
    weather.clock.advance(2 * HOUR)
    weather.reconcile()
    weather.slice(load.pk)
    load.refresh_from_db()
    assert load.entry_complete_at is not None
    assert (load.status, load.opened_at.replace(second=0), charged(load)) == (
        "active",
        AS_OF.replace(second=0),
        1,
    )
    keeper = weather.plant("Other tenant on the same cell", first=ENTRY_START)
    weather.connect(keeper)
    observation = HostedRunRecheck.objects.create(
        contract_sha256=contract_sha256("paid", Model.GFS_GLOBAL, "single_run"),
        latitude=39,
        longitude=35,
        mode="paid",
        model=Model.GFS_GLOBAL,
        kind="single_run",
        first_hour=GATE_DAY,
        recorded_at=weather.clock.now,
    )
    assert quote_history(keeper, weather.clock.now).planned == 0
    tenant_id, region_id = plant.region.tenant_id, plant.region_id
    identity = weather.feeds(plant).get()
    assert identity is not None
    trash_region(plant_member(plant), tenant_id, region_id)
    weather.clock.advance(RETENTION + SECOND)
    for _ in range(5):
        purge_expired(weather.clock.now)
        if not Plant.objects.filter(pk=plant.pk).exists():
            break
    assert not Plant.objects.filter(pk=plant.pk).exists()
    assert weather.feeds(plant).get() == load
    assert Plant.objects.active().filter(pk=keeper.pk).exists()
    assert HostedRun.objects.filter(
        model=key.model, first_hour=key.first_hour, mode="paid"
    ).exists()
    assert HostedRunRecheck.objects.filter(pk=observation.pk).exists()
    assert allowance_used(AS_OF) == 1
    with transaction.atomic():
        assert weather.feeds(keeper).select_for_update().get() == identity
    weather.deliver(load.pk)
    assert len(weather.requests) == 21


@pytest.mark.parametrize("status", [400, 401, 429, 501, 503])
def test_expired_weather_lease_only_applies_shared_feedback(
    weather: WeatherScenario, status: int
) -> None:
    load = new_load(weather, plant_without_weather(weather))

    def late_error(request: httpx.Request) -> httpx.Response:
        weather.clock.advance(301 * SECOND)
        return httpx.Response(status, json=REFUSED_RUN)

    weather.answer = late_error
    weather.slice(load.pk)
    load.refresh_from_db()
    hold = WeatherService.objects.filter(mode="paid").get()
    assert (load.status, load.failures, load.stop_reason, charged(load)) == ("collecting", 0, "", 1)
    assert refused() == (status in (401, 403))
    assert hold.rate_limited_until == (weather.clock.now + 900 * SECOND if status == 429 else None)
    assert not HostedRunRecheck.objects.filter(due_at__isnull=False).exists()
    assert allowance_used(AS_OF) == len(weather.requests) == 1


@pytest.mark.parametrize("status", [403, 429])
def test_expiry_while_locking_the_provider_hold_preserves_feedback(
    weather: WeatherScenario, status: int
) -> None:
    load = new_load(weather, plant_without_weather(weather))
    weather.answer = lambda _: httpx.Response(status)
    table = WeatherService._meta.db_table

    def expire_during_hold_lock(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        result = execute(sql, params, many, context)
        if weather.requests and table in sql and "FOR UPDATE" in sql:
            weather.clock.advance(301 * SECOND)
        return result

    with database.execute_wrapper(expire_during_hold_lock):
        weather.slice(load.pk)
    load.refresh_from_db()
    hold = WeatherService.objects.filter(mode="paid").get()
    assert refused() == (status in (401, 403))
    assert hold.rate_limited_until == (weather.clock.now + 900 * SECOND if status == 429 else None)
    assert (load.status, charged(load), load.failures) == ("collecting", 1, 0)


@pytest.mark.parametrize("arrival", ["before-claim", "during-first-request", "same-request"])
def test_another_acquisition_can_fill_missing_weather_while_history_is_queued_or_running(
    weather: WeatherScenario, arrival: str
) -> None:
    from pyracast.method_forecasts.weather_history_progress import weather_history_progress

    first = WeatherKey(Model.ICON_GLOBAL, GATE_DAY)
    second = WeatherKey(Model.GFS_GLOBAL, GATE_DAY)
    plant = missing_keys(weather, {first, second}, first=TODAY - 4 * DAY)
    load = new_load(weather, plant)
    if arrival == "before-claim":
        seed_held(plant, {first, second})
        progress = weather_history_progress(plant, weather.clock.now)
        assert progress.state == "ready"
        assert weather.feeds(plant).get().pk == load.pk
    else:

        def another_acquisition(request: httpx.Request) -> httpx.Response:
            if len(weather.requests) == 1:
                committed_elsewhere(
                    lambda: (
                        seed_held(plant, {second})
                        if arrival == "during-first-request"
                        else store_answer(request, weather.clock.now)
                    )
                )
            return weather_answer(request)

        weather.answer = another_acquisition
    weather.slice(load.pk)
    sent = [request_key(request) for _, request in weather.requests]
    assert (
        sent
        == {"before-claim": [], "during-first-request": [first], "same-request": [first, second]}[
            arrival
        ]
    )
    load.refresh_from_db()
    assert load.entry_complete_at is not None
    assert (load.status, charged(load), allowance_used(AS_OF)) == ("active", len(sent), len(sent))
    assert HostedRun.objects.filter(model=first.model, first_hour=first.first_hour).count() == 1


@pytest.mark.usefixtures("paid_road_only")
@pytest.mark.parametrize("change", ["pause", "suspend", "delete"])
def test_delayed_weather_message_observes_the_committed_load_state(
    weather: WeatherScenario, change: str
) -> None:
    plant = plant_without_weather(weather)
    load = new_load(weather, plant)
    assert [tuple(message.args) for message in weather.publish()] == [(load.pk,)]
    if change == "pause":
        WeatherService.objects.filter(mode="paid").update(rate_limited_until=AS_OF + HOUR)
    elif change == "suspend":
        Region.objects.filter(pk=plant.region_id).update(status=RegionStatus.SUSPENDED)
    else:
        load_id = load.pk
        behind_open_transaction(load.delete, lambda: weather.deliver(load_id))
    if change != "delete":
        weather.deliver(load.pk)
        load.refresh_from_db()
        assert load.status == "active"
        assert load.dispatched_at is None
    assert allowance_used(AS_OF) == len(weather.requests) == (20 if change == "suspend" else 0)


def test_history_keeps_its_first_completion_time(weather: WeatherScenario) -> None:
    plant = missing_keys(weather, set())
    feed = new_load(weather, plant)
    weather.clock.advance(HOUR)
    weather.reconcile()
    feed.refresh_from_db()
    assert (feed.status, feed.entry_complete_at, charged(feed)) == ("active", AS_OF, 0)


def test_removing_a_weather_load_keeps_the_platform_response(
    weather: WeatherScenario,
) -> None:
    load = new_load(weather, plant_without_weather(weather))

    def remove_load(request: httpx.Request) -> httpx.Response:
        committed_elsewhere(lambda: WeatherFeed.objects.filter(pk=load.pk).delete())
        return weather_answer(request)

    weather.answer = remove_load
    weather.slice(load.pk)
    assert not WeatherFeed.objects.filter(pk=load.pk).exists()
    assert HostedRun.objects.count() == 1
    assert allowance_used(AS_OF) == len(weather.requests) == 1


def test_a_worker_losing_its_lease_during_storage_keeps_the_acquisition(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.hosted_weather import answers
    from pyracast.hosted_weather.store import insert_run

    key = WeatherKey(Model.ICON_GLOBAL, GATE_DAY)
    plant = missing_keys(weather, {key}, first=TODAY - 3 * DAY)
    load = new_load(weather, plant)

    def slow_store(*args: Any, **kwargs: Any) -> None:
        insert_run(*args, **kwargs)
        weather.clock.advance(301 * SECOND)

    with monkeypatch.context() as slow:
        slow.setattr(answers, "insert_run", slow_store)
        weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, charged(load)) == ("collecting", 1)
    assert HostedRun.objects.filter(
        model=key.model, kind=key.kind, first_hour=key.first_hour
    ).exists()
    assert allowance_used(AS_OF) == 1
    weather.slice(load.pk)
    load.refresh_from_db()
    assert load.entry_complete_at is not None
    assert (load.status, charged(load), len(weather.requests), allowance_used(AS_OF)) == (
        "active",
        1,
        1,
        1,
    )
    assert (
        HostedRun.objects.get(model=key.model, kind=key.kind, first_hour=key.first_hour).version
        == 1
    )


def test_weather_redelivery_keeps_an_acquisition_committed_before_the_worker_stopped(
    weather: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts import weather_history_delivery as delivery

    key = WeatherKey(Model.ICON_GLOBAL, GATE_DAY)
    plant = missing_keys(weather, {key}, first=TODAY - 3 * DAY)
    load = new_load(weather, plant)

    def interrupt_finish(*args: object, **kwargs: object) -> None:
        raise InterruptedDeliveryError

    with monkeypatch.context() as interrupted:
        interrupted.setattr(delivery, "_finish_slice", interrupt_finish)
        with pytest.raises(InterruptedDeliveryError):
            weather.slice(load.pk)
    load.refresh_from_db()
    assert (load.status, charged(load), allowance_used(AS_OF)) == ("collecting", 1, 1)
    acquisition = HostedRun.objects.get(model=key.model, first_hour=key.first_hour)

    assert load.lease_expires_at is not None
    weather.clock.now = load.lease_expires_at
    weather.slice(load.pk)
    load.refresh_from_db()
    assert load.entry_complete_at is not None
    assert (load.status, charged(load), len(weather.requests), allowance_used(AS_OF)) == (
        "active",
        1,
        1,
        1,
    )
    assert HostedRun.objects.get(model=key.model, first_hour=key.first_hour).pk == acquisition.pk

import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, date, datetime
from threading import Event
from typing import Any

import httpx
import pytest
from django.db import connection, connections

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership
from pyracast.background.deadlines import LEASE
from pyracast.hosted_weather.models import HostedRun, WeatherFeed, WeatherService
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.store import store_series
from pyracast.method_forecasts import weather_history_delivery as delivery
from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob, SlotPhase
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.method_forecasts.status import regions_with_weather_key_refusal
from pyracast.method_forecasts.weather_feed_planning import delivery_items
from pyracast.method_forecasts.weather_history_operations import retry_weather_feed
from pyracast.method_forecasts.weather_history_planning import quote_weather_history
from pyracast.method_forecasts.weather_history_progress import (
    weather_history_progress,
)
from pyracast.method_forecasts.weather_history_spending import allowance_used
from pyracast.openmeteo.access import configured_access
from pyracast.openmeteo.fetch import fetch_run
from pyracast.openmeteo.series import HourWindow, Model, Point
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.plants.models import MethodIssue, Plant, PlantMethodFacts
from pyracast.regions.models import Region, RegionStatus
from pyracast.trash import RETENTION, purge_expired, trash_region
from pyracast.update_clock import window_checks
from tests.support.method_issues import fake_version, pending_slot
from tests.support.openmeteo import payload
from tests.support.weather_accounts import confirm_point_fix, deny_access, refused, seed_calls
from tests.support.weather_loads import (
    AS_OF,
    DAY,
    HOUR,
    SECOND,
    TODAY,
    WeatherKey,
    WeatherScenario,
    charged,
    complete_horizon,
    midnight,
    request_key,
    seed_held,
    weather_answer,
    weather_feed,
)
from tests.support.weather_loads import weather as weather

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("paid_road_only"),
]
RUN = midnight(TODAY)
SLOT = RUN + 5 * HOUR + 40 * 60 * SECOND
GATE = WeatherKey(Model.ICON_GLOBAL, RUN)
OLDER = WeatherKey(Model.ICON_GLOBAL, RUN - 2 * DAY)
FIRST = TODAY - 5 * DAY
NEXT_MONTH = datetime(2027, 1, 1, tzinfo=UTC)


def _plant(weather: WeatherScenario, first: date = FIRST) -> Plant:
    plant = weather.plant(first=first)
    weather.connect(plant)
    PlantMethodFacts.objects.create(
        plant=plant,
        revision=1,
        latitude=39,
        longitude=35,
        altitude_m=1000,
        recorded_at=weather.clock.now,
        history_from=first,
        actor=weather.admin,
        reason="Approved location",
    )
    return plant


def _site(
    weather: WeatherScenario, *missing: WeatherKey, first: date = FIRST, at: datetime = AS_OF
) -> Plant:
    weather.clock.now = min(at, SLOT) - DAY
    plant = _plant(weather, first)
    opened = weather.feeds(plant).get()
    seed_held(
        plant, complete_horizon(opened.entry_first_day) - set(missing), fetched_at=weather.clock.now
    )
    if GATE in missing and at >= RUN:
        # The morning and entry may compete for an already published run.
        weather.feeds(plant).update(
            opened_at=at,
            forward_cursor=at,
            next_work_at=at,
            entry_first_day=TODAY - 365 * DAY,
            entry_until_day=TODAY,
        )
    weather.clock.now = at
    fake_version(weather.monkeypatch)
    return plant


def _load(weather: WeatherScenario, plant: Plant) -> WeatherFeed:
    weather.reconcile()
    return weather.feeds(plant).get()


def _sent(weather: WeatherScenario) -> list[WeatherKey]:
    return [request_key(request) for _, request in weather.requests]


def _partial(request: httpx.Request) -> httpx.Response:
    body = weather_answer(request).json()
    body["hourly"]["direct_normal_irradiance"][13] = None
    return httpx.Response(200, json=body)


def _seed_partial(weather: WeatherScenario, key: WeatherKey, at: datetime) -> None:
    point = Point(39, 35)
    window = HourWindow(key.first_hour, key.first_hour + 3 * DAY)
    series = fetch_run(
        configured_access(),
        key.model,
        point,
        key.first_hour,
        window,
        now=lambda: at,
        transport=httpx.MockTransport(_partial),
    )
    assert (
        store_series(
            HistoryItem(key.model, "single_run", key.first_hour, window),
            series,
            point,
            clock=lambda: at,
        )
        == "stored"
    )


def _gate_rows() -> list[tuple[int, float | None]]:
    return [
        (row.version, row.dni[12])
        for row in HostedRun.objects.filter(model=GATE.model, run_time=RUN).order_by("version")
    ]


def _morning(
    weather: WeatherScenario, plant: Plant, *, wait: Callable[[float], None] = time.sleep
) -> MethodSlotJob:
    job = pending_slot(plant, SLOT)
    if weather.clock.now >= RUN + 6 * HOUR:
        job.phase = SlotPhase.CATCH_UP
        job.save(update_fields=["phase"])
    deliver_method_issue(job.pk, monotonic=weather.clock.monotonic, wait=wait)
    return job


def _checks(job: MethodSlotJob) -> set[tuple[str, int | None, bool]]:
    return {
        (r["outcome"], r["version"], r["requested"])
        for r in MethodCheck.objects.get(job=job).runs
        if r["member"] == GATE.model and r["run"] == RUN.isoformat()
    }


@contextmanager
def _blocked(
    weather: WeatherScenario,
    buy: Callable[[], object],
    answer: Callable[[httpx.Request], httpx.Response] = weather_answer,
) -> Iterator[Callable[[], None]]:
    entered, release = Event(), Event()

    def respond(request: httpx.Request) -> httpx.Response:
        assert not connection.in_atomic_block
        entered.set()
        assert release.wait(10)
        return answer(request)

    def run() -> None:
        try:
            buy()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(1) as pool:
        weather.answer = respond
        task = pool.submit(run)

        def finish() -> None:
            release.set()
            task.result(10)

        try:
            assert entered.wait(10), task.result(0)
            weather.answer = weather_answer
            yield finish
        finally:
            finish()


@pytest.mark.parametrize("race", ["history", "morning", "repair", "hung"])
def test_buyers_share_one_transmission_and_issue_within_budget(
    weather: WeatherScenario, race: str
) -> None:
    at = RUN + 9 * HOUR + 1500 * SECOND if race == "history" else window_checks(SLOT)[-1]
    a = _site(weather, GATE, at=SLOT - DAY)
    weather.clock.now = at
    if race == "repair":
        _seed_partial(weather, GATE, SLOT)
    if race == "history":
        load = _load(weather, a)
    weather.clock.now = SLOT - DAY
    b = _plant(weather)
    # Adjacent checks share one in-flight gate. Consumers of the same check share its view.
    weather.clock.now = at if race == "history" else at - SECOND

    def first() -> None:
        if race == "history":
            weather.deliver(load.pk)
        else:
            _morning(weather, a)

    with _blocked(weather, first) as finish:

        def wait(seconds: float) -> None:
            assert not connection.in_atomic_block
            if race == "hung":
                weather.clock.sleep(seconds)
            else:
                finish()

        weather.clock.now = at
        job = _morning(weather, b, wait=wait)
        assert _sent(weather) == [GATE]
        if race == "hung":
            assert weather.clock.seconds == 40
            assert _checks(job) == {("transient", None, False)}
            assert MethodIssue.objects.filter(plant=b, status="issued").exists()
        else:
            version = 2 if race == "repair" else 1
            assert _checks(job) == {("held", version, False)}
            assert _gate_rows()[-1] == (version, 15)


def _remove(plant: Plant, weather: WeatherScenario, loss: str) -> None:
    if loss == "expire":
        weather.clock.now += LEASE + SECOND
    elif loss == "suspend":
        Region.objects.filter(pk=plant.region_id).update(status=RegionStatus.SUSPENDED)
    else:
        member = Member(Membership.objects.get(tenant_id=plant.region.tenant_id).user)
        trash_region(member, plant.region.tenant_id, plant.region_id)
        if loss == "purge":
            purge_expired(weather.clock.now + RETENTION + SECOND)
            assert not Plant.objects.filter(pk=plant.pk).exists()


@pytest.mark.parametrize("loss", ["expire", "suspend", "bin", "purge"])
@pytest.mark.parametrize("status", [200, 429, 403])
def test_history_evidence_and_feedback_survive_consumer_loss(
    weather: WeatherScenario, loss: str, status: int
) -> None:
    plant = _site(weather, GATE)
    key = GATE
    load = _load(weather, plant)

    def respond(request: httpx.Request, code: int = status) -> httpx.Response:
        return (
            weather_answer(request)
            if code == 200
            else httpx.Response(code, headers={"Retry-After": "7200"})
        )

    fields = (
        "pending_attempt_token",
        "status",
        "failures",
        "no_data_count",
        "next_trial_at",
        "entry_complete_at",
        "stop_reason",
        "next_attempt_at",
    )
    with _blocked(weather, lambda: weather.deliver(load.pk), respond):
        _remove(plant, weather, loss)
        if loss in ("suspend", "bin"):
            weather.reconcile()
        before = list(weather.feeds(plant).values(*fields))
    load.refresh_from_db()
    assert charged(load) == 1
    if loss == "expire":
        assert list(weather.feeds(plant).values(*fields)) == before
    else:
        assert load.status == "active"
        assert load.pending_attempt_token is None
        assert bool(load.entry_complete_at) == (status == 200)
    hold = WeatherService.objects.get(mode="paid")
    if status == 200:
        assert HostedRun.objects.filter(
            first_hour=RUN, model=key.model, longitude=load.longitude
        ).exists()
    elif status == 429:
        assert hold.rate_limited_until == weather.clock.now + 2 * HOUR
    else:
        assert refused()


def test_morning_feedback_survives_the_first_plant(weather: WeatherScenario) -> None:
    a = _site(weather, GATE, at=SLOT - DAY)
    b = _plant(weather)
    weather.clock.now = SLOT
    with _blocked(weather, lambda: _morning(weather, a), lambda _: httpx.Response(403)):
        _remove(a, weather, "purge")
    job = _morning(weather, b)
    assert _sent(weather) == [GATE]
    job.refresh_from_db()
    assert job.key_refused
    rows = list(MethodIssue.objects.filter(plant=b))
    assert rows
    assert all(
        row.inputs["provider_outcomes"]["access"] == "provider_access_denied" for row in rows
    )
    assert list(regions_with_weather_key_refusal(SLOT)) == [b.region_id]


def test_morning_delay_survives_lease_loss(weather: WeatherScenario) -> None:
    a = _site(weather, GATE, at=SLOT - DAY)
    b = _plant(weather)
    weather.clock.now = SLOT
    with _blocked(
        weather,
        lambda: _morning(weather, a),
        lambda _: httpx.Response(429, headers={"Retry-After": "7200"}),
    ):
        _remove(a, weather, "expire")
    assert not MethodIssue.objects.filter(plant=a).exists()
    assert not MethodCheck.objects.filter(job__plant=a).exists()
    job = _morning(weather, b)
    assert _sent(weather) == [GATE]
    job.refresh_from_db()
    assert job.requests_blocked_until == weather.clock.now + 2 * HOUR


class Interrupted(BaseException):
    pass


@pytest.mark.parametrize("stage", ["guard", "crash", "purge"])
def test_unsent_trial_refunds_its_month_and_leaves_repair_due(
    weather: WeatherScenario, stage: str
) -> None:
    plant = _site(weather, GATE)
    _seed_partial(weather, GATE, SLOT)
    load = _load(weather, plant)
    previous = AS_OF - HOUR
    WeatherFeed.objects.filter(pk=load.pk).update(no_data_count=20, next_trial_at=previous)
    weather.clock.now = NEXT_MONTH - 61 * SECOND
    from pyracast.method_forecasts.weather_history_reservations import (
        reserve_weather_call as reserve,
    )

    def interrupt(*args: Any, **kwargs: Any) -> object:
        result = reserve(*args, **kwargs)
        if stage != "guard":
            raise Interrupted
        weather.clock.advance(SECOND)
        return result

    with weather.monkeypatch.context() as patch:
        patch.setattr(delivery, "reserve_weather_call", interrupt)
        if stage == "guard":
            weather.deliver(load.pk)
        else:
            with pytest.raises(Interrupted):
                weather.deliver(load.pk)
    if stage == "purge":
        _remove(plant, weather, "purge")
    weather.clock.now = NEXT_MONTH + LEASE
    weather.reconcile()
    assert _sent(weather) == []
    assert allowance_used(AS_OF) == 0
    load.refresh_from_db()
    assert (charged(load), load.next_trial_at) == (0, previous)
    assert RUN in [item.run_time for item in delivery_items(load, weather.clock.now)]


@pytest.mark.parametrize("answer", ["recorded", "unavailable", "wrong-domain", "wrong-run"])
def test_unverified_refusal_stops_at_the_same_item_until_repair(
    weather: WeatherScenario, answer: str
) -> None:
    plant = _site(weather, OLDER, WeatherKey(Model.GFS_GLOBAL, RUN - 3 * DAY))
    load = _load(weather, plant)
    reason = {
        "recorded": payload("refused")["reason"],
        "unavailable": "Run unavailable",
        "wrong-domain": "The requested model run is not available. "
        "Model: ncep_gfs013, run: 2026-12-08T00:00Z",
        "wrong-run": "The requested model run is not available. "
        "Model: dwd_icon, run: 2026-12-07T00:00Z",
    }[answer]
    weather.answer = lambda _: httpx.Response(400, json={"error": True, "reason": reason})
    for count in (1, 2):
        if count == 2:
            confirm_point_fix(weather.admin)
            retry_weather_feed(
                Platform(weather.admin),
                load.pk,
                expected_generation=load.stop_generation,
                now=weather.clock.now,
            )
        weather.deliver(load.pk)
        assert _sent(weather) == [OLDER] * count
        load.refresh_from_db()
        assert (load.status, load.stop_reason, load.no_data_count) == (
            "stopped",
            "request_refused",
            0,
        )
        assert delivery_health(weather.clock.now).alarms["weather_history_stopped"] == 2
        assert weather.feeds(plant).get().stop_reason == "request_refused"
        progress = weather_history_progress(plant, weather.clock.now)
        assert (progress.state, progress.stop_reason) == ("stopped", "request_refused")
        assert quote_weather_history(plant, weather.clock.now).planned == 2
        weather.reconcile()
        assert not weather.publish()


@pytest.mark.parametrize("case", ["fixed", "young", "repair"])
def test_history_observations_outlive_the_initiating_plant(
    weather: WeatherScenario, case: str
) -> None:
    first = date(2026, 4, 1) if case == "fixed" else FIRST
    key = WeatherKey(Model.ICON_GLOBAL, midnight(first), "fixed_24h") if case == "fixed" else GATE
    a = _site(weather, key, first=first)
    if case == "repair":
        _seed_partial(weather, key, SLOT)
    load = _load(weather, a)
    weather.answer = (
        _partial if case == "repair" else lambda request: weather_answer(request, empty=True)
    )
    if case == "repair":
        assert not delivery_items(load, AS_OF)
        weather.clock.now = RUN + 21 * HOUR
    weather.deliver(load.pk)
    assert _sent(weather) == [key]
    _remove(a, weather, "purge")
    b = _plant(weather, first)
    assert quote_weather_history(b, weather.clock.now + SECOND).planned == 0
    if case != "repair":
        due = AS_OF + 30 * DAY if case == "fixed" else RUN + DAY + 5 * HOUR
        for at, expected in ((due - SECOND, False), (due, True)):
            assert (
                any(
                    item.window.start == key.first_hour
                    and item.model == key.model
                    and item.kind == key.kind
                    for item in quote_weather_history(b, at).keys
                )
                == expected
            )
        weather.clock.now = due
        seed_held(b, complete_horizon(first, due.date()) - complete_horizon(first), fetched_at=due)
        other = _load(weather, b)
        weather.deliver(other.pk)
        other.refresh_from_db()
        assert _sent(weather) == [key, key]
        assert other.no_data_count == 1


@pytest.mark.parametrize("barrier", ["rate", "access", "limit", "monthly"])
def test_fulfilled_work_closes_without_spending(weather: WeatherScenario, barrier: str) -> None:
    plant = _site(weather, OLDER)
    load = _load(weather, plant)
    if barrier == "rate":
        WeatherService.objects.filter(mode="paid").update(rate_limited_until=AS_OF + HOUR)
    elif barrier == "access":
        deny_access(AS_OF)
    else:
        weather.limits(1, 1)
        weather_feed(plant, calls=int(barrier == "limit"))
        if barrier == "monthly":
            seed_calls(month=AS_OF.date().replace(day=1), calls=1)
    weather.reconcile()
    assert not weather.feeds(plant).get().entry_complete_at
    seed_held(plant, {OLDER})
    weather.reconcile()
    load.refresh_from_db()
    assert load.status == "active"
    assert load.entry_complete_at
    assert not weather.requests
    assert allowance_used(AS_OF) == int(barrier == "monthly")


@pytest.mark.parametrize("third", [False, True])
def test_a_late_answer_cannot_displace_the_replacement(
    weather: WeatherScenario, third: bool
) -> None:
    a = _site(weather, GATE, at=SLOT - DAY)
    b, c = _plant(weather), _plant(weather)
    weather.clock.now = SLOT
    with _blocked(weather, lambda: _morning(weather, a), _partial) as first:
        next_check = SLOT + 600 * SECOND
        weather.clock.now = next_check - SECOND
        with _blocked(weather, lambda: _morning(weather, b)) as second:
            first()
            assert _gate_rows() == [(1, None)]
            if third:
                weather.clock.now = next_check
                job = _morning(weather, c, wait=lambda _: second())
                assert _sent(weather) == [GATE, GATE]
                assert _checks(job) == {("held", 2, False)}
    assert _gate_rows() == [(1, None), (2, 15)]


def test_equal_partial_is_confirmed_once_per_morning_check(weather: WeatherScenario) -> None:
    a = _site(weather, GATE, at=SLOT - DAY)
    b = _plant(weather)
    weather.clock.now = SLOT
    _seed_partial(weather, GATE, SLOT)
    weather.clock.now = SLOT + 300 * SECOND
    weather.answer = _partial
    job = _morning(weather, a)
    _morning(weather, b)
    assert _gate_rows() == [(1, None)]
    assert _sent(weather) == [GATE]
    weather.clock.now += 300 * SECOND
    deliver_method_issue(job.pk)
    assert _sent(weather) == [GATE, GATE]


def test_mature_equal_repair_settles_future_history(weather: WeatherScenario) -> None:
    key = WeatherKey(Model.ICON_GLOBAL, RUN - DAY)
    plant = _site(weather, key, at=RUN + HOUR)
    _seed_partial(weather, key, key.first_hour + 6 * HOUR)
    weather.answer = _partial
    weather.deliver(_load(weather, plant).pk)
    weather.clock.now += DAY
    seed_held(
        plant,
        complete_horizon(FIRST, TODAY + DAY) - complete_horizon(FIRST),
        fetched_at=weather.clock.now,
    )
    weather.reconcile()
    assert HostedRun.objects.filter(model=key.model, run_time=key.first_hour).count() == 1
    assert _sent(weather) == [key]
    assert quote_weather_history(plant, weather.clock.now).planned == 0
    assert weather.feeds(plant).count() == 1

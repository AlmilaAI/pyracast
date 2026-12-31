from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import httpx
import pytest
from django.db import transaction
from django.urls import reverse

from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunRecheck,
    MorningOpportunity,
    Usage,
    WeatherIncident,
    WeatherReceipt,
    WeatherService,
    WeatherUsage,
)
from pyracast.hosted_weather.plan import HistoryItem
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.hosted_weather.settlement import settle_acquisition_attempt
from pyracast.method_forecasts import morning_store
from pyracast.method_forecasts.fetching import LAST_REQUEST_START
from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
from pyracast.method_forecasts.morning_schedule import (
    schedule_morning_opportunities,
    waiting_store_points,
)
from pyracast.method_forecasts.weather_feeds import ensure_weather_feed
from pyracast.openmeteo import fetch
from pyracast.openmeteo.access import Road, configured_access
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.series import HourWindow, Model, Point
from tests.support.api import verified_admin
from tests.support.hosted_weather import POINT
from tests.support.morning import (
    AFTER,
    CATCH_UP,
    DAY,
    GATE_ICON,
    HOUR,
    ICON,
    REFERENCE,
    TICK,
    TOMORROW,
    WINDOW,
    Morning,
    is_gate,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning
from tests.support.openmeteo import empty_run
from tests.support.weather_acquisitions import purchase
from tests.support.weather_loads import (
    ENTRY_START,
    WeatherKey,
    WeatherScenario,
    midnight,
    missing_keys,
    new_load,
    read_by_one_reader,
    stored_payload,
    verified_absence,
    weather_answer,
)
from tests.support.weather_loads import weather as scenario
from tests.support.weather_roads import KEYLESS, STORE, Answer, asked, refused, weather_roads

__all__ = ["morning", "scenario"]

pytestmark = pytest.mark.django_db(transaction=True)


def _lacks_icon(request: httpx.Request) -> httpx.Response:
    return httpx.Response(404) if is_gate(request, ICON) else weather(request)


def _lacks_icon_verified(request: httpx.Request) -> httpx.Response:
    return verified_absence(request) if is_gate(request, ICON) else weather(request)


def _icon_is_empty(request: httpx.Request) -> httpx.Response:
    if is_gate(request, ICON):
        return httpx.Response(200, json=empty_run(weather(request).json()))
    return weather(request)


def _icon_is_damaged(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={}) if is_gate(request, ICON) else weather(request)


def _never(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"{request.url.host} was asked")


def _icon_run(morning: Morning, day: date = TOMORROW) -> str:
    row = morning.rows().get(reference_at=REFERENCE, target_date=day)
    return str(row.inputs["target_runs"][ICON]["initialised_at"])


def test_the_store_carries_the_morning_when_the_paid_key_is_refused(morning: Morning) -> None:
    morning_version(morning)
    weather_roads(morning, weather, free=_never)
    morning.cycle(REFERENCE + TICK)

    assert [road for road, _ in asked(morning)] == ["paid", *["store"] * len(Model)]
    assert morning.job().status == "succeeded"
    assert _icon_run(morning) == GATE_ICON.isoformat()
    runs = HostedRun.objects.all()
    assert {(run.mode, run.version, run.request["host"]) for run in runs} == {("paid", 1, STORE)}
    receipts = WeatherReceipt.objects.filter(service__mode="store")
    assert set(receipts.values_list("outcome", "billed_weight", "status")) == {
        ("success", Decimal(0), "settled")
    }
    usage = WeatherUsage.objects.get(service__mode="store")
    assert (usage.calls, usage.billed_weight) == (len(Model), Decimal(0))
    assert STORE not in str(list(morning.rows().values("inputs", "payloads")))
    client, _ = verified_admin()
    page = client.get(reverse("admin:workspace_settings")).content.decode()
    assert "The last weather came from the public store on 3 Dec 2026, 08:40." in page
    assert "with fresh weather: 1 of 1 plants</p>" in page


def test_waiting_points_share_a_read_but_settle_their_own_receipts(morning: Morning) -> None:
    other, later = Point(39, 37), Point(39, 38)
    with transaction.atomic():
        ensure_weather_feed(other.latitude, other.longitude, "Europe/Istanbul", REFERENCE - DAY)
    schedule_morning_opportunities(REFERENCE)
    real_read = weather_roads(morning, weather, free=_never)
    orders = []

    def read(
        model: Model, points: Sequence[Point], run: datetime, hours: int, seconds: float
    ) -> list[dict[str, object]]:
        orders.append((model, tuple(points)))
        return real_read(model, points, run, hours, seconds)

    morning.monkeypatch.setattr(morning_store, "read_runs_apart", read)
    first, second = MorningOpportunity.objects.order_by("longitude")
    assert deliver_morning_opportunity(first.pk)
    assert not WeatherReceipt.objects.filter(
        attempt__item__longitude=coordinate_decimal(other.longitude)
    ).exists()
    assert orders == [(model, (POINT, other)) for model in Model]

    with transaction.atomic():
        ensure_weather_feed(later.latitude, later.longitude, "Europe/Istanbul", REFERENCE)
    morning.now = REFERENCE + TICK
    schedule_morning_opportunities(morning.now)
    added = MorningOpportunity.objects.get(longitude=coordinate_decimal(later.longitude))
    assert deliver_morning_opportunity(added.pk)
    assert deliver_morning_opportunity(second.pk)
    assert orders[len(Model) :] == [(model, (later,)) for model in Model]
    receipts = WeatherReceipt.objects.filter(service__mode=Road.STORE).select_related(
        "attempt__stored_run__availability", "attempt__stored_run__evidence"
    )
    assert receipts.count() == 3 * len(Model)
    for receipt in receipts:
        assert receipt.attempt
        assert receipt.attempt.stored_run
        run = receipt.attempt.stored_run
        expected = (
            REFERENCE if run.longitude == coordinate_decimal(POINT.longitude) else morning.now
        )
        assert (receipt.billed_weight, receipt.outcome) == (Decimal(0), "success")
        assert (run.evidence.received_at, run.availability.available_at) == (expected, expected)
        assert run.request["host"] == STORE
        assert (run.latitude, run.longitude) == (
            receipt.attempt.item.latitude,
            receipt.attempt.item.longitude,
        )


def test_a_lost_reader_for_one_run_does_not_block_other_runs_or_points(morning: Morning) -> None:
    with transaction.atomic():
        ensure_weather_feed(39, 37, "Europe/Istanbul", REFERENCE - DAY)
    schedule_morning_opportunities(REFERENCE)
    real_read = weather_roads(morning, weather, free=weather)
    failed_batches: list[tuple[Point, ...]] = []

    def read(
        model: Model, points: Sequence[Point], run: datetime, hours: int, seconds: float
    ) -> list[dict[str, object]]:
        if model == Model.ICON_GLOBAL:
            failed_batches.append(tuple(points))
            raise OpenMeteoError("provider_request_failed", retryable=True)
        return real_read(model, points, run, hours, seconds)

    morning.monkeypatch.setattr(morning_store, "read_runs_apart", read)
    for row in MorningOpportunity.objects.order_by("longitude"):
        assert deliver_morning_opportunity(row.pk)

    assert failed_batches == [(POINT, Point(39, 37))]
    assert MorningOpportunity.objects.filter(all_gates_settled=True).count() == 2
    assert set(HostedRun.objects.values_list("model", "request__host")) == {
        (model, KEYLESS if model == Model.ICON_GLOBAL else STORE) for model in Model
    }
    assert (
        WeatherReceipt.objects.filter(
            service__mode=Road.STORE, outcome="provider_request_failed", billed_weight=0
        ).count()
        == 2
    )


def test_a_store_batch_does_not_start_after_the_request_deadline(morning: Morning) -> None:
    schedule_morning_opportunities(REFERENCE)
    weather_roads(morning, _never, free=_never)
    elapsed = 0.0

    def late(
        reference: datetime, check: datetime, now: datetime, point: Point
    ) -> tuple[Point, ...]:
        nonlocal elapsed
        points = waiting_store_points(reference, check, now, point)
        elapsed = LAST_REQUEST_START
        return points

    morning.monkeypatch.setattr(morning_store, "waiting_store_points", late)
    row = MorningOpportunity.objects.get()
    assert deliver_morning_opportunity(row.pk, monotonic=lambda: elapsed)

    assert asked(morning) == [("paid", ICON)]
    assert not HostedRun.objects.exists()


def test_a_run_that_the_store_lacks_is_asked_at_the_keyless_service_at_once(
    morning: Morning,
) -> None:
    morning_version(morning)
    weather_roads(morning, _lacks_icon, free=weather)
    morning.cycle(REFERENCE + TICK)

    requests = asked(morning)
    assert [model for road, model in requests if road == "free"] == [ICON]
    assert [road for road, _ in requests].count("store") == len(Model)
    assert requests.index(("free", ICON)) == requests.index(("store", ICON)) + 1
    assert _icon_run(morning) == GATE_ICON.isoformat()
    late = WeatherReceipt.objects.get(service__mode="store", outcome="provider_run_not_ready")
    assert late.attempt
    assert (late.attempt.outcome, late.attempt.item.model) == ("transient_failure", ICON)
    assert set(HostedRunRecheck.objects.values_list("cause", flat=True)) == {""}


def test_the_store_goes_on_with_the_other_models_when_it_alone_is_left(morning: Morning) -> None:
    morning_version(morning)
    weather_roads(morning, _lacks_icon, free=refused)
    morning.cycle(REFERENCE + TICK)

    first = MorningOpportunity.objects.get(check_at=REFERENCE)
    assert [road for road, _ in asked(morning)].count("free") == 1
    assert HostedRun.objects.count() == len(Model) - 1
    assert (first.status, first.all_gates_settled) == ("sealed", False)
    assert not morning.rows().exists()

    weather_roads(morning, weather, free=_never)
    morning.cycle(WINDOW[1] + TICK)
    assert asked(morning) == [("store", ICON)]
    assert _icon_run(morning) == GATE_ICON.isoformat()
    assert HostedRun.objects.count() == len(Model)


def test_the_earlier_icon_run_serves_only_when_no_road_has_the_new_one(morning: Morning) -> None:
    morning_version(morning)

    def keyless(request: httpx.Request) -> httpx.Response:
        return verified_absence(request) if is_gate(request, ICON) else weather(request)

    weather_roads(morning, _lacks_icon, free=keyless)
    for at in WINDOW[:-1]:
        morning.cycle(at + TICK)
    assert not morning.rows().exists()
    assert not HostedRun.objects.filter(model=ICON).exists()

    morning.cycle(WINDOW[-1] + TICK)
    assert asked(morning)[-3:] == [("store", ICON), ("free", ICON), ("store", ICON)]
    assert _icon_run(morning, AFTER) == (GATE_ICON - 6 * HOUR).isoformat()
    assert HostedRun.objects.get(model=ICON).request["host"] == STORE


@pytest.mark.parametrize(
    "paid",
    [
        lambda _: httpx.Response(503, headers={"Retry-After": "3600"}),
        lambda _: httpx.Response(429, headers={"Retry-After": "3600"}),
    ],
    ids=["503", "429"],
)
def test_a_paid_service_that_asks_for_an_hour_does_not_stop_the_next_check(
    morning: Morning, paid: Answer
) -> None:
    morning_version(morning)
    weather_roads(morning, _lacks_icon, paid=paid, free=_lacks_icon_verified)
    morning.cycle(REFERENCE + TICK)
    assert HostedRun.objects.count() == len(Model) - 1

    weather_roads(morning, weather, paid=_never, free=_never)
    morning.cycle(WINDOW[1] + TICK)
    assert asked(morning) == [("store", ICON)]
    assert _icon_run(morning) == GATE_ICON.isoformat()


@pytest.mark.parametrize("lacking", [_lacks_icon_verified, _icon_is_empty, _icon_is_damaged])
def test_a_run_that_the_paid_service_lacks_is_asked_on_the_other_roads(
    morning: Morning, lacking: Answer
) -> None:
    morning_version(morning)
    weather_roads(morning, _lacks_icon, paid=lacking, free=weather)
    morning.cycle(REFERENCE + TICK)

    requests = asked(morning)
    assert [road for road, model in requests if model == ICON] == ["paid", "store", "free"]
    assert {road for road, model in requests if model != ICON} == {"paid"}
    assert _icon_run(morning) == GATE_ICON.isoformat()


def test_a_run_that_no_road_has_stays_late_when_the_last_road_is_busy(morning: Morning) -> None:
    morning.hold_previous()
    morning_version(morning)
    busy = httpx.Response(429, headers={"Retry-After": "3600"})
    weather_roads(morning, _lacks_icon, paid=_lacks_icon_verified, free=lambda _: busy)
    for at in WINDOW:
        morning.cycle(at + TICK)

    final = morning.checks().get(check_at=WINDOW[-1])
    assert {
        (run["outcome"], run["requested"])
        for run in final.runs
        if run["member"] == ICON and run["run"] == GATE_ICON.isoformat()
    } == {("refused_400", True)}
    assert final.late_days


def test_an_answer_of_the_store_without_any_usable_hour_is_not_kept(morning: Morning) -> None:
    morning_version(morning)

    def no_temperature(request: httpx.Request) -> httpx.Response:
        answer = weather(request).json()
        if is_gate(request, ICON):
            answer["hourly"]["temperature_2m"] = [None] * len(answer["hourly"]["time"])
        return httpx.Response(200, json=answer)

    weather_roads(morning, no_temperature, free=weather)
    morning.cycle(REFERENCE + TICK)

    assert [road for road, model in asked(morning) if model == ICON][-2:] == ["store", "free"]
    run = HostedRun.objects.get(model=ICON)
    assert (run.version, run.request["host"]) == (1, KEYLESS)


def test_a_silent_store_leaves_half_of_the_time_to_the_keyless_service(morning: Morning) -> None:
    schedule_morning_opportunities(REFERENCE)
    elapsed = 0.0
    limits = []

    def silent(*order: Any) -> object:
        nonlocal elapsed
        limits.append(order[-1])
        elapsed += order[-1]
        raise OpenMeteoError("provider_request_failed", retryable=True)

    weather_roads(morning, _never, free=weather)
    morning.monkeypatch.setattr(morning_store, "read_runs_apart", silent)
    row = MorningOpportunity.objects.get()
    deliver_morning_opportunity(row.pk, monotonic=lambda: elapsed)

    assert limits == [LAST_REQUEST_START / 2**number for number in range(1, len(Model) + 1)]
    assert [road for road, _ in asked(morning)] == ["paid", *["free"] * len(Model)]
    row.refresh_from_db()
    assert row.all_gates_settled


def test_an_answer_of_another_road_does_not_close_the_road_that_waited_for_it(
    morning: Morning,
) -> None:
    schedule_morning_opportunities(REFERENCE)
    weather_roads(morning, _never, paid=weather, free=_never)
    item = HistoryItem(
        Model.ICON_GLOBAL, "single_run", GATE_ICON, HourWindow(GATE_ICON, GATE_ICON + 3 * DAY)
    )
    held = purchase(item, morning.now, road="free")

    def settle(_: float) -> None:
        settle_acquisition_attempt(
            held.token,
            OpenMeteoError("provider_request_failed", retryable=True),
            clock=lambda: morning.now,
        )

    row = MorningOpportunity.objects.get()
    deliver_morning_opportunity(row.pk, wait=settle)

    assert sorted(asked(morning)) == sorted(("paid", str(model)) for model in Model)


def test_a_paid_allowance_that_is_used_up_does_not_stop_the_morning(morning: Morning) -> None:
    morning_version(morning)
    WeatherUsage.objects.create(
        service=WeatherService.objects.get(mode="paid"),
        utc_date=REFERENCE.date(),
        usage_class=Usage.MORNING,
        calls=1,
        billed_weight=5_000_000,
    )
    weather_roads(morning, weather, paid=_never, free=_never)
    morning.cycle(REFERENCE + TICK)

    assert [road for road, _ in asked(morning)] == ["store"] * len(Model)
    assert _icon_run(morning) == GATE_ICON.isoformat()


def test_a_lost_store_run_leaves_the_other_models_to_their_own_roads(morning: Morning) -> None:
    morning_version(morning)
    weather_roads(morning, lambda _: httpx.Response(503), free=weather)
    morning.cycle(REFERENCE + TICK)

    assert [road for road, _ in asked(morning)] == ["paid", *(["store", "free"] * len(Model))]
    assert _icon_run(morning) == GATE_ICON.isoformat()
    assert not WeatherIncident.objects.filter(service__mode="store").exists()


def test_every_road_down_leaves_the_morning_to_its_next_check(morning: Morning) -> None:
    morning.hold_previous()
    morning_version(morning)
    down = httpx.Response(503)
    weather_roads(morning, lambda _: down, paid=lambda _: down, free=lambda _: down)
    for at in WINDOW[:-1]:
        morning.cycle(at + TICK)
    assert not morning.rows().exists()

    morning.cycle(WINDOW[-1] + TICK)
    assert morning.rows().filter(status="issued").exists()
    assert _icon_run(morning) < GATE_ICON.isoformat()

    weather_roads(morning, weather, paid=lambda _: down, free=lambda _: down)
    morning.cycle(CATCH_UP[0] + TICK)
    assert [road for road, _ in asked(morning)] == ["paid", *["store"] * len(Model)]


def test_recent_history_named_runs_read_from_store_before_free_host(
    scenario: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.hosted_weather.models import WeatherPointSpend

    keys = {
        WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START)),
        WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START + DAY)),
    }
    load = new_load(scenario, missing_keys(scenario, keys))
    WeatherService.objects.filter(mode="paid").update(in_use=False)
    readers = read_by_one_reader(monkeypatch)
    scenario.slice(load.pk)

    assert [len(runs) for runs in readers] == [2]
    assert scenario.requests == []
    assert WeatherUsage.objects.filter(service__mode="free").count() == 0
    assert WeatherReceipt.objects.filter(service__mode="store", billed_weight=0).count() == 2
    assert WeatherPointSpend.objects.get().entry_calls == 0
    assert (
        HostedRun.objects.filter(
            model=Model.ICON_GLOBAL,
            first_hour__in=(midnight(ENTRY_START), midnight(ENTRY_START + DAY)),
            mode="paid",
        ).count()
        == 2
    )


@pytest.mark.parametrize("miss", ["not_ready", "transient", "unusable"])
def test_missing_or_unusable_store_run_falls_to_free_host_without_delay_or_alarm(
    scenario: WeatherScenario, monkeypatch: pytest.MonkeyPatch, miss: str
) -> None:
    from pyracast.hosted_weather.models import WeatherPointSpend
    from pyracast.openmeteo.public_store.child import NOT_READY

    load = new_load(
        scenario, missing_keys(scenario, {WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START))})
    )
    WeatherService.objects.filter(mode="paid").update(in_use=False)
    store_asks = 0

    def read(model: Model, point: Point, run: datetime, hours: int) -> dict[str, Any]:
        nonlocal store_asks
        store_asks += 1
        if miss == "not_ready":
            raise OpenMeteoError(NOT_READY, retryable=True)
        if miss == "transient":
            raise OpenMeteoError("provider_request_failed", retryable=True)
        payload: dict[str, Any] = stored_payload(model, point, run, hours)
        payload["hourly"] = {
            k: [None] * len(v) if k != "time" else v for k, v in payload["hourly"].items()
        }
        return payload

    read_by_one_reader(monkeypatch, read)
    scenario.answer = weather_answer
    scenario.slice(load.pk)
    load.refresh_from_db()

    assert store_asks == 1
    assert len(scenario.requests) == 1
    assert not scenario.requests[0][1].url.host.startswith("customer-")
    assert (load.status, load.failures, load.next_attempt_at) == ("active", 0, None)
    assert WeatherPointSpend.objects.get().entry_calls == 1
    assert not WeatherIncident.objects.exists()
    assert HostedRun.objects.filter(
        model=Model.ICON_GLOBAL, first_hour=midnight(ENTRY_START), mode="paid"
    ).exists()


def test_old_runs_fixed_leads_and_paid_road_skip_the_store(
    scenario: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from uuid import uuid4

    from pyracast.method_forecasts.weather_history_delivery import (
        STORE_HISTORY_DAYS,
        DeliveryLease,
        _may_read_store,
    )

    def fail(*_: object, **__: object) -> object:
        raise AssertionError("the store was asked")

    monkeypatch.setattr(fetch, "read_run_apart", fail)
    monkeypatch.setattr(fetch, "read_many_runs_apart", fail)
    load = new_load(
        scenario, missing_keys(scenario, {WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START))})
    )
    # Paid road on does not ask the store.
    scenario.answer = weather_answer
    scenario.slice(load.pk)
    assert [req.url.host.startswith("customer-") for _, req in scenario.requests] == [True]

    # Older than retention or fixed_24h never asks the store even on the free road.
    lease = DeliveryLease(load, load.lease_token or uuid4(), False)
    free = configured_access().by(Road.FREE)
    now = scenario.clock.now
    old_start = (now - STORE_HISTORY_DAYS - DAY).replace(minute=0, second=0, microsecond=0)
    old_item = HistoryItem(
        Model.ICON_GLOBAL, "single_run", old_start, HourWindow(old_start, old_start + 3 * DAY)
    )
    fixed_item = HistoryItem(
        Model.ICON_GLOBAL,
        "fixed_24h",
        None,
        HourWindow(midnight(ENTRY_START), midnight(ENTRY_START) + DAY),
    )
    assert not _may_read_store(lease, free, old_item, now)
    assert not _may_read_store(lease, free, fixed_item, now)


def test_store_first_history_handles_reservation_pause_lost_and_unsent(
    scenario: WeatherScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.hosted_weather.models import WeatherFeed
    from pyracast.method_forecasts import weather_history_delivery as delivery
    from pyracast.method_forecasts.weather_history_reservations import (
        ReservationDecision,
        arm_history,
        reserve_weather_call,
    )
    from pyracast.openmeteo.public_store.child import NOT_READY

    load = new_load(
        scenario, missing_keys(scenario, {WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START))})
    )
    WeatherService.objects.filter(mode="paid").update(in_use=False)
    # As for an earlier layer's days and a trial, which ask one request after the other.
    monkeypatch.setattr(delivery, "_runs_beside", lambda *_: False)

    # 1. RequestNotSentError during store arm refunds cleanly without asking free.
    monkeypatch.setattr(
        delivery,
        "arm_history",
        lambda fid, tok, item, res, now, _within: arm_history(
            fid, tok, item, res, now, lambda: False
        ),
    )
    scenario.slice(load.pk)
    assert scenario.requests == []
    load.refresh_from_db()
    assert load.status == "active"
    monkeypatch.setattr(delivery, "arm_history", arm_history)
    scenario.clock.advance(delivery.UNSENT_REST)

    # 2. LOST reservation on store returns immediately without asking free.
    monkeypatch.setattr(delivery, "reserve_weather_call", lambda *a, **kw: ReservationDecision.LOST)
    scenario.slice(load.pk)
    assert scenario.requests == []
    # 3. PAUSE reservation on store falls back (then PAUSE breaks out cleanly).
    WeatherFeed.objects.filter(pk=load.pk).update(
        status="active", lease_token=None, lease_expires_at=None, dispatched_at=None
    )
    monkeypatch.setattr(
        delivery, "reserve_weather_call", lambda *a, **kw: ReservationDecision.PAUSE
    )
    scenario.slice(load.pk)
    assert scenario.requests == []
    monkeypatch.setattr(delivery, "reserve_weather_call", reserve_weather_call)
    scenario.clock.advance(delivery.UNSENT_REST)

    # 4. Lease lost during store miss stops cleanly without calling free.
    from uuid import uuid4

    def lose_during_miss(*_a: object) -> object:
        WeatherFeed.objects.filter(pk=load.pk).update(lease_token=uuid4())
        raise OpenMeteoError(NOT_READY, retryable=True)

    monkeypatch.setattr(fetch, "read_run_apart", lose_during_miss)
    scenario.slice(load.pk)
    assert scenario.requests == []

    # 5. Trial finishes right after store hit (_apply_response returns None -> stops slice).
    WeatherFeed.objects.filter(pk=load.pk).update(
        status="active",
        lease_token=None,
        lease_expires_at=None,
        dispatched_at=None,
        pending_attempt_token=None,
        pending_attempt_bucket="",
        pending_attempt_trial=False,
        pending_attempt_recheck=False,
        pending_attempt_is_extension=False,
        pending_attempt_prev_trial_at=None,
        no_data_count=20,
        next_trial_at=scenario.clock.now,
    )
    monkeypatch.setattr(
        fetch,
        "read_run_apart",
        lambda model, point, run, hours, _s: stored_payload(model, point, run, hours),
    )
    scenario.slice(load.pk)
    assert scenario.requests == []
    assert HostedRun.objects.filter(
        model=Model.ICON_GLOBAL, first_hour=midnight(ENTRY_START), mode="paid"
    ).exists()


@pytest.mark.parametrize("free_is_full", [False, True])
def test_a_trial_takes_no_run_of_the_store_that_lacks_hours(
    scenario: WeatherScenario, monkeypatch: pytest.MonkeyPatch, free_is_full: bool
) -> None:
    from pyracast.hosted_weather import capacity
    from pyracast.hosted_weather.models import WeatherFeed
    from pyracast.method_forecasts.weather_history_delivery import STORE_MISS_RETRY

    load = new_load(
        scenario, missing_keys(scenario, {WeatherKey(Model.ICON_GLOBAL, midnight(ENTRY_START))})
    )
    WeatherService.objects.filter(mode="paid").update(in_use=False)
    due = scenario.clock.now
    WeatherFeed.objects.filter(pk=load.pk).update(no_data_count=20, next_trial_at=due)

    def read(model: Model, point: Point, run: datetime, hours: int, _s: float) -> dict[str, Any]:
        payload: dict[str, Any] = stored_payload(model, point, run, hours)
        payload["hourly"] = {
            name: values if name == "time" else [None] * len(values)
            for name, values in payload["hourly"].items()
        }
        return payload

    monkeypatch.setattr(fetch, "read_run_apart", read)
    if free_is_full:
        monkeypatch.setattr(
            capacity, "free_window_usage", lambda *_: (("hour", Decimal(5000), 5000),)
        )
    scenario.answer = weather_answer
    scenario.slice(load.pk)

    load.refresh_from_db()
    assert (load.status, load.failures) == ("active", 0)
    if free_is_full:
        assert scenario.requests == []
        assert load.next_attempt_at == due + STORE_MISS_RETRY
        assert (load.no_data_count, load.next_trial_at) == (20, due)
    else:
        assert len(scenario.requests) == 1
        assert (load.no_data_count, load.next_trial_at) == (0, None)


@pytest.mark.parametrize("damage", [{"hourly": {}}, {"latitude": None}])
def test_an_answer_of_the_store_that_cannot_be_used_is_no_evidence(
    morning: Morning, damage: dict[str, Any]
) -> None:
    window = HourWindow(GATE_ICON, GATE_ICON + 3 * DAY)
    weather_roads(
        morning,
        lambda request: httpx.Response(200, json={**weather(request).json(), **damage}),
        free=_never,
    )

    with pytest.raises(OpenMeteoError) as caught:
        fetch.fetch_run(
            configured_access().by(Road.STORE),
            Model.ICON_GLOBAL,
            Point(39, 35),
            GATE_ICON,
            window,
            now=lambda: REFERENCE,
        )
    assert (caught.value.code, caught.value.retryable) == ("invalid_provider_schema", True)

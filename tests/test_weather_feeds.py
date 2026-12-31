from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from decimal import Decimal
from functools import partial
from threading import Barrier
from typing import Any
from uuid import uuid4

import httpx
import pytest
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import User
from django.db import connections, transaction

from pyracast.accounts.authorization import Member, Platform
from pyracast.accounts.models import Membership
from pyracast.background.deadlines import DISPATCH_POLL_SECONDS, LEASE
from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.coordination import expire_weather_claim
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunRecheck,
    WeatherFeed,
    WeatherPointRepairAllowance,
    WeatherPointSpend,
    WeatherPurchaseAttempt,
)
from pyracast.hosted_weather.settlement import settle_acquisition_attempt
from pyracast.method_forecasts import renewal_inputs
from pyracast.method_forecasts import weather_history_delivery as delivery
from pyracast.method_forecasts import weather_history_reconcile as planner
from pyracast.method_forecasts.background_admission import Resource
from pyracast.method_forecasts.background_candidates import (
    has_background_candidates,
    ranked_background_candidates,
    reserve_background_candidate,
)
from pyracast.method_forecasts.weather_feed_planning import delivery_items, refresh_progress
from pyracast.method_forecasts.weather_feeds import ensure_weather_feed
from pyracast.method_forecasts.weather_history_operations import (
    retry_weather_feed,
    set_weather_history_limits,
)
from pyracast.method_forecasts.weather_history_reservations import (
    ReservationDecision,
    ReservedCall,
    arm_history,
    reserve_weather_call,
)
from pyracast.method_forecasts.weather_history_spending import allowance_used
from pyracast.openmeteo.client import OpenMeteoError, RequestNotSentError
from pyracast.openmeteo.series import Model
from pyracast.plants.approval import decide_review, declarations
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant, ProductionObservation
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_changes import ObservationInput
from pyracast.trash import RETENTION, purge_expired, restore_region, trash_region
from tests.support.approvals import approve_region
from tests.support.concurrency import behind_open_transaction, paused_in
from tests.support.delivery_health import health_count
from tests.support.domain import make_system
from tests.support.production_files import import_file
from tests.support.weather_accounts import confirm_point_fix, history_calls, seed_calls
from tests.support.weather_acquisitions import NAMED, POINT, purchase, series
from tests.support.weather_loads import (
    ANNUAL_FLOOR,
    AS_OF,
    DAY,
    DECLARED_START,
    ENTRY_START,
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
    shorten_history,
    verified_absence,
    weather_answer,
    weather_feed,
)
from tests.support.weather_loads import weather as weather

pytestmark = pytest.mark.django_db(transaction=True)
TOMORROW = TODAY + DAY
FORWARD_AT = midnight(TOMORROW) + timedelta(hours=9, minutes=25)
MISSING = WeatherKey(Model.ICON_GLOBAL, midnight(TODAY - 36 * DAY))
FUTURE = WeatherKey(Model.ICON_GLOBAL, midnight(TOMORROW))


def _due(key: WeatherKey) -> None:
    HostedRunRecheck.objects.create(
        latitude=39,
        longitude=35,
        mode="paid",
        kind=key.kind,
        model=key.model,
        first_hour=key.first_hour,
        contract_sha256=contract_sha256("paid", key.model, key.kind),
        cause="mature_confirmed_absence",
        recorded_at=AS_OF - 30 * DAY,
        due_at=AS_OF,
    )


def test_concurrent_approvals_share_one_rounded_point_and_one_entry(
    weather: WeatherScenario,
) -> None:
    first = weather.plant(approved=False, latitude=40.000)
    peer = weather.plant("Peer", approved=False, latitude=40.004)
    weather.plant("Pending", approved=False, longitude=37)
    refused = weather.plant("Rejected", approved=False, longitude=38)
    assert decide_review(weather.admin, refused.region_id, "reject", reason="Wrong location")
    weather.plant("Unsupported", mounting="fixed", longitude=39)
    weather.reconcile()
    assert not WeatherFeed.objects.exists()
    assert weather.publish() == []
    barrier = Barrier(2, timeout=10)

    def approve(admin: User, plant: Plant) -> None:
        try:
            barrier.wait()
            approve_region(admin, plant.region_id, AS_OF, verified_market_code=False)
        finally:
            connections.close_all()

    admin = User.objects.create(username="other-reviewer", is_staff=True, is_superuser=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [
            pool.submit(approve, actor, plant)
            for actor, plant in ((admin, first), (weather.admin, peer))
        ]
        for call in calls:
            call.result(timeout=20)
    feed = WeatherFeed.objects.get()
    assert WeatherPointSpend.objects.count() == 1
    assert (feed.opened_at, feed.entry_first_day, feed.entry_until_day) == (
        AS_OF,
        ANNUAL_FLOOR,
        TODAY,
    )
    seed_held(first, complete_horizon(ANNUAL_FLOOR) - {MISSING})
    weather.reconcile()
    weather.slice(feed.pk)
    assert [request_key(r) for _, r in weather.requests] == [MISSING]
    assert weather.feeds(weather.plant("Same rectangle", latitude=40.003)).get() == feed
    other = weather.plant("Across line", latitude=40.007)
    next_feed = weather.feeds(other).get()
    assert next_feed != feed
    assert len(delivery_items(next_feed, AS_OF)) == 1984

    def same_cell(request: httpx.Request) -> httpx.Response:
        payload = weather_answer(request).json()
        payload["latitude"] = 40
        return httpx.Response(200, json=payload)

    weather.answer = same_cell
    seed_held(other, complete_horizon(ANNUAL_FLOOR) - {MISSING})
    weather.reconcile()
    weather.slice(next_feed.pk)
    assert list(
        HostedRun.objects.filter(model=MISSING.model, first_hour=MISSING.first_hour)
        .order_by("latitude")
        .values_list("cell_latitude", flat=True)
    ) == [40, 40]
    assert weather.feeds(weather.plant("Covered", latitude=40.007)).get() == next_feed
    weather.reconcile()
    assert weather.publish() == []
    assert len(weather.requests) == 2


@pytest.mark.parametrize(
    "case", ["empty", "midnight", "scattered", "zero", "quarters", "older", "expected"]
)
def test_meter_evidence_does_not_select_the_feed_inventory(
    weather: WeatherScenario, case: str
) -> None:
    shorten_history(weather)
    system = make_system(approved=True, label="history")
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(name="Array", production_start=DECLARED_START),
        Values(100, 130, DECLARED_START, mounting_type="tracking"),
    )
    weather.reconcile()
    feed = weather.feeds(plant).get()
    before = delivery_items(feed, AS_OF)
    if case == "expected":
        weather.connect(plant, measured=False)
    elif case != "empty":
        first = midnight(TODAY - (400 if case == "older" else 8) * DAY)
        starts = [first - 3 * HOUR] if case == "midnight" else [first + 9 * HOUR]
        step = HOUR
        if case == "scattered":
            starts.append(first + DAY + 12 * HOUR)
        if case == "quarters":
            step = HOUR / 4
            starts = [starts[0] + i * step for i in range(4)]
        assert plant.current_configuration_id
        import_file(
            system,
            plant,
            [
                ObservationInput(at, at + step, Decimal(str(0 if case == "zero" else 1)), "valid")
                for at in starts
            ],
        )
        assert set(
            ProductionObservation.objects.filter(plant=plant).values_list("starts_at", flat=True)
        ) == set(starts)
        if case == "older":
            assert starts[0].date() < feed.entry_first_day
            assert not HostedRun.objects.filter(first_hour__lte=starts[0]).exists()
    weather.reconcile()
    assert delivery_items(feed, AS_OF) == before
    assert len(before) == 268
    weather.deliver(feed.pk)
    assert [request_key(request) for _, request in weather.requests] == [
        WeatherKey(item.model, item.window.start, item.kind) for item in before[:20]
    ]


def test_concurrent_rollovers_return_the_same_successor(weather: WeatherScenario) -> None:
    plant = weather.plant()
    weather.feeds(plant).update(contract_sha256="c" * 64)

    @transaction.atomic
    def rollover(at: datetime) -> WeatherFeed:
        return ensure_weather_feed(39, 35, plant.region.timezone, at)

    first, second = behind_open_transaction(
        lambda: rollover(AS_OF), lambda: rollover(AS_OF + HOUR), expect_waiter="blocks"
    )
    assert first == second == weather.feeds(plant).get()
    assert second.opened_at == AS_OF
    assert WeatherPointSpend.objects.get().entry_calls == 0


def test_an_unpublished_run_keeps_entry_open_without_scheduling_a_duplicate(
    weather: WeatherScenario,
) -> None:
    from pyracast.hosted_weather.store import store_series

    first = NAMED.window.start.date()
    shorten_history(weather, first)
    plant = weather.plant()
    feed = weather.feeds(plant).get()
    seed_held(plant, complete_horizon(first) - {WeatherKey(NAMED.model, NAMED.window.start)})
    with transaction.atomic():
        assert store_series(NAMED, series(NAMED, AS_OF), POINT) == "stored"
        refresh_progress(feed, AS_OF)
        assert feed.entry_complete_at is None
        assert feed.next_work_at == FORWARD_AT
        assert not delivery_items(feed, AS_OF)
    refresh_progress(feed, AS_OF)
    assert feed.entry_complete_at == AS_OF
    assert charged(feed) == 0


def test_repair_settled_during_inventory_is_not_offered_again(weather: WeatherScenario) -> None:
    from pyracast.hosted_weather import selection

    feed = weather.feeds(weather.plant()).get()
    _due(WeatherKey(NAMED.model, NAMED.window.start))
    assert NAMED in delivery_items(feed, AS_OF)

    def repair() -> None:
        attempt = purchase(NAMED, AS_OF)
        settle_acquisition_attempt(attempt.token, series(NAMED, AS_OF))

    items, _ = paused_in(
        weather.monkeypatch,
        selection,
        "_inventory",
        lambda: delivery_items(feed, AS_OF),
        repair,
        after=True,
    )
    assert NAMED not in items
    assert HostedRunRecheck.objects.get().due_at is None
    assert history_calls() == 1


def test_raising_entry_limits_preserves_a_stop_and_an_exhausted_point(
    weather: WeatherScenario,
) -> None:
    weather.limits(1, 10)
    stopped = weather_feed(weather.plant(), "stopped", calls=1, entry_limit_reached=True)
    capped = weather_feed(
        weather.plant("Capped", longitude=36),
        calls=2,
        entry_limit_reached=True,
        next_work_at=FORWARD_AT,
    )
    set_weather_history_limits(Platform(weather.admin), 2, 10, 10, expected=(1, 10, 10))
    stopped.refresh_from_db()
    capped.refresh_from_db()
    assert not stopped.entry_limit_reached
    assert (stopped.status, stopped.next_work_at, stopped.next_work_tier) == ("stopped", None, None)
    assert capped.entry_limit_reached
    assert capped.next_work_at == FORWARD_AT
    assert weather.publish() == []
    assert (charged(stopped), charged(capped)) == (1, 2)


def test_caps_close_independently_and_raising_them_wakes_only_the_blocked_point(
    weather: WeatherScenario,
) -> None:
    shorten_history(weather)
    plant = weather.plant()
    feed = weather.feeds(plant).get()
    repairs = [WeatherKey(Model.ICON_GLOBAL, midnight(TODAY - offset * DAY)) for offset in (41, 42)]
    for key in repairs:
        _due(key)
    remaining = {
        WeatherKey(Model.GFS_GLOBAL, MISSING.first_hour - offset * DAY) for offset in (1, 2)
    }
    seed_held(plant, complete_horizon(ENTRY_START) - {MISSING, *remaining, *repairs})
    weather.limits(1, 10)
    WeatherPointRepairAllowance.objects.create(
        latitude=39, longitude=35, mode="paid", month=TODAY.replace(day=1), calls=9
    )
    weather.slice(feed.pk)
    feed.refresh_from_db()
    assert [request_key(r) for _, r in weather.requests] == [MISSING, repairs[0]]
    assert feed.entry_limit_reached
    assert feed.repair_limit_month == TODAY.replace(day=1)
    assert charged(feed) == 1
    assert WeatherPointRepairAllowance.objects.get().calls == 10
    assert history_calls() == 2
    assert weather.publish() == []
    seed_held(plant, remaining)
    weather.reconcile()
    feed = weather.feeds(plant).get()
    assert feed.entry_complete_at
    assert not feed.entry_limit_reached
    assert health_count("weather_history_load_limit", AS_OF) == 1
    set_weather_history_limits(Platform(weather.admin), 1, 11, 20, expected=(1, 10, 10))
    feed = weather.feeds(plant).get()
    assert feed.repair_limit_month is None
    assert feed.next_work_tier == 1
    weather.slice(feed.pk)
    assert [request_key(r) for _, r in weather.requests] == [MISSING, *repairs]
    assert charged(feed) == 1
    assert WeatherPointRepairAllowance.objects.get().calls == 11
    assert health_count("weather_history_load_limit", weather.clock.now) == 0
    assert weather.publish() == []


@pytest.mark.parametrize("bucket", ["entry", "repair", "forward"])
@pytest.mark.parametrize("expires", [True, False])
def test_unsent_requests_refund_only_their_own_counter(
    weather: WeatherScenario, bucket: str, expires: bool
) -> None:
    plant = weather.plant()
    feed = weather.feeds(plant).get()
    if bucket == "repair":
        _due(MISSING)
    if bucket == "forward":
        weather.clock.now = FORWARD_AT
    now = weather.clock.now
    token = uuid4()
    WeatherFeed.objects.update(status="collecting", lease_token=token, lease_expires_at=now + LEASE)
    key = FUTURE if bucket == "forward" else MISSING
    item = next(
        item
        for item in delivery_items(feed, now)
        if (item.model, item.window.start) == (key.model, key.first_hour)
    )
    reservation = reserve_weather_call(feed.pk, token, item, now=lambda: now)
    assert isinstance(reservation, ReservedCall)
    feed.refresh_from_db()
    assert feed.pending_attempt_bucket == bucket
    assert charged(feed) == int(bucket == "entry")
    assert WeatherPointRepairAllowance.objects.get().calls == int(bucket == "repair")
    assert history_calls() == 1
    if expires:
        attempt = WeatherPurchaseAttempt.objects.get()
        assert expire_weather_claim(attempt.pk, clock=lambda: attempt.claim_expires_at)
        weather.clock.now = now + LEASE
        weather.reconcile()
    else:
        with pytest.raises(RequestNotSentError):
            arm_history(feed.pk, token, item, reservation, lambda: now, lambda: False)
    feed.refresh_from_db()
    assert feed.pending_attempt_token is None
    assert charged(feed) == WeatherPointRepairAllowance.objects.get().calls == history_calls() == 0
    assert weather.requests == []


def test_dispatch_yields_when_a_peer_takes_the_weather_place(weather: WeatherScenario) -> None:
    feed = weather.feeds(weather.plant()).get()
    (candidate,) = ranked_background_candidates(AS_OF, Resource.WEATHER)
    assert candidate.job_id == feed.pk
    weather_feed(weather.plant("Peer", longitude=36), dispatched_at=AS_OF)
    with transaction.atomic():
        assert not reserve_background_candidate(candidate, AS_OF)
    feed.refresh_from_db()
    assert feed.dispatched_at is None
    assert charged(feed) == 0


def test_delivery_clears_dispatch_when_morning_starts_during_admission(
    weather: WeatherScenario,
) -> None:
    feed = weather.feeds(weather.plant()).get()
    (message,) = weather.publish()
    assert tuple(message.args) == (feed.pk,)
    weather.clock.now = midnight(TOMORROW) + timedelta(hours=5, minutes=29, seconds=59)
    paused_in(
        weather.monkeypatch,
        delivery,
        "may_claim_background",
        lambda: weather.deliver(feed.pk),
        lambda: weather.clock.advance(SECOND),
        after=True,
    )
    feed.refresh_from_db()
    assert (feed.status, feed.dispatched_at, feed.attempts) == ("active", None, 0)
    assert charged(feed) == 0
    assert not weather.requests


def test_delivery_cannot_reserve_after_the_lease_expires_during_planning(
    weather: WeatherScenario,
) -> None:
    feed = weather.feeds(weather.plant()).get()
    paused_in(
        weather.monkeypatch,
        delivery,
        "delivery_items",
        lambda: weather.slice(feed.pk),
        lambda: weather.clock.advance(LEASE),
        after=True,
    )
    feed.refresh_from_db()
    assert (feed.status, feed.lease_expires_at) == ("collecting", weather.clock.now)
    assert not WeatherPurchaseAttempt.objects.exists()
    assert charged(feed) == 0
    assert not weather.requests


def test_delivery_stops_when_another_consumer_has_applied_the_response(
    weather: WeatherScenario,
) -> None:
    from pyracast.method_forecasts.weather_history_attempts import reconcile_pending_feed_attempt

    feed = weather.feeds(weather.plant()).get()

    @transaction.atomic
    def consume() -> None:
        locked = WeatherFeed.objects.select_for_update().get(pk=feed.pk)
        assert locked.pending_attempt_token is not None
        attempt = WeatherPurchaseAttempt.objects.get(token=locked.pending_attempt_token)
        assert attempt.status == "settled"
        reconcile_pending_feed_attempt(locked, attempt)

    paused_in(
        weather.monkeypatch,
        delivery,
        "settle_acquisition_attempt",
        lambda: weather.slice(feed.pk),
        consume,
        after=True,
    )
    feed.refresh_from_db()
    assert feed.pending_attempt_token is None
    assert len(weather.requests) == charged(feed) == history_calls() == 1
    assert WeatherPurchaseAttempt.objects.get().outcome == "stored_usable"


def test_reconciliation_leaves_a_feed_claimed_after_selection_alone(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant()
    feed = weather.feeds(plant).get()
    token = uuid4()
    paused_in(
        weather.monkeypatch,
        planner,
        "_close",
        lambda: planner.reconcile_weather_feeds(AS_OF),
        lambda: weather_feed(
            plant, "collecting", lease_token=token, lease_expires_at=AS_OF + LEASE
        ),
    )
    feed.refresh_from_db()
    assert (feed.status, feed.lease_token) == ("collecting", token)
    assert feed.entry_complete_at is None
    assert charged(feed) == 0


def test_reconciliation_waits_if_quiet_time_ends_after_selection(weather: WeatherScenario) -> None:
    weather.limits(1, 10)
    feed = weather_feed(weather.plant(), calls=1)
    weather.clock.now = midnight(TOMORROW) + timedelta(hours=5, minutes=24, seconds=59)
    with weather.monkeypatch.context() as patch:
        paused_in(
            patch,
            planner,
            "quiet_for_planning",
            lambda: planner.reconcile_weather_feeds(weather.clock.now),
            lambda: weather.clock.advance(SECOND),
            after=True,
        )
    feed.refresh_from_db()
    assert not feed.entry_limit_reached
    planner.reconcile_weather_feeds(AS_OF + DAY)
    assert WeatherFeed.objects.get(pk=feed.pk).entry_limit_reached
    assert not weather.requests


@pytest.mark.usefixtures("paid_road_only")
def test_no_feed_is_needed_to_count_a_standing_account_refusal(weather: WeatherScenario) -> None:
    settle_acquisition_attempt(
        purchase(NAMED, AS_OF).token,
        OpenMeteoError("provider_access_denied", retryable=False, status_code=401),
        clock=lambda: AS_OF,
    )
    assert not WeatherFeed.objects.exists()
    assert health_count("weather_history_stopped", AS_OF) == 1
    feed = weather_feed(weather.plant(), "stopped")
    assert health_count("weather_history_stopped", AS_OF) == 2
    assert not retry_weather_feed(
        Platform(weather.admin), feed.pk, expected_generation=feed.stop_generation, now=AS_OF
    )
    feed.refresh_from_db()
    assert feed.status == "stopped"
    assert health_count("weather_history_stopped", AS_OF) == 2


def test_reservation_consumes_a_refusal_before_debiting_again(weather: WeatherScenario) -> None:
    plant = weather.plant()
    old = purchase(NAMED, AS_OF)
    settle_acquisition_attempt(
        old.token, OpenMeteoError("provider_refused", retryable=False), clock=lambda: AS_OF
    )
    token = uuid4()
    feed = weather_feed(
        plant,
        "collecting",
        calls=1,
        lease_token=token,
        lease_expires_at=AS_OF + LEASE,
        pending_attempt_token=old.token,
    )
    assert (
        reserve_weather_call(feed.pk, token, NAMED, now=lambda: AS_OF) == ReservationDecision.LOST
    )
    feed.refresh_from_db()
    assert feed.status == "stopped"
    assert feed.pending_attempt_token is None
    assert charged(feed) == history_calls() == 1
    assert WeatherPurchaseAttempt.objects.count() == 1


@pytest.mark.parametrize("previous_month", [False, True])
def test_replacement_locks_point_spend_before_refunding_a_repair(
    weather: WeatherScenario, previous_month: bool
) -> None:
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    plant = weather.plant()
    old = purchase(
        NAMED, AS_OF - (30 * DAY if previous_month else HOUR), arm=False, bucket="repair"
    )
    assert old.debit_month is not None
    WeatherPointRepairAllowance.objects.create(
        latitude=39, longitude=35, mode="paid", month=old.debit_month, calls=1
    )
    token = uuid4()
    feed = weather_feed(
        plant,
        "collecting",
        lease_token=token,
        lease_expires_at=AS_OF + LEASE,
        pending_attempt_token=old.token,
        pending_attempt_bucket="repair",
        pending_attempt_recheck=True,
    )
    with CaptureQueriesContext(connection) as expiry:
        assert expire_weather_claim(old.pk, clock=lambda: AS_OF)
    assert WeatherPointRepairAllowance.objects.get(month=old.debit_month).calls == 0
    with CaptureQueriesContext(connection) as queries:
        replacement = reserve_weather_call(feed.pk, token, NAMED, now=lambda: AS_OF)
    assert isinstance(replacement, ReservedCall)
    for statements in (expiry, queries):
        locks = [
            sql.split('FROM "')[1].split('"')[0]
            for query in statements
            if "FOR UPDATE" in (sql := query["sql"]) and 'FROM "hosted_weather_weatherpoint' in sql
        ]
        assert locks == [
            WeatherPointSpend._meta.db_table,
            WeatherPointRepairAllowance._meta.db_table,
        ]
    assert WeatherPointRepairAllowance.objects.count() == 1 + int(previous_month)
    assert WeatherPointRepairAllowance.objects.get(month=old.debit_month).calls == 0
    assert charged(feed) == 1


def test_approval_quotes_all_six_morning_runs_but_leaves_them_to_live_checks(
    weather: WeatherScenario,
) -> None:
    from pyracast.method_forecasts.weather_history_progress import initial_requests

    weather.clock.now = AS_OF.replace(hour=8)
    shorten_history(weather)
    plant = weather.plant(approved=False)
    seed_held(plant, complete_horizon(ENTRY_START, TODAY - DAY), fetched_at=weather.clock.now)
    quote = initial_requests(declarations(plant.region_id), weather.clock.now)
    assert quote is not None
    assert quote.calls == 6
    approve_region(weather.admin, plant.region_id, weather.clock.now, verified_market_code=False)
    weather.reconcile()
    feed = weather.feeds(plant).get()
    deadline = midnight(TODAY) + timedelta(hours=9, minutes=25)
    assert feed.next_work_at == deadline
    assert not feed.entry_complete_at
    assert weather.publish() == []
    weather.clock.now = deadline
    weather.slice(feed.pk)
    feed.refresh_from_db()
    assert len(weather.requests) == charged(feed) == 6
    assert feed.entry_complete_at


@pytest.mark.parametrize("partial", [False, True])
def test_forward_waits_without_dispatch_until_the_next_eligible_opportunity(
    weather: WeatherScenario, partial: bool
) -> None:
    shorten_history(weather)
    plant = weather.plant()
    feed = weather.feeds(plant).get()
    seed_held(plant, complete_horizon(ENTRY_START, TOMORROW) - {FUTURE})
    weather.clock.now = FORWARD_AT - SECOND
    weather.reconcile()
    assert not has_background_candidates()
    assert weather.publish() == []

    def first_answer(request: httpx.Request) -> httpx.Response:
        if not partial:
            return verified_absence(request)
        data = weather_answer(request).json()
        data["hourly"]["direct_normal_irradiance"][10] = None
        return httpx.Response(200, json=data)

    weather.answer = first_answer
    weather.clock.now = FORWARD_AT
    weather.slice(feed.pk)
    feed.refresh_from_db()
    assert feed.forward_cursor < midnight(TOMORROW) + 5 * HOUR
    assert feed.entry_complete_at is not None
    assert charged(feed) == 0
    due = midnight(TOMORROW) + (21 if partial else 29) * HOUR
    for at in (FORWARD_AT + SECOND, due - SECOND):
        weather.clock.now = at
        weather.reconcile()
        assert not has_background_candidates()
        assert weather.publish() == []
        weather.deliver(feed.pk)
    assert len(weather.requests) == 1
    weather.clock.now = due
    weather.answer = weather_answer
    weather.slice(feed.pk)
    assert [request_key(r) for _, r in weather.requests] == [FUTURE, FUTURE]
    assert history_calls() == 2
    assert charged(feed) == 0
    assert not has_background_candidates()


def _past_days_may_begin(weather: WeatherScenario, *, centres_in: bool = True) -> bool:
    weather.monkeypatch.setattr(
        renewal_inputs,
        "missing_history_points",
        lambda _, points: set() if centres_in else points,
    )
    (ready,) = renewal_inputs.weather_points(weather.clock.now).values()
    return ready


@pytest.mark.parametrize("late", [timedelta(), 2 * DAY], ids=["in_time", "two_days_late"])
def test_past_days_begin_without_the_runs_that_wait_for_the_checks_of_this_morning(
    weather: WeatherScenario, late: timedelta
) -> None:
    """The evening's runs are out, but no day before today reads them. Tomorrow today does."""
    morning = weather.clock.now = midnight(TODAY) + timedelta(hours=6, minutes=15)
    evening = {
        WeatherKey(model, midnight(TODAY) - 6 * HOUR)
        for model in (Model.ECMWF_IFS025, Model.ECMWF_AIFS025_SINGLE)
    }
    midnights = {key for key in complete_horizon(ENTRY_START) if key.first_hour == midnight(TODAY)}
    shorten_history(weather)
    plant = weather.plant()
    held = complete_horizon(ENTRY_START) - evening - midnights - {MISSING}
    seed_held(plant, held, fetched_at=morning)
    weather.reconcile()
    assert not _past_days_may_begin(weather)

    feed = weather.feeds(plant).get()
    weather.slice(feed.pk)
    assert [request_key(request) for _, request in weather.requests] == [MISSING]
    feed.refresh_from_db()
    checked = FORWARD_AT - DAY
    assert (feed.entry_complete_at, feed.next_work_at) == (None, checked)
    assert _past_days_may_begin(weather)
    assert not _past_days_may_begin(weather, centres_in=False)
    weather.clock.now = checked - SECOND
    assert _past_days_may_begin(weather)

    if late:
        weather.answer = lambda request: weather_answer(
            request, empty=request_key(request) in evening
        )
        weather.clock.now = checked
        weather.slice(feed.pk)
        feed.refresh_from_db()
        assert (feed.entry_complete_at, feed.entry_remaining_items) == (None, 2)
        for later in (checked, midnight(TOMORROW), FORWARD_AT - SECOND):
            weather.clock.now = later
            assert not _past_days_may_begin(weather)

    weather.answer = weather_answer
    weather.clock.now = checked + late
    weather.reconcile()
    weather.slice(feed.pk)
    feed.refresh_from_db()
    assert feed.entry_complete_at == weather.clock.now
    assert _past_days_may_begin(weather)


CYCLE = timedelta(seconds=DISPATCH_POLL_SECONDS)


@pytest.fixture
def reckoned(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The feeds whose progress is reckoned, in turn."""
    feeds: list[int] = []
    reckon = planner._progress

    def spy(pk: int, now: datetime) -> None:
        feeds.append(pk)
        reckon(pk, now)

    monkeypatch.setattr(planner, "_progress", spy)
    return feeds


def _idle(weather: WeatherScenario, reckoned: list[int]) -> bool:
    """Whether ten cycles find no feed to reckon, once a change has been taken in."""
    for _ in range(2):
        weather.clock.advance(CYCLE)
        weather.reconcile()
    reckoned.clear()
    for _ in range(10):
        weather.clock.advance(CYCLE)
        weather.reconcile()
    return not reckoned


def _waiting_for_a_late_run(weather: WeatherScenario) -> tuple[Plant, WeatherFeed]:
    plant = weather.plant()
    seed_held(plant, complete_horizon(ANNUAL_FLOOR, TOMORROW) - {FUTURE})
    weather.clock.now = FORWARD_AT - SECOND
    weather.reconcile()
    weather.answer = verified_absence
    weather.clock.now = FORWARD_AT
    feed = weather.feeds(plant).get()
    weather.slice(feed.pk)
    return plant, feed


def test_a_feed_whose_run_is_late_is_left_alone_until_something_happens(
    weather: WeatherScenario, reckoned: list[int]
) -> None:
    plant, feed = _waiting_for_a_late_run(weather)
    assert _idle(weather, reckoned)
    assert weather.publish() == []

    seed_held(plant, {FUTURE}, fetched_at=weather.clock.now)
    weather.clock.advance(CYCLE)
    weather.reconcile()

    assert reckoned == [feed.pk]
    feed.refresh_from_db()
    assert feed.forward_cursor >= midnight(TOMORROW) + 5 * HOUR
    assert _idle(weather, reckoned)


def test_a_feed_left_alone_is_offered_the_second_its_time_comes(
    weather: WeatherScenario, reckoned: list[int]
) -> None:
    _, feed = _waiting_for_a_late_run(weather)
    assert _idle(weather, reckoned)
    due = midnight(TOMORROW) + 29 * HOUR

    weather.clock.now = due - SECOND
    weather.reconcile()
    assert weather.publish() == []
    weather.clock.now = due
    weather.reconcile()
    weather.answer = weather_answer
    weather.slice(feed.pk)

    assert [request_key(request) for _, request in weather.requests] == [FUTURE, FUTURE]


def test_a_new_feed_and_a_retried_one_are_taken_in_the_next_cycle(
    weather: WeatherScenario, reckoned: list[int]
) -> None:
    stopped = weather_feed(weather.plant(), "stopped")
    assert _idle(weather, reckoned)

    assert retry_weather_feed(
        Platform(weather.admin),
        stopped.pk,
        expected_generation=stopped.stop_generation,
        now=weather.clock.now,
    )
    new = weather.feeds(weather.plant("Second", longitude=37)).get()
    weather.reconcile()

    assert sorted(reckoned) == [stopped.pk, new.pk]


def test_a_lower_call_limit_and_an_old_run_published_late_reach_a_feed_left_alone(
    weather: WeatherScenario, reckoned: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped = weather_feed(weather.plant(), "stopped", calls=100)
    assert _idle(weather, reckoned)

    weather.limits(50, 10000)
    weather.reconcile()
    stopped.refresh_from_db()
    assert stopped.entry_limit_reached
    assert _idle(weather, reckoned)

    monkeypatch.setattr(planner, "reconcile_pending_availability", lambda **_: 1)
    planner.reconcile_weather_availability()
    weather.reconcile()
    assert reckoned == [stopped.pk]


def test_retry_before_rollover_clears_the_visible_stop_and_survives_rollover(
    weather: WeatherScenario,
) -> None:
    from pyracast.method_forecasts.weather_history_progress import weather_history_progress

    plant = weather.plant()
    feed = weather_feed(plant, "stopped", calls=6)
    WeatherFeed.objects.filter(pk=feed.pk).update(contract_sha256="c" * 64)
    assert health_count("weather_history_stopped", AS_OF) == 1
    assert weather_history_progress(plant, AS_OF).state == "stopped"
    assert retry_weather_feed(
        Platform(weather.admin), feed.pk, expected_generation=feed.stop_generation, now=AS_OF
    )
    weather.reconcile()
    successor = weather.feeds(plant).get()
    assert successor.pk != feed.pk
    assert successor.status == "active"
    assert charged(successor) == 6
    assert health_count("weather_history_stopped", AS_OF) == 0


def test_estimate_checks_the_time_zone_of_the_configuration_approval_will_keep(
    weather: WeatherScenario,
) -> None:
    from pyracast.method_forecasts.weather_history_progress import initial_requests

    plant = weather.plant()
    config = plant.current_configuration
    assert config is not None
    config.timezone = "UTC"
    assert initial_requests([(plant, config)], AS_OF) is None
    plant.region.revision += 1
    assert initial_requests([(plant, config)], AS_OF) is not None


def test_a_stale_retry_and_an_old_contract_cannot_clear_or_revive_a_stop(
    weather: WeatherScenario,
) -> None:
    plant = weather.plant()
    feed = weather.feeds(plant).get()
    weather.answer = lambda _: httpx.Response(
        400, json={"error": True, "reason": "Unsupported query"}
    )
    weather.slice(feed.pk)
    feed.refresh_from_db()
    assert (feed.stop_reason, feed.stop_generation, feed.no_data_count) == ("request_refused", 1, 0)
    access = Platform(weather.admin)
    confirm_point_fix(weather.admin)
    assert retry_weather_feed(access, feed.pk, expected_generation=1, now=AS_OF)
    weather.slice(feed.pk)
    before = LogEntry.objects.count()
    assert not retry_weather_feed(access, feed.pk, expected_generation=1, now=AS_OF)
    assert LogEntry.objects.count() == before
    feed.refresh_from_db()
    assert (feed.status, feed.stop_generation) == ("stopped", 2)
    WeatherFeed.objects.filter(pk=feed.pk).update(contract_sha256="b" * 64)
    with transaction.atomic():
        second = ensure_weather_feed(39, 35, feed.timezone, AS_OF + HOUR)
    assert (second.status, second.stop_generation, second.no_data_count) == ("stopped", 2, 0)
    assert not retry_weather_feed(access, feed.pk, expected_generation=2, now=AS_OF + HOUR)
    assert health_count("weather_history_stopped", AS_OF) == 2
    confirm_point_fix(weather.admin)
    assert health_count("weather_history_stopped", AS_OF) == 1
    assert retry_weather_feed(access, second.pk, expected_generation=2, now=AS_OF + HOUR)
    WeatherFeed.objects.filter(pk=second.pk).update(contract_sha256="c" * 64)
    weather.clock.now = AS_OF + DAY
    weather.reconcile()
    third = weather.feeds(plant).get()
    assert third.pk > second.pk
    assert third.status == "active"
    assert (third.opened_at, third.forward_cursor, third.entry_first_day) == (
        weather.clock.now,
        weather.clock.now,
        ANNUAL_FLOOR + DAY,
    )
    assert health_count("weather_history_stopped", weather.clock.now) == 0
    assert WeatherPointSpend.objects.get().entry_calls == 2


@pytest.mark.parametrize("plants", [0, 1, 3])
def test_identical_transport_after_the_last_plant_leaves_or_more_arrive(
    weather: WeatherScenario, plants: int
) -> None:
    weather.clock.now = AS_OF.replace(hour=8)
    shorten_history(weather)
    first = weather.plant()
    feed = weather.feeds(first).get()
    seed_held(first, complete_horizon(ENTRY_START) - {MISSING}, fetched_at=weather.clock.now)
    weather.reconcile()
    weather.slice(feed.pk)
    if plants == 0:
        tenant = first.region.tenant_id
        location = Member(Membership.objects.get(tenant_id=tenant).user), tenant, first.region_id
        assert decide_review(weather.admin, first.region_id, "suspend", reason="Review")
        trash_region(*location)
        restore_region(*location)
        trash_region(*location)
    if plants == 3:
        weather.connect(weather.plant("Other"))
        weather.plant("Later", first=TODAY - 2 * DAY)
    weather.clock.advance(RETENTION + SECOND)
    if plants == 0:
        for _ in range(5):
            purge_expired(weather.clock.now)
    assert Plant.objects.count() == plants
    assert WeatherFeed.objects.get() == feed
    assert WeatherPointSpend.objects.get().entry_calls == 1
    assert (
        WeatherPurchaseAttempt.objects.count()
        == HostedRunRecheck.objects.count()
        == WeatherPointRepairAllowance.objects.count()
        == 1
    )
    weather.reconcile()
    weather.slice(feed.pk)
    publication_order = (
        Model.ICON_GLOBAL,
        Model.GFS_GLOBAL,
        Model.ECMWF_AIFS025_SINGLE,
        Model.ECMWF_IFS025,
    )
    pending = sorted(
        complete_horizon(ENTRY_START, weather.clock.now.date() - DAY)
        - complete_horizon(ENTRY_START),
        key=lambda key: (key.first_hour, publication_order.index(key.model)),
        reverse=True,
    )
    sent = [request_key(r) for _, r in weather.requests]
    assert sent[0] == MISSING
    assert len(sent) == 21
    assert sent[1:] == pending[:20]
    assert charged(feed) == 1
    assert weather.feeds(weather.plant("New approval")).get() == feed
    assert allowance_used(AS_OF) == 1


@pytest.mark.parametrize("finish", ["expiry", "handoff", "sweep"])
def test_retiring_a_contract_preserves_the_pending_debit_and_delay(
    weather: WeatherScenario, finish: str
) -> None:
    plant = weather.plant()
    previous = weather.feeds(plant).get()
    token = uuid4()
    month = TODAY.replace(day=1)
    WeatherFeed.objects.update(
        status="collecting", lease_token=token, lease_expires_at=AS_OF + LEASE
    )
    item = delivery_items(previous, AS_OF)[0]
    reserved = reserve_weather_call(previous.pk, token, item, now=lambda: AS_OF)
    assert isinstance(reserved, ReservedCall)
    attempt = WeatherPurchaseAttempt.objects.get()
    assert charged(previous) == 1
    WeatherFeed.objects.update(
        contract_sha256="c" * 64, next_attempt_at=AS_OF + HOUR, repair_limit_month=month
    )
    with transaction.atomic():
        successor = ensure_weather_feed(39, 35, previous.timezone, AS_OF)
    assert successor.pk != previous.pk
    assert (successor.pending_attempt_token, successor.pending_attempt_bucket) == (
        attempt.token,
        "entry",
    )
    assert successor.next_attempt_at == successor.next_work_at == AS_OF + HOUR
    assert successor.repair_limit_month == month
    if finish == "expiry":
        assert expire_weather_claim(attempt.pk, clock=lambda: attempt.claim_expires_at)
    elif finish == "handoff":
        with pytest.raises(RequestNotSentError):
            arm_history(previous.pk, token, item, reserved, lambda: AS_OF, lambda: True)
    else:
        from pyracast.method_forecasts.weather_history_reconcile import reconcile_weather_feeds

        reconcile_weather_feeds(attempt.claim_expires_at)
    weather.clock.now = AS_OF + LEASE
    weather.reconcile()
    weather.reconcile()
    successor.refresh_from_db()
    assert successor.pending_attempt_token is None
    assert charged(successor) == history_calls() == 0
    assert len(weather.requests) == 0


def test_plant_panel_exposes_only_local_coverage_and_links_each_exhausted_guard(
    weather: WeatherScenario,
) -> None:
    from pyracast.method_forecasts.weather_history_progress import weather_history_progress

    plant = weather.plant()
    weather.connect(plant)
    feed = weather.feeds(plant).get()
    before = weather_history_progress(plant, AS_OF)
    assert (before.ready, before.total) == (0, 1984)
    seed_calls(month=TODAY.replace(day=1), calls=10000)
    assert weather.publish() == []
    for entry, repair, expected in (
        (False, None, "month_limit"),
        (True, None, "entry_limit"),
        (False, TODAY.replace(day=1), "repair_limit"),
    ):
        WeatherFeed.objects.filter(pk=feed.pk).update(
            entry_limit_reached=entry, repair_limit_month=repair
        )
        status = weather_history_progress(plant, AS_OF)
        assert (status.state, status.ready, status.total) == (expected, 0, 1984)
        for language in ("en", "tr"):
            page = weather.page(plant, language)
            assert 'href="/admin/settings/#weather-history"' in page
            assert 'value="retry_weather_feed"' not in page
    assert history_calls() == 10000
    assert weather.requests == []


def test_missing_approval_hook_and_incomplete_retry_cannot_change_state(
    weather: WeatherScenario,
) -> None:
    from pyracast.plants.approval import approve_region as approve

    plant = weather.plant(approved=False)
    without_hook: Any = partial(approve, weather.admin, plant.region_id, AS_OF)
    with pytest.raises(TypeError, match="on_approved"):
        without_hook(verified_market_code=False)
    plant.region.refresh_from_db()
    assert plant.region.status == "pending"
    assert not WeatherFeed.objects.exists()
    assert (
        weather.client.post("/admin/settings/", {"action": "retry_weather_feed"}).status_code == 400
    )
    assert weather.requests == []

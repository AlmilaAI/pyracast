from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any

import httpx
import pytest
from django.db import connection, connections, transaction

from pyracast.background.deadlines import LEASE
from pyracast.hosted_weather.models import MorningOpportunity, WeatherFeed
from pyracast.method_forecasts import morning_opportunities as collection
from pyracast.method_forecasts import runtime
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.method_forecasts.morning_schedule import (
    morning_opportunity_open,
    schedule_morning_opportunities,
)
from pyracast.method_forecasts.weather_feeds import ensure_weather_feed
from pyracast.notifications.reminder_slot import method_waiting
from pyracast.openmeteo.access import access_for
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.plants.models import MethodIssue
from tests.support.hosted_weather import POINT
from tests.support.late_morning import SECOND, SEND, plant_at_the_same_point, reminder
from tests.support.morning import (
    CATCH_UP,
    DAY,
    GATE_ICON,
    ICON,
    MINUTE,
    REFERENCE,
    TICK,
    TOMORROW,
    WINDOW,
    Morning,
    hold_run,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("paid_road_only"),
]


def test_a_busy_opportunity_defers_private_work_before_the_lease(morning: Morning) -> None:
    morning_version(morning)
    start = SEND
    morning.cycle(start, deliver=False)
    row = MorningOpportunity.objects.get()
    lease = collection._claim(row.pk)
    assert lease
    runtime.deliver_method_issue(
        morning.job().pk, wait=lambda _: pytest.fail("Single worker blocked")
    )
    job = morning.job()
    assert (job.status, job.attempts, job.started_check_at, job.last_error, job.available_at) == (
        "pending",
        0,
        None,
        "",
        start + TICK,
    )
    assert method_waiting(reminder(start), job.plant_id, start)
    runtime._yield_busy(job.pk, start + SECOND)
    assert morning.job().available_at == start + TICK
    morning.now = job.available_at
    waits = []

    def finish(delay: float) -> None:
        assert not connection.in_atomic_block
        waits.append(delay)
        lease.row.outcomes = {}
        collection._snapshot(lease.row, POINT, ())
        collection._seal(lease)

    runtime.deliver_method_issue(job.pk, wait_budget=SECOND, wait=finish)
    assert waits == [0.25]
    assert not morning.received
    assert morning.checks().get().check_at == WINDOW[-1]


@pytest.mark.parametrize("mode", ["wrong", "invalid"])
def test_access_failure_seals_and_releases_live_priority(morning: Morning, mode: str) -> None:
    def invalid() -> None:
        raise OpenMeteoError("invalid_api_key", retryable=False)

    morning.monkeypatch.setattr(
        collection,
        "configured_access",
        invalid if mode == "invalid" else lambda: access_for("", production=False),
    )
    schedule_morning_opportunities(REFERENCE)
    row = MorningOpportunity.objects.get()
    collection.deliver_morning_opportunity(row.pk)
    assert not morning_opportunity_open(REFERENCE, REFERENCE + DAY)
    row.refresh_from_db()
    assert row.status == "sealed"
    assert row.outcomes == {
        "access": "invalid_api_key" if mode == "invalid" else "paid_mode_required"
    }
    assert not morning.received


def test_expired_opportunity_after_midnight_finishes_without_spending(morning: Morning) -> None:
    schedule_morning_opportunities(REFERENCE)
    row = MorningOpportunity.objects.get()
    assert collection._claim(row.pk)
    morning.now += DAY
    collection.deliver_morning_opportunity(row.pk)
    collection.deliver_morning_opportunity(row.pk)
    row.refresh_from_db()
    assert (row.status, row.attempts, row.snapshot_at) == (
        "sealed",
        2,
        WINDOW[1] - timedelta(microseconds=1),
    )
    assert not morning.received
    assert not morning_opportunity_open(morning.now, morning.now + DAY)


@pytest.mark.parametrize("fault", ["access", "view"])
def test_private_preparation_failure_counts_one_retry(morning: Morning, fault: str) -> None:
    morning_version(morning)
    morning.cycle(REFERENCE, deliver=False)

    def fail(*args: object, **kwargs: object) -> None:
        if fault == "access":
            raise OpenMeteoError("provider_request_failed", retryable=True)
        raise ValueError

    morning.monkeypatch.setattr(
        collection if fault == "access" else runtime,
        "configured_access" if fault == "access" else "ensure_sealed_opportunity",
        fail,
    )
    runtime.deliver_method_issue(morning.job().pk)
    job = morning.job()
    assert (job.status, job.attempts, job.started_check_at, job.last_error) == (
        "retry",
        1,
        REFERENCE,
        "provider_request_failed" if fault == "access" else "method_error",
    )
    assert not morning.received


def test_private_claim_rechecks_the_clock_after_reading_the_view(morning: Morning) -> None:
    morning_version(morning)
    morning.cycle(WINDOW[1] - SECOND, deliver=False)
    claim = runtime._claim

    def cross(*args: Any, **kwargs: Any) -> object:
        morning.now = WINDOW[1] + SECOND
        return claim(*args, **kwargs)

    morning.monkeypatch.setattr(runtime, "_claim", cross)
    runtime.deliver_method_issue(morning.job().pk)
    assert morning.checks().get().check_at == WINDOW[1]
    assert set(morning.rows().values_list("inputs__as_of", flat=True)) == {morning.now.isoformat()}
    assert len(morning.received) == 4
    assert not MorningOpportunity.objects.get(check_at=WINDOW[1]).paid_budget_spent


def test_compute_interruption_reuses_the_sealed_weather(morning: Morning) -> None:
    def interrupt() -> None:
        if morning.rows().exists():
            raise SystemExit

    morning_version(morning, before_return=interrupt)
    with pytest.raises(SystemExit):
        morning.cycle(REFERENCE + TICK)
    job = morning.job()
    assert (job.status, job.attempts) == ("running", 1)
    assert job.check_retry
    first = MorningOpportunity.objects.get()
    morning_version(morning)
    morning.cycle(morning.now + LEASE)
    assert morning.rows().count() == 3
    assert set(morning.rows().values_list("inputs__as_of", flat=True)) == {
        (REFERENCE + TICK).isoformat()
    }
    assert len(morning.received) == 4
    assert first.status == "sealed"


def test_later_history_can_be_shared_without_a_second_gate_purchase(morning: Morning) -> None:
    plant_at_the_same_point(morning)
    morning_version(morning)
    schedule_morning_opportunities(REFERENCE)
    collection.deliver_morning_opportunity(MorningOpportunity.objects.get().pk)
    added = hold_run(ICON, GATE_ICON - DAY, REFERENCE.replace(hour=8, minute=0))
    morning.cycle(CATCH_UP[-2], deliver=False)

    def consume(job_id: int) -> None:
        try:
            runtime.deliver_method_issue(job_id)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as workers:
        list(workers.map(consume, MethodSlotJob.objects.values_list("pk", flat=True)))
    row = MorningOpportunity.objects.get(check_at=CATCH_UP[-2])
    assert not row.paid_budget_spent
    assert row.weather_ids is not None
    assert added in row.weather_ids
    assert len(morning.received) == 4
    views = list(
        MethodIssue.objects.filter(target_date=TOMORROW).values_list(
            "inputs__weather_ids", flat=True
        )
    )
    assert len(views) == 2
    assert views[0] == views[1]
    assert added in views[0]


def test_stopped_history_and_profile_rollover_preserve_the_first_opening(morning: Morning) -> None:
    WeatherFeed.objects.update(
        status="stopped",
        stop_reason="processing_failed",
        stop_generation=1,
        stopped_at=REFERENCE,
        next_work_at=None,
        next_work_tier=None,
    )
    morning.now = WINDOW[-1] + TICK
    morning.transport(lambda _: httpx.Response(503))
    schedule_morning_opportunities(morning.now)
    collection.deliver_morning_opportunity(MorningOpportunity.objects.get().pk)
    assert len(morning.received) == 5
    earlier = MorningOpportunity.objects.get(check_at=CATCH_UP[0])
    morning.now = CATCH_UP[0] - 10 * MINUTE
    # Simulate the profile installed by a deploy after the window.
    for module in ("morning_schedule", "weather_feeds", "weather_history_state"):
        morning.monkeypatch.setattr(
            f"pyracast.method_forecasts.{module}.feed_contract_sha256", lambda mode: "a" * 64
        )
    with transaction.atomic():
        ensure_weather_feed(39, 35, "Europe/Istanbul", morning.now)
        ensure_weather_feed(39, 37, "Europe/Istanbul", morning.now)
    schedule_morning_opportunities(morning.now)
    earlier.refresh_from_db()
    assert earlier.status == "superseded"
    morning.now = CATCH_UP[0]
    schedule_morning_opportunities(morning.now)
    due = MorningOpportunity.objects.get(status="pending")
    assert (float(due.longitude), due.check_at, due.feed_contract_sha256) == (
        35,
        morning.now,
        "a" * 64,
    )
    morning.transport()
    collection.deliver_morning_opportunity(due.pk)
    assert len(morning.received) == 4
    morning.now = REFERENCE + DAY
    schedule_morning_opportunities(morning.now)
    assert set(
        MorningOpportunity.objects.filter(status="pending").values_list("longitude", flat=True)
    ) == {35, 37}


@pytest.mark.parametrize(("status", "requests"), [(403, 1), (503, 1), (403, 4)])
def test_a_late_refusal_cannot_change_an_earlier_check(
    morning: Morning, status: int, requests: int
) -> None:
    morning.now = WINDOW[1] - TICK
    schedule_morning_opportunities(morning.now)
    row = MorningOpportunity.objects.get()

    def reject(request: httpx.Request) -> httpx.Response:
        if len(morning.received) < requests:
            return weather(request)
        morning.now = WINDOW[1] + SECOND
        return httpx.Response(status, headers={"Retry-After": "300"})

    morning.transport(reject)
    collection.deliver_morning_opportunity(row.pk)
    row.refresh_from_db()
    assert row.snapshot_at == WINDOW[1] - timedelta(microseconds=1)
    assert row.outcomes == {}
    assert row.blocked_until is None
    assert len(morning.received) == requests
    schedule_morning_opportunities(morning.now)
    following = MorningOpportunity.objects.get(check_at=WINDOW[1])
    if status == 403:
        assert following.outcomes == {"access": "provider_access_denied"}
    else:
        assert following.blocked_until == morning.now + 5 * MINUTE


def test_a_failed_opening_does_not_hide_the_rest_of_the_batch(morning: Morning) -> None:
    from django.db import IntegrityError

    from pyracast.background.failures import BACK_OFF, Deferrals, ItemsFailedError
    from pyracast.method_forecasts import morning_schedule

    with transaction.atomic():
        for lon in (36, 37):
            ensure_weather_feed(39, lon, "Europe/Istanbul", REFERENCE - DAY)
    manager = MorningOpportunity.objects
    insert = manager.bulk_create

    def store(rows: list[MorningOpportunity], *, ignore_conflicts: bool) -> None:
        if any(row.longitude == 36 for row in rows):
            raise IntegrityError
        insert(rows, ignore_conflicts=ignore_conflicts)

    morning.monkeypatch.setattr(morning_schedule, "PUBLISH_BATCH", 2)
    morning.monkeypatch.setattr(morning_schedule, "DEFERRED", Deferrals(BACK_OFF))
    with morning.monkeypatch.context() as patch:
        patch.setattr(manager, "bulk_create", store)
        with pytest.raises(ItemsFailedError) as result:
            schedule_morning_opportunities(REFERENCE)
    assert result.value.count == 1
    schedule_morning_opportunities(REFERENCE + TICK)
    assert set(manager.values_list("longitude", flat=True)) == {35, 37}
    schedule_morning_opportunities(REFERENCE + BACK_OFF)
    assert set(manager.filter(status="pending").values_list("longitude", flat=True)) == {35, 36, 37}


def test_an_expired_owner_cannot_replace_the_recovered_view(morning: Morning) -> None:
    morning.now = CATCH_UP[-1]
    schedule_morning_opportunities(morning.now)
    row = MorningOpportunity.objects.get()
    with pytest.raises(ValueError, match="has not started"):
        collection._snapshot(row, POINT, ())
    with pytest.raises(ValueError, match="sealed weather view"):
        runtime._attempt(row)

    owner = collection._claim(row.pk)
    assert owner
    with pytest.raises(ValueError, match="no snapshot"):
        collection._seal(owner)
    assert collection._claim(row.pk) is None
    owner.row.outcomes = {}
    collection._snapshot(owner.row, POINT, ())
    morning.now += LEASE + TICK
    added = hold_run(ICON, GATE_ICON, morning.now)
    collection.deliver_morning_opportunity(row.pk)
    saved = MorningOpportunity.objects.values().get()
    assert saved["weather_ids"] == [added]
    with transaction.atomic():
        assert owner.deadline() is None
    collection._seal(owner)
    assert MorningOpportunity.objects.values().get() == saved
    assert not morning.received


def test_a_consumer_cannot_revive_a_collapsed_check(morning: Morning) -> None:
    from pyracast.method_forecasts.morning_schedule import opportunity
    from pyracast.openmeteo.access import Mode

    access = collection.configured_access()
    key = opportunity(POINT, Mode.PAID, "Europe/Istanbul", REFERENCE, REFERENCE)
    morning.now = WINDOW[1]
    assert collection.ensure_sealed_opportunity(key, access, lambda: 0.0) is None
    assert not MorningOpportunity.objects.exists()
    key.save()
    collection.deliver_morning_opportunity(key.pk)
    key.refresh_from_db()
    assert key.status == "superseded"
    assert collection.ensure_sealed_opportunity(key, access, lambda: 0.0) is None
    assert not morning.received


def test_a_second_held_only_seal_cannot_rewrite_the_first_view(morning: Morning) -> None:
    from pyracast.method_forecasts.morning_schedule import open_check

    schedule_morning_opportunities(morning.now)
    first = MorningOpportunity.objects.get()
    collection.deliver_morning_opportunity(first.pk)
    morning.now = CATCH_UP[0]
    open_check(first, morning.now)
    pk = MorningOpportunity.objects.get(check_at=morning.now).pk
    earlier = collection._claim(pk)
    assert earlier
    assert not earlier.paid
    earlier.row.outcomes = {}
    collection._snapshot(earlier.row, POINT, ())
    morning.now += TICK
    collection.deliver_morning_opportunity(pk)
    collection._seal(earlier)
    saved = MorningOpportunity.objects.get(pk=pk)
    assert saved.snapshot_at == morning.now
    assert saved.attempts == 0
    assert len(morning.received) == 4


@pytest.mark.parametrize("status", [403, 503])
def test_reclaim_preserves_the_original_refusal_or_point_delay(
    morning: Morning, status: int
) -> None:
    from pyracast.hosted_weather.contracts import contract_sha256
    from pyracast.hosted_weather.models import WeatherPurchaseAttempt
    from pyracast.openmeteo.access import Mode

    morning.now = CATCH_UP[0]
    schedule_morning_opportunities(morning.now)
    row = MorningOpportunity.objects.get()
    morning.transport(lambda _: httpx.Response(status, headers={"Retry-After": "900"}))

    def stop(lease: collection.OpportunityLease) -> None:
        raise SystemExit

    with morning.monkeypatch.context() as patch:
        patch.setattr(collection, "_seal", stop)
        with pytest.raises(SystemExit):
            collection.deliver_morning_opportunity(row.pk)
    attempt = WeatherPurchaseAttempt.objects.select_related("item").get()
    assert attempt.item.contract_sha256 == contract_sha256(Mode.PAID, ICON.value, "single_run")
    assert attempt.item.contract_sha256 != row.feed_contract_sha256
    morning.now += LEASE + TICK
    collection.deliver_morning_opportunity(row.pk)
    row.refresh_from_db()
    assert (row.status, row.attempts, row.paid_budget_spent) == ("sealed", 2, True)
    assert len(morning.received) == 1
    assert row.runs
    actual = {(r["member"], r["outcome"]) for r in row.runs}
    if status == 403:
        assert (ICON, "key_refused") in actual
        assert {outcome for member, outcome in actual if member != ICON} == {"transient"}
    else:
        assert row.blocked_until == attempt.retry_after_until
        assert (ICON, "transient") in actual
        assert {outcome for member, outcome in actual if member != ICON} == {"skipped_retry_after"}


def test_an_unopened_point_reads_only_held_gates_and_an_obsolete_profile_spends_nothing(
    morning: Morning,
) -> None:
    from pyracast.method_forecasts.morning_schedule import opportunity
    from pyracast.openmeteo.access import Mode
    from pyracast.openmeteo.series import Point

    old = opportunity(POINT, Mode.PAID, "Europe/Istanbul", REFERENCE, REFERENCE)
    old.feed_contract_sha256 = "0" * 64
    old.save()
    collection.deliver_morning_opportunity(old.pk)
    old.refresh_from_db()
    assert old.status == "superseded"
    key = opportunity(Point(40, 36), Mode.PAID, old.timezone, REFERENCE, REFERENCE)
    view = collection.ensure_sealed_opportunity(key, collection.configured_access(), lambda: 0.0)
    assert isinstance(view, MorningOpportunity)
    assert view.weather_ids == []
    assert view is key
    assert view._state.adding
    assert MorningOpportunity.objects.count() == 1
    assert not morning.received


def test_a_check_that_moves_twice_leaves_the_job_available_for_dispatch(morning: Morning) -> None:
    morning_version(morning)
    morning.cycle(REFERENCE, deliver=False)
    job = morning.job()
    read = collection.ensure_sealed_opportunity

    def advance(*args: Any, **kwargs: Any) -> object:
        morning.now += 5 * MINUTE
        return read(*args, **kwargs)

    with morning.monkeypatch.context() as patch:
        patch.setattr(runtime, "ensure_sealed_opportunity", advance)
        runtime.deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert (job.status, job.attempts, job.started_check_at) == ("pending", 0, None)
    assert not morning.received
    assert morning.now == WINDOW[2]
    morning.cycle(morning.now)
    assert morning.checks().get().check_at == WINDOW[2]
    assert len(morning.received) == 4


@pytest.mark.parametrize("record", ["_configuration", "latest_site_facts"])
def test_a_newly_eligible_job_rechecks_the_point_before_claiming(
    morning: Morning, record: str
) -> None:
    morning_version(morning)
    morning.cycle(REFERENCE, deliver=False)
    job = morning.job()
    read = getattr(runtime, record)
    seen: list[int] = []

    def arriving(*args: Any, **kwargs: Any) -> object:
        if seen:
            return read(*args, **kwargs)
        seen.append(job.pk)
        return None

    morning.monkeypatch.setattr(runtime, record, arriving)
    runtime.deliver_method_issue(job.pk)
    assert seen == [job.pk]
    assert morning.checks().count() == 1
    assert morning.rows().count() == 3
    assert len(morning.received) == 4


def test_point_publication_failure_still_lets_a_private_job_collect_due_weather(
    morning: Morning,
) -> None:
    from dramatiq.brokers.stub import StubBroker

    from pyracast.method_forecasts import scheduler
    from pyracast.orchestration.kinds import METHOD_ISSUE, MORNING_WEATHER

    def unavailable(at: object) -> None:
        raise RuntimeError

    morning_version(morning)
    morning.monkeypatch.setattr(scheduler, "pending_morning_opportunity_ids", unavailable)
    broker = StubBroker()
    try:
        result = scheduler.dispatch_method_issues(
            MORNING_WEATHER.make_actor(broker), METHOD_ISSUE.make_actor(broker), morning.now
        )
        assert (result.published, result.error) == (1, "RuntimeError")
        assert broker.queues[METHOD_ISSUE.queue].qsize() == 1
    finally:
        broker.close()
    runtime.deliver_method_issue(morning.job().pk)
    assert len(morning.received) == 4
    assert MorningOpportunity.objects.get().status == "sealed"
    assert morning.rows().count() == 3


@pytest.mark.parametrize("step", ["reconcile_weather_availability", "sweep_expired_weather_claims"])
def test_a_failing_weather_recovery_step_still_lets_the_morning_forecast_issue(
    morning: Morning, step: str
) -> None:
    from dramatiq.brokers.stub import StubBroker

    from pyracast.method_forecasts import scheduler
    from pyracast.orchestration.kinds import METHOD_ISSUE, MORNING_WEATHER

    def fail() -> None:
        raise RuntimeError

    morning_version(morning)
    morning.monkeypatch.setattr(scheduler, step, fail)
    broker = StubBroker()
    try:
        result = scheduler.dispatch_method_issues(
            MORNING_WEATHER.make_actor(broker), METHOD_ISSUE.make_actor(broker), morning.now
        )
        assert (result.published, result.error) == (2, "RuntimeError")
    finally:
        broker.close()
    runtime.deliver_method_issue(morning.job().pk)
    assert morning.rows().count() == 3


@pytest.mark.parametrize("stage", ["window", "handover", "final"])
def test_a_lost_private_claim_preserves_the_paid_point_check(morning: Morning, stage: str) -> None:
    def crash() -> None:
        raise SystemExit

    morning_version(morning, before_return=crash)
    check = CATCH_UP[-1] if stage == "final" else WINDOW[-1]
    with pytest.raises(SystemExit):
        morning.cycle(check + TICK)
    job = morning.job()
    assert (job.status, job.attempts, job.check_retry) == ("running", 1, None)
    paid = MorningOpportunity.objects.values().get()
    assert paid["all_gates_settled"]
    assert len(morning.received) == 4
    morning_version(morning)
    if stage == "handover":
        morning.cycle(CATCH_UP[0] + TICK)
        job.refresh_from_db()
        assert (job.phase, job.status, job.available_at) == ("window", "retry", CATCH_UP[1])
        assert not morning.rows().exists()
        morning.cycle(job.available_at)
        expected = CATCH_UP[1]
    else:
        morning.cycle(check + TICK + LEASE)
        expected = check
    assert morning.checks().get().check_at == expected
    assert morning.job().status == "succeeded"
    assert MorningOpportunity.objects.values().get(pk=paid["id"]) == paid
    assert len(morning.received) == 4


def test_a_slow_private_delivery_leaves_the_next_point_budget_intact(morning: Morning) -> None:
    from tests.support.late_morning import Provider

    morning_version(morning)
    start = WINDOW[1] - 40 * SECOND
    morning.cycle(start, deliver=False)
    provider = Provider(morning, answer_takes=41 * SECOND)
    runtime.deliver_method_issue(
        morning.job().pk, monotonic=lambda: (morning.now - start).total_seconds()
    )
    following = MorningOpportunity.objects.get(check_at=WINDOW[1])
    assert (following.status, following.paid_budget_spent, following.attempts) == (
        "pending",
        False,
        0,
    )
    assert morning.job().attempts == 0
    assert len(provider.requests) == 1
    provider.answer_takes = timedelta()
    collection.deliver_morning_opportunity(following.pk)
    following.refresh_from_db()
    assert following.all_gates_settled
    assert len({request.url.params["models"] for request in provider.requests}) == 4
    runtime.deliver_method_issue(morning.job().pk)
    assert morning.checks().get().check_at == WINDOW[1]
    assert len(provider.requests) == 4


def test_joined_morning_delay_reaches_the_view_and_the_private_job(morning: Morning) -> None:
    from threading import Event

    from tests.support.morning import is_gate

    morning_version(morning)
    morning.cycle(WINDOW[1] - TICK, deliver=False)
    first = MorningOpportunity.objects.get()
    entered, release = Event(), Event()

    def answer(request: httpx.Request) -> httpx.Response:
        if is_gate(request, ICON):
            entered.set()
            assert release.wait(10)
            return httpx.Response(503, headers={"Retry-After": "600"})
        return weather(request)

    def buy() -> None:
        try:
            collection.deliver_morning_opportunity(first.pk)
        finally:
            connections.close_all()

    morning.transport(answer)
    with ThreadPoolExecutor(1) as worker:
        purchase = worker.submit(buy)
        try:
            assert entered.wait(10)
            morning.now = WINDOW[1]
            schedule_morning_opportunities(morning.now)
            following = MorningOpportunity.objects.get(check_at=WINDOW[1])

            def join(delay: float) -> None:
                assert not connection.in_atomic_block
                release.set()
                purchase.result(timeout=10)

            collection.deliver_morning_opportunity(following.pk, wait=join)
        finally:
            release.set()
        purchase.result(timeout=10)

    following.refresh_from_db()
    assert len(morning.received) == 4
    assert following.blocked_until == WINDOW[1] + 10 * MINUTE
    runtime.deliver_method_issue(morning.job().pk)
    assert morning.job().requests_blocked_until == following.blocked_until


def test_clamping_keeps_model_failures_before_access_was_refused(morning: Morning) -> None:
    from pyracast.forecast_method.contract import Member
    from pyracast.method_forecasts import fetching
    from pyracast.method_forecasts.gate import gate_run
    from tests.support.morning import is_gate

    morning.now = WINDOW[1] - TICK
    schedule_morning_opportunities(morning.now)
    row = MorningOpportunity.objects.get()
    run = fetching.Fetches.run

    def cross(buyer: fetching.Fetches) -> tuple[fetching.RunCheck, ...]:
        checks = run(buyer)
        morning.now = WINDOW[1]
        return checks

    morning.monkeypatch.setattr(fetching.Fetches, "run", cross)
    morning.transport(lambda req: httpx.Response(503 if is_gate(req, ICON) else 403))
    collection.deliver_morning_opportunity(row.pk)
    row.refresh_from_db()
    assert row.snapshot_at == WINDOW[1] - timedelta.resolution
    ifs = gate_run(Member.IFS025, REFERENCE)
    assert row.outcomes == {
        f"{ICON.value}/{GATE_ICON.isoformat()}": "provider_request_failed",
        f"{Member.IFS025.value}/{ifs.isoformat()}": "provider_access_denied",
        "access": "provider_access_denied",
    }
# Run once beside this change.

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from functools import partial

import httpx
import pytest

from pyracast import update_clock
from pyracast.background.deadlines import LEASE
from pyracast.forecast_method.contract import Member, MethodOutput
from pyracast.hosted_weather.models import HostedRun, MorningOpportunity, WeatherService
from pyracast.method_forecasts import issue, morning_opportunities, runtime
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.inputs import Prepared
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.notifications.preparation import compose
from pyracast.orchestration.delivery_health import Window, delivery_health
from pyracast.orchestration.fault_observation import observation
from pyracast.orchestration.standing_faults import record, standing_since
from pyracast.plants.models import MethodIssue
from tests.support import morning as morning_support
from tests.support.late_morning import (
    FINAL,
    LAST_LABEL_DEADLINE,
    LATE,
    SECOND,
    ComputeClock,
    Provider,
    assert_labelled_by_their_weather,
    assert_labels_never_decrease,
    catch_up_job,
    fail_access_once,
    plant_at_the_same_point,
    reminder,
    retry_after_a_minute,
    stop,
    unavailable,
    used_weather,
)
from tests.support.method_issues import for_days, pending_slot
from tests.support.morning import (
    AFTER,
    CATCH_UP,
    DAY,
    DAYS,
    GFS,
    ICON,
    MINUTE,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    WINDOW,
    Morning,
    hold_run,
    is_gate,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning
from tests.support.weather_loads import verified_absence

pytestmark = pytest.mark.django_db(transaction=True)
QUEUE_DELAY = timedelta(seconds=45)


@pytest.mark.parametrize("single_check", [False, True])
def test_a_late_final_window_claim_still_requests_and_issues(
    morning: Morning, single_check: bool
) -> None:
    morning_version(morning)
    at = WINDOW[2] if single_check else WINDOW[-1]
    if single_check:
        morning.monkeypatch.setattr(update_clock, "WINDOW_CHECKS_UTC", (time(5, 50, tzinfo=UTC),))
    else:
        morning.transport(lambda _: httpx.Response(503))
        for check in WINDOW[:-1]:
            morning.cycle(check + TICK)
    morning.transport()
    morning.cycle(at + QUEUE_DELAY)
    assert len(morning.received) == len(Member)
    assert list(morning.rows().values_list("status", flat=True)) == ["issued"] * 3
    assert morning.checks().get(check_at=at).started_at == at + QUEUE_DELAY


def test_a_late_final_catch_up_claim_still_checks(morning: Morning) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.transport(
        lambda request: verified_absence(request) if is_gate(request, ICON) else weather(request)
    )
    for at in (*WINDOW, *CATCH_UP[:-1]):
        morning.cycle(at + TICK)
    morning.transport()
    at = CATCH_UP[-1]
    morning.cycle(at + QUEUE_DELAY)
    assert len(morning.received) == 1
    assert is_gate(morning.received[0], ICON)
    assert morning.checks().get(check_at=at).started_at == at + QUEUE_DELAY


def test_a_morning_still_computing_at_local_midnight_stores_nothing(morning: Morning) -> None:
    midnight = REFERENCE.replace(hour=21, minute=0)

    def cross_midnight() -> None:
        morning.now = midnight + TICK

    morning_version(morning, before_return=cross_midnight)
    morning.hold_previous()
    for member in Member:
        hold_run(member, gate_run(member, REFERENCE), FINAL)
    pending_slot(morning.plant, REFERENCE)

    morning.cycle(midnight - TICK)

    job = morning.job()
    assert (job.status, job.last_error) == ("stale", "superseded")
    assert morning.now == midnight + TICK
    assert not morning.received
    assert not morning.rows().exists()
    assert not morning.checks().exists()


@pytest.mark.parametrize("single_check", [False, True])
@pytest.mark.parametrize("before_catch_up", [False, True])
@pytest.mark.usefixtures("paid_road_only")
def test_a_window_claim_requests_once_and_issues_every_day_with_the_held_fallback(
    morning: Morning, single_check: bool, before_catch_up: bool
) -> None:
    morning_version(morning)
    morning.hold_previous()
    for member in set(Member) - {GFS}:
        hold_run(member, gate_run(member, REFERENCE), REFERENCE)
    if single_check:
        morning.monkeypatch.setattr(update_clock, "WINDOW_CHECKS_UTC", (time(5, 50, tzinfo=UTC),))
    pending_slot(morning.plant, REFERENCE)
    morning.transport(verified_absence)

    morning.cycle(CATCH_UP[0] + (-TICK if before_catch_up else TICK))

    label = REFERENCE if before_catch_up else CATCH_UP[0]
    assert len(morning.received) == 1
    assert list(morning.rows().values_list("target_date", "slot_at", "status")) == [
        (day, label, "issued") for day in DAYS
    ]
    tomorrow = morning.rows().get(target_date=TOMORROW)
    assert (
        tomorrow.inputs["target_runs"][GFS]["initialised_at"]
        == gate_run(GFS, REFERENCE - DAY).isoformat()
    )
    assert (morning.job().phase, morning.job().available_at) == (
        "catch_up",
        CATCH_UP[0 if before_catch_up else 1],
    )


@pytest.mark.parametrize(
    "claim_at",
    [LAST_LABEL_DEADLINE + TICK, REFERENCE.replace(hour=14, minute=0)],
    ids=["after-cutoff", "afternoon"],
)
def test_a_catch_up_missed_in_downtime_runs_its_final_check_late_once(
    morning: Morning, claim_at: datetime
) -> None:
    morning_version(morning)
    morning.hold_previous()
    Provider(morning, answer_takes=TICK)
    job = catch_up_job(morning, CATCH_UP[-2])

    morning.cycle(claim_at)

    assert 0 < len(morning.received) <= len(Member)
    check = morning.checks().get()
    assert (check.check_at, check.started_at) == (FINAL, claim_at)
    rows = morning.rows()
    assert sorted(rows.values_list("target_date", flat=True)) == [TOMORROW, AFTER]
    assert_labelled_by_their_weather(rows, claim_at + TICK)
    requested = len(morning.received)
    deliver_method_issue(job.pk)
    morning.cycle(claim_at + 30 * SECOND)
    assert len(morning.received) == requested
    assert morning.checks().count() == 1
    assert morning.job().status == "succeeded"
    assert_labels_never_decrease(morning)


def test_an_interrupted_late_final_check_is_recorded_from_held_weather_without_a_request(
    morning: Morning,
) -> None:
    morning_version(morning)
    morning.hold_previous()
    provider = Provider(morning, stop)
    catch_up_job(morning, CATCH_UP[-2])
    with pytest.raises(SystemExit):
        morning.cycle(LATE)
    assert len(provider.requests) == 1
    provider.answer = weather
    reclaimed = LATE + LEASE
    morning.cycle(reclaimed)
    morning.cycle(reclaimed + 30 * SECOND)
    assert len(provider.requests) == 1
    check = morning.checks().get()
    assert (check.check_at, check.started_at) == (FINAL, LATE)
    assert not any(run["requested"] for run in check.runs)
    rows = morning.rows()
    assert list(rows.values_list("target_date", flat=True)) == [TOMORROW]
    assert_labelled_by_their_weather(rows, reclaimed)
    assert morning.job().status == "succeeded"


def test_a_store_that_locks_after_lease_expiry_leaves_the_job_for_reclaim(
    morning: Morning,
) -> None:
    started = WINDOW[-1] + TICK
    expiry = started + LEASE

    def approach_expiry() -> None:
        morning.now = expiry - TICK

    morning_version(morning, before_return=approach_expiry)
    lock = runtime.Scope.lock

    def lock_after_expiry(
        scope: runtime.Scope,
        verify: tuple[runtime.Lease, runtime.CheckAttempt | tuple[int, ...]] | None = None,
        *,
        nowait: bool = False,
    ) -> MethodSlotJob | None:
        job = lock(scope, verify, nowait=nowait)
        if job is not None and job.status == "running":
            morning.now = expiry + TICK
        return job

    morning.monkeypatch.setattr(runtime.Scope, "lock", lock_after_expiry)
    morning.cycle(started)

    assert not morning.rows().exists()
    assert not morning.checks().exists()
    job = morning.job()
    assert (job.status, job.lease_expires_at) == ("running", expiry)


def test_plants_at_one_point_share_a_partial_run_within_each_check(morning: Morning) -> None:
    plant_at_the_same_point(morning)
    morning_version(morning)

    def partial_gfs(request: httpx.Request) -> httpx.Response:
        if is_gate(request, GFS):
            morning.now += TICK
            return weather(request, missing=9)
        return weather(request)

    for at in WINDOW[:2]:
        morning.transport(partial_gfs)
        morning.cycle(at + TICK)
        assert sum(is_gate(request, GFS) for request in morning.received) == 1
    assert (
        MethodSlotJob.objects.filter(slot_at=REFERENCE, methodcheck__check_at=WINDOW[1]).count()
        == 2
    )


def test_plants_at_one_point_share_a_stored_partial_run_of_the_late_final_check(
    morning: Morning,
) -> None:
    plant_at_the_same_point(morning)
    morning_version(morning)
    morning.hold_previous()
    morning.transport(
        lambda request: weather(request, missing=33) if is_gate(request, GFS) else weather(request)
    )
    for at in (LATE, LATE + 30 * SECOND, LATE + 30 * MINUTE):
        morning.cycle(at)
    assert sum(is_gate(request, GFS) for request in morning.received) == 1
    assert MethodSlotJob.objects.filter(slot_at=REFERENCE, methodcheck__check_at=FINAL).count() == 2


@pytest.mark.usefixtures("paid_road_only")
def test_a_lost_answer_is_shared_by_both_plants(morning: Morning) -> None:
    plant_at_the_same_point(morning)
    morning_version(morning)
    morning.hold_previous()
    lost: list[httpx.Request] = []

    def lose_the_first_gfs_answer(request: httpx.Request) -> httpx.Response:
        if is_gate(request, GFS) and not lost:
            lost.append(request)
            raise httpx.ReadTimeout("The answer was lost", request=request)
        return weather(request)

    morning.transport(lose_the_first_gfs_answer)
    for at in (LATE, LATE + 30 * SECOND, LATE + 30 * MINUTE, LATE.replace(hour=14)):
        morning.cycle(at)
    assert sum(is_gate(request, GFS) for request in morning.received) == 1
    views = list(
        MethodIssue.objects.filter(target_date=TOMORROW).values_list(
            "inputs__as_of", "inputs__weather_ids"
        )
    )
    assert len(views) == 2
    assert views[0] == views[1]
    assert MethodSlotJob.objects.filter(slot_at=REFERENCE, methodcheck__check_at=FINAL).count() == 2


@pytest.mark.usefixtures("paid_road_only")
def test_a_calculation_retry_keeps_the_failed_checks_observations(morning: Morning) -> None:
    morning_version(morning)
    morning.hold_previous()
    started = WINDOW[-1] + TICK

    def unavailable(request: httpx.Request) -> httpx.Response:
        if not is_gate(request, ICON):
            return weather(request)
        if morning.now == started:
            morning.now = WINDOW[-1]
            return httpx.Response(503)
        return verified_absence(request)

    morning.transport(unavailable)
    for at in WINDOW[:-1]:
        morning.cycle(at + TICK)
    forecast = issue.forecast

    def fail_today(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        inputs = for_days(prepared, asked)
        if inputs.target_days == (TODAY,):
            raise ValueError("Forecast calculation failed")
        return forecast(calculation, prepared, asked)

    with morning.monkeypatch.context() as calculation:
        calculation.setattr(issue, "forecast", fail_today)
        morning.cycle(started)
    assert list(morning.rows().values_list("target_date", flat=True)) == [TOMORROW, AFTER]
    assert set(morning.rows().values_list("issued_at", flat=True)) == {WINDOW[-1]}
    assert not morning.checks().filter(check_at=WINDOW[-1]).exists()
    before = len(morning.received)
    retry = morning.job()
    assert retry.check_retry is not None
    morning.cycle(retry.available_at)
    assert len(morning.received) == before
    record = morning.checks().get(check_at=WINDOW[-1])
    assert record.started_at == started
    assert {(run["outcome"], run["requested"]) for run in record.runs if run["member"] == ICON} == {
        ("complete", True),
        ("transient", True),
    }
    assert [row["day"] for row in record.issued] == [day.isoformat() for day in DAYS]
    assert record.late_days == []
    assert morning.job().check_retry is None


def test_a_catch_up_that_keeps_failing_ends_failed_and_keeps_the_issued_forecasts(
    morning: Morning,
) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.transport(
        lambda request: verified_absence(request) if is_gate(request, ICON) else weather(request)
    )
    for at in WINDOW:
        morning.cycle(at + TICK)
    issued = list(morning.rows().values_list("pk", "status"))
    assert [status for _, status in issued] == ["issued"] * 3
    assert (morning.job().phase, morning.job().available_at) == ("catch_up", CATCH_UP[0])

    def fail() -> None:
        raise ValueError("Forecast calculation failed")

    morning_version(morning, before_return=fail)
    morning.transport()
    morning.cycle(CATCH_UP[0] + TICK)
    job = morning.job()
    for attempts in range(1, 5):
        assert (job.status, job.last_error, job.attempts) == ("retry", "method_error", attempts)
        morning.cycle(job.available_at)
        job = morning.job()

    assert (job.status, job.last_error, job.attempts) == ("failed", "method_error", 5)
    assert job.check_retry is None
    assert list(morning.rows().values_list("pk", "status")) == issued
    assert list(morning.checks().values_list("check_at", flat=True)) == list(WINDOW)
    assert len(morning.received) == 1
    assert is_gate(morning.received[0], ICON)


def test_a_recovered_catch_up_retry_does_not_flag_the_next_on_time_check(
    morning: Morning,
) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.transport(
        lambda request: (
            verified_absence(request)
            if is_gate(request, ICON) or is_gate(request, GFS)
            else weather(request)
        )
    )
    for at in WINDOW:
        morning.cycle(at + TICK)
    assert (morning.job().phase, morning.job().available_at) == ("catch_up", CATCH_UP[0])

    def fail() -> None:
        raise ValueError("Forecast calculation failed")

    morning_version(morning, before_return=fail)
    morning.transport(
        lambda request: verified_absence(request) if is_gate(request, GFS) else weather(request)
    )
    first_seen = CATCH_UP[0] + TICK
    morning.cycle(first_seen)
    job = morning.job()
    assert (job.status, job.last_error, job.attempts) == ("retry", "method_error", 1)

    lag = timedelta(minutes=5)
    first_window = Window(first_seen, lag)
    first_report = delivery_health(first_seen, lag, window=first_window)
    assert first_report.counts["overdue_method_jobs"] == 1
    record(observation(first_report, first_window), first_seen)
    assert standing_since()["overdue_method_jobs"] == first_seen

    retry_at = job.available_at
    seen_during_retry: list[tuple[int, datetime | None]] = []

    def inspect_during_retry() -> None:
        running_job = morning.job()
        assert (running_job.status, running_job.attempts, running_job.last_error) == (
            "running",
            2,
            "method_error",
        )
        win = Window(retry_at, lag)
        rep = delivery_health(retry_at, lag, window=win)
        record(observation(rep, win), retry_at)
        seen_during_retry.append(
            (rep.counts["overdue_method_jobs"], standing_since().get("overdue_method_jobs"))
        )

    morning_version(morning, before_return=inspect_during_retry)
    morning.cycle(retry_at)
    assert seen_during_retry
    assert all(item == (1, first_seen) for item in seen_during_retry)

    job = morning.job()
    assert (job.status, job.last_error, job.attempts, job.available_at) == (
        "retry",
        "",
        1,
        CATCH_UP[1],
    )
    settled_at = retry_at + MINUTE
    settled_window = Window(settled_at, lag)
    settled_report = delivery_health(settled_at, lag, window=settled_window)
    assert settled_report.counts["overdue_method_jobs"] == 0
    record(observation(settled_report, settled_window), settled_at)
    assert "overdue_method_jobs" not in standing_since()

    next_at = CATCH_UP[1] + TICK
    seen_during_next: list[int] = []

    def inspect_during_next_check() -> None:
        running_job = morning.job()
        assert (running_job.status, running_job.attempts, running_job.last_error) == (
            "running",
            2,
            "",
        )
        seen_during_next.append(delivery_health(next_at, lag).counts["overdue_method_jobs"])

    morning_version(morning, before_return=inspect_during_next_check)
    morning.transport()
    morning.cycle(next_at)
    assert seen_during_next
    assert seen_during_next == [0] * len(seen_during_next)
    assert morning.job().status == "succeeded"


def test_a_reclaim_after_a_service_outage_does_not_blame_late_weather(morning: Morning) -> None:
    morning_version(morning)
    morning.hold_previous()

    def stop(_: httpx.Request) -> httpx.Response:
        raise SystemExit

    morning.transport(stop)
    with pytest.raises(SystemExit):
        morning.cycle(WINDOW[-1] + TICK)
    assert not morning.checks().exists()
    morning.transport()
    morning.cycle(REFERENCE.replace(hour=6, minute=2))
    assert not morning.received
    record = morning.checks().get(check_at=WINDOW[-1])
    assert record.late_days == []
    assert {run["outcome"] for run in record.runs} == {"transient"}


def test_a_reclaimed_final_check_reports_a_partial_provider_run_as_late(morning: Morning) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.transport(
        lambda request: weather(request, missing=33) if is_gate(request, GFS) else weather(request)
    )
    for at in WINDOW[:-1]:
        morning.cycle(at + TICK)
    tomorrow = TOMORROW.isoformat()
    assert [
        (run["outcome"], run["requested"])
        for check in morning.checks()
        for run in check.runs
        if run["member"] == GFS and run["day"] == tomorrow
    ] == [("partial", True)] * len(WINDOW[:-1])
    assert not morning.rows().filter(target_date=TOMORROW).exists()

    def stop(_: httpx.Request) -> httpx.Response:
        raise SystemExit

    morning.transport(stop)
    started = WINDOW[-1] + TICK
    with pytest.raises(SystemExit):
        morning.cycle(started)
    assert len(morning.received) == 1
    assert is_gate(morning.received[0], GFS)
    assert MorningOpportunity.objects.get(check_at=WINDOW[-1]).status == "running"
    assert morning.job().status == "retry"
    assert not morning.checks().filter(check_at=WINDOW[-1]).exists()

    morning.transport()
    morning.cycle(started + LEASE)

    assert not morning.received
    assert morning.rows().get(target_date=TOMORROW).status == "issued"
    record = morning.checks().get(check_at=WINDOW[-1])
    assert [
        (run["outcome"], run["requested"])
        for run in record.runs
        if run["member"] == GFS and run["day"] == tomorrow
    ] == [("partial", False)]
    assert [(row["day"], row["fallbacks"]) for row in record.issued] == [
        (tomorrow, {GFS: "partial"})
    ]
    assert record.late_days == [tomorrow]


def test_a_crash_after_the_last_window_issue_still_catches_up_missing_weather(
    morning: Morning,
) -> None:
    morning_version(morning)
    morning.hold_previous()

    def late_gfs(request: httpx.Request) -> httpx.Response:
        if is_gate(request, GFS) and morning.now < CATCH_UP[0] - 5 * MINUTE:
            return weather(request, missing=33)
        return weather(request)

    morning.transport(late_gfs)
    for at in WINDOW[:-1]:
        morning.cycle(at + TICK)
    assert set(morning.rows().values_list("target_date", flat=True)) == {TODAY, AFTER}

    def stop(*args: object) -> None:
        raise SystemExit

    started = WINDOW[-1] + TICK
    with morning.monkeypatch.context() as worker:
        worker.setattr(runtime, "_finish", stop)
        with pytest.raises(SystemExit):
            morning.cycle(started)
    tomorrow = morning.rows().get(target_date=TOMORROW)
    gate = gate_run(GFS, REFERENCE).isoformat()
    assert tomorrow.inputs["target_runs"][GFS]["initialised_at"] != gate
    morning.cycle(started + LEASE)
    assert (morning.job().phase, morning.job().available_at) == ("catch_up", CATCH_UP[0])
    assert [row["day"] for row in morning.checks().get(check_at=WINDOW[-1]).issued] == [
        TOMORROW.isoformat()
    ]
    morning.cycle(CATCH_UP[0] + TICK)
    latest = morning.rows().get(target_date=TOMORROW, slot_at=CATCH_UP[0])
    assert latest.inputs["target_runs"][GFS]["initialised_at"] == gate


def test_a_reclaimed_check_records_all_days_and_its_paid_weather_observations(
    morning: Morning,
) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.transport(
        lambda request: weather(request, missing=33) if is_gate(request, GFS) else weather(request)
    )

    def stop(*args: object) -> None:
        raise SystemExit

    started = WINDOW[-1] + TICK
    with morning.monkeypatch.context() as worker:
        worker.setattr(runtime, "_finish", stop)
        with pytest.raises(SystemExit):
            morning.cycle(started)
    assert list(morning.rows().values_list("target_date", flat=True)) == [TOMORROW, AFTER]
    assert len(morning.received) == len(Member)

    morning.transport()
    morning.cycle(started + LEASE)

    assert not morning.received
    record = morning.checks().get(check_at=WINDOW[-1])
    assert [row["day"] for row in record.issued] == [day.isoformat() for day in DAYS]
    assert record.issued[1]["fallbacks"] == {GFS: "partial"}
    assert record.late_days == [TOMORROW.isoformat()]
    assert record.started_at == started
    assert {run["member"] for run in record.runs if run["requested"]} == set(Member)
    assert {
        (run["outcome"], run["requested"])
        for run in record.runs
        if run["member"] == GFS and run["day"] == TOMORROW.isoformat()
    } == {("partial", True)}
    assert (morning.job().phase, morning.job().available_at) == ("catch_up", CATCH_UP[0])
    morning.cycle(CATCH_UP[0] + TICK)
    latest = morning.rows().get(target_date=TOMORROW, slot_at=CATCH_UP[0])
    assert (
        latest.inputs["target_runs"][GFS]["initialised_at"] == gate_run(GFS, REFERENCE).isoformat()
    )


def test_slow_provider_failures_leave_time_to_issue_held_forecasts(morning: Morning) -> None:
    morning_version(morning)
    morning.hold_previous()
    for member in (ICON, GFS):
        hold_run(member, gate_run(member, REFERENCE), REFERENCE, missing=9)
    elapsed = 0.0

    def unavailable(_: httpx.Request) -> httpx.Response:
        nonlocal elapsed
        elapsed += 24.0
        return httpx.Response(503)

    morning.transport(unavailable)
    morning.monkeypatch.setattr(
        morning_support,
        "deliver_method_issue",
        partial(runtime.deliver_method_issue, monotonic=lambda: elapsed),
    )
    morning.monkeypatch.setattr(
        morning_support,
        "deliver_morning_opportunity",
        partial(morning_opportunities.deliver_morning_opportunity, monotonic=lambda: elapsed),
    )
    morning.cycle(WINDOW[-1] + TICK)
    assert list(morning.rows().values_list("status", flat=True)) == ["issued"] * 3
    assert (morning.job().attempts, morning.job().last_error) == (0, "")
    assert len(morning.received) == 2
    assert any(
        run["outcome"] == "transient" and not run["requested"]
        for run in morning.checks().get().runs
    )


def test_a_day_with_short_history_can_issue_at_a_later_window_check(morning: Morning) -> None:
    morning_version(morning)
    forecast = issue.forecast

    def require_history(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        inputs = for_days(prepared, asked)
        output = forecast(calculation, prepared, asked)
        if inputs.history:
            return output
        return replace(
            output,
            days=tuple(
                replace(day, status="short_analog_history", hours=())
                if day.day == TOMORROW
                else day
                for day in output.days
            ),
        )

    morning.monkeypatch.setattr(issue, "forecast", require_history)
    morning.cycle(WINDOW[0] + TICK)
    morning.cycle(WINDOW[1] + TICK)
    morning.hold_previous()
    morning.cycle(WINDOW[2] + TICK)
    (tomorrow,) = morning.rows().filter(target_date=TOMORROW)
    assert (tomorrow.status, tomorrow.slot_at, tomorrow.issued_at) == (
        "issued",
        REFERENCE,
        WINDOW[2] + TICK,
    )


def test_a_clock_step_back_does_not_finish_a_check_before_it_started(morning: Morning) -> None:
    started = REFERENCE + 2 * TICK

    def step_back() -> None:
        morning.now = REFERENCE + TICK

    morning_version(morning, before_return=step_back)
    morning.cycle(started)
    record = morning.checks().get()
    assert (record.started_at, record.finished_at) == (started, started)


def crash(*_: object) -> None:
    raise SystemExit


def spent_window(morning: Morning, **values: object) -> MethodSlotJob:
    job = pending_slot(morning.plant, REFERENCE)
    MethodSlotJob.objects.filter(pk=job.pk).update(attempts=5, **values)
    return job


def test_five_interrupted_window_claims_hand_the_morning_to_catch_up(morning: Morning) -> None:
    morning_version(morning)
    morning.hold_previous()
    with morning.monkeypatch.context() as worker:
        worker.setattr(runtime, "_finish", crash)
        for claim in range(5):
            with pytest.raises(SystemExit):
                morning.cycle(REFERENCE + TICK + claim * LEASE)
    assert (morning.job().status, morning.job().attempts) == ("running", 5)
    assert list(morning.rows().values_list("target_date", flat=True)) == [TOMORROW, AFTER]

    morning.cycle(REFERENCE + TICK + 5 * LEASE)

    job = morning.job()
    assert (job.status, job.phase, job.attempts, job.available_at) == (
        "retry",
        "catch_up",
        0,
        CATCH_UP[0],
    )
    assert (job.lease_token, job.check_retry) == (None, None)
    exhausted = morning.rows().get(target_date=TODAY)
    assert (exhausted.status, exhausted.slot_at) == ("attempts_exhausted", REFERENCE)
    requested = len(morning.received)
    morning.cycle(CATCH_UP[0] + TICK)
    assert len(morning.received) == requested
    today = morning.rows().get(target_date=TODAY, slot_at=CATCH_UP[0])
    assert today.status == "issued"
    assert morning.checks().get().check_at == CATCH_UP[0]
    assert_labels_never_decrease(morning)


def test_a_morning_spent_in_its_window_hands_over_to_the_final_check(morning: Morning) -> None:
    morning_version(morning)
    morning.hold_previous()
    spent_window(morning)

    morning.cycle(FINAL + 5 * MINUTE)

    assert len(morning.received) == len(Member)
    assert MorningOpportunity.objects.get(check_at=FINAL).status == "sealed"
    assert list(morning.rows().values_list("target_date", "slot_at", "status")) == [
        (day, REFERENCE, "attempts_exhausted") for day in DAYS
    ]
    job = morning.job()
    assert (job.status, job.phase, job.attempts, job.available_at) == (
        "retry",
        "catch_up",
        0,
        FINAL,
    )
    morning.cycle(FINAL + 5 * MINUTE + 30 * SECOND)
    assert len(morning.received) == len(Member)
    assert list(morning.rows().filter(status="issued").values_list("target_date", "slot_at")) == [
        (day, FINAL) for day in DAYS
    ]
    assert morning.job().status == "succeeded"
    assert_labels_never_decrease(morning)


@pytest.mark.usefixtures("paid_road_only")
def test_a_retry_after_from_the_window_still_blocks_requests_after_the_handover(
    morning: Morning,
) -> None:
    morning_version(morning)
    morning.hold_previous()
    blocked_until = CATCH_UP[0] + 10 * MINUTE
    WeatherService.objects.filter(mode="paid").update(rate_limited_until=blocked_until)
    spent_window(morning, requests_blocked_until=blocked_until)
    morning.cycle(WINDOW[-1] + 10 * MINUTE)
    assert morning.job().available_at == CATCH_UP[0]
    morning.cycle(CATCH_UP[0] + TICK)
    assert not morning.received
    blocked = morning.checks().get(check_at=CATCH_UP[0])
    assert {run["outcome"] for run in blocked.runs} == {"skipped_retry_after"}
    morning.cycle(CATCH_UP[1] + TICK)
    assert len(morning.received) == len(Member)


def test_a_window_spent_on_the_final_check_ends_failed(morning: Morning) -> None:
    morning_version(morning)
    morning.hold_previous()
    retry_after_a_minute(morning)
    morning.monkeypatch.setattr(runtime, "COMPUTE_START_LIMIT", 0.0)
    morning.cycle(LATE)
    for _ in range(4):
        morning.cycle(morning.job().available_at)
    job = morning.job()
    assert (job.status, job.phase, job.last_error) == ("failed", "window", "compute_budget")
    assert 0 < len(morning.received) <= len(Member)
    assert list(morning.rows().values_list("target_date", "status")) == [
        (day, "attempts_exhausted") for day in (TOMORROW, AFTER)
    ]


def first_snapshot_saved(morning: Morning, *, fail_today: bool = False) -> ComputeClock:
    morning_version(morning)
    morning.hold_previous()
    retry_after_a_minute(morning)
    clock = ComputeClock(spent_after_requests=None if fail_today else len(Member))
    clock.install(morning)
    Provider(morning, clock.counted(weather), answer_takes=SECOND)
    catch_up_job(morning, FINAL)
    forecast = issue.forecast

    def fail_on_today(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        inputs = for_days(prepared, asked)
        if inputs.target_days == (TODAY,):
            raise ValueError("Forecast calculation failed")
        return forecast(calculation, prepared, asked)

    with morning.monkeypatch.context() as calculation:
        if fail_today:
            calculation.setattr(issue, "forecast", fail_on_today)
        morning.cycle(LAST_LABEL_DEADLINE - MINUTE)
    clock.elapsed = 0.0
    clock.spent_after_requests = None
    assert len(morning.received) == len(Member)
    assert morning.job().status == "retry"
    assert morning.job().check_retry is not None
    return clock


def newer_icon_at_the_point(version: int = 2) -> int:
    return hold_run(ICON, gate_run(ICON, REFERENCE), LATE - 20 * MINUTE, version=version)


def test_a_retry_after_the_deadline_reuses_its_first_snapshot_and_skips_today(
    morning: Morning,
) -> None:
    first_snapshot_saved(morning)
    assert not morning.rows().exists()
    newer = newer_icon_at_the_point()

    morning.cycle(LATE)

    assert len(morning.received) == len(Member)
    rows = morning.rows()
    assert sorted(rows.values_list("target_date", flat=True)) == [TOMORROW, AFTER]
    assert set(rows.values_list("slot_at", flat=True)) == {FINAL}
    for row in rows:
        assert newer not in row.inputs["weather_ids"]
        assert all(run.fetched_at < LAST_LABEL_DEADLINE for run in used_weather(row))
    assert morning.checks().get().check_at == FINAL
    assert morning.job().status == "succeeded"
    assert_labels_never_decrease(morning)


def test_a_replay_after_the_deadline_leaves_today_as_it_was(morning: Morning) -> None:
    first_snapshot_saved(morning, fail_today=True)
    stored = list(morning.rows().values_list("pk", flat=True))
    assert sorted(morning.rows().values_list("target_date", flat=True)) == [TOMORROW, AFTER]
    newer_icon_at_the_point()

    morning.cycle(LATE)

    assert len(morning.received) == len(Member)
    assert list(morning.rows().values_list("pk", flat=True)) == stored
    assert morning.checks().get().check_at == FINAL
    assert morning.job().status == "succeeded"
    assert_labels_never_decrease(morning)


def test_a_retry_after_an_access_fault_uses_the_sealed_on_time_check(
    morning: Morning,
) -> None:
    morning_version(morning)
    morning.hold_previous()
    fail_access_once(morning)
    catch_up_job(morning, FINAL)
    morning.cycle(LAST_LABEL_DEADLINE - MINUTE)
    assert (morning.job().status, morning.job().check_retry) == ("retry", None)
    newer = newer_icon_at_the_point(version=1)
    morning.transport(unavailable)

    morning.cycle(LATE)

    assert not morning.received
    rows = morning.rows()
    assert list(rows.values_list("target_date", flat=True)) == [TOMORROW]
    assert all(row.slot_at == FINAL for row in rows)
    assert all(row.inputs["as_of"] == (LAST_LABEL_DEADLINE - MINUTE).isoformat() for row in rows)
    assert all(newer not in row.inputs["weather_ids"] for row in rows)
    assert_labels_never_decrease(morning)


def test_a_replay_excludes_weather_sent_before_its_snapshot_and_stored_after_it(
    morning: Morning,
) -> None:
    sibling_plant = plant_at_the_same_point(morning)
    morning_version(morning)
    morning.hold_previous()
    retry_after_a_minute(morning)

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503) if is_gate(request, ICON) else weather(request)

    morning.transport(answer)
    sent_at = LATE.replace(minute=14, second=58)
    morning.cycle(sent_at, deliver=False)
    jobs = dict(MethodSlotJob.objects.values_list("plant_id", "pk"))
    forecast = issue.forecast
    failing: list[bool] = []

    def fail_days_ahead(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        inputs = for_days(prepared, asked)
        if failing and inputs.target_days == (TOMORROW, AFTER):
            raise ValueError("Forecast calculation failed")
        return forecast(calculation, prepared, asked)

    morning.monkeypatch.setattr(issue, "forecast", fail_days_ahead)

    snapshot = sent_at + SECOND
    morning.now = snapshot
    failing.append(True)
    deliver_method_issue(jobs[morning.plant.pk])
    failing.clear()
    morning.now = sent_at + 4 * SECOND
    hold_run(ICON, gate_run(ICON, REFERENCE), sent_at)
    deliver_method_issue(jobs[sibling_plant.pk])
    sibling_icon = HostedRun.objects.get(model=ICON, run_time=gate_run(ICON, REFERENCE))
    assert sibling_icon.fetched_at == sent_at
    assert not morning.rows().exists()

    retried = sent_at + 2 * MINUTE
    morning.cycle(retried)

    rows = morning.rows()
    assert sorted(rows.values_list("target_date", flat=True)) == [TOMORROW, AFTER]
    assert set(rows.values_list("slot_at", flat=True)) == {snapshot}
    assert all(sibling_icon.pk not in row.inputs["weather_ids"] for row in rows)
    selected = compose(reminder(), retried).issue
    assert selected is not None
    assert sibling_icon.pk not in selected.inputs["weather_ids"]
    assert all(run.fetched_at <= snapshot for run in used_weather(selected))
    assert_labels_never_decrease(morning)


def test_a_replay_after_the_deadline_schedules_no_check_for_today_alone(
    morning: Morning,
) -> None:
    morning_version(morning)
    morning.hold_previous()
    retry_after_a_minute(morning)
    clock = ComputeClock()
    clock.install(morning)
    provider = Provider(
        morning,
        clock.counted(
            lambda request: (
                verified_absence(request) if is_gate(request, ICON) else weather(request)
            )
        ),
    )
    for check in WINDOW:
        morning.cycle(check + TICK)
    assert set(morning.rows().values_list("target_date", flat=True)) == set(DAYS)
    provider.answer = clock.counted(weather)
    clock.spent_after_requests = len(clock.requests) + 1
    morning.cycle(CATCH_UP[0] + TICK)
    assert morning.job().check_retry is not None
    clock.elapsed, clock.spent_after_requests = 0.0, None

    morning.cycle(LATE)

    improved = morning.rows().filter(slot_at=CATCH_UP[0])
    assert sorted(improved.values_list("target_date", flat=True)) == [TOMORROW, AFTER]
    assert morning.job().status == "succeeded"
    morning.cycle(LATE + 30 * SECOND)
    assert not morning.checks().filter(check_at=FINAL).exists()


def test_a_retry_due_before_the_window_from_the_earlier_release_waits_for_its_first_check(
    morning: Morning,
) -> None:
    morning_version(morning)
    morning.hold_previous()
    job = pending_slot(morning.plant, REFERENCE)
    # Only the release before migration 0007 left a retry due before the first check.
    MethodSlotJob.objects.filter(pk=job.pk).update(
        status="retry",
        attempts=1,
        last_error="compute_budget",
        available_at=REFERENCE - 90 * SECOND,
    )
    morning.now = REFERENCE - MINUTE

    deliver_method_issue(job.pk)

    job = morning.job()
    assert (job.status, job.phase, job.attempts, job.available_at, job.last_error) == (
        "retry",
        "window",
        1,
        REFERENCE,
        "",
    )
    assert (job.started_check_at, job.lease_token) == (None, None)
    assert not morning.rows().exists()
    assert not morning.checks().exists()
    assert not morning.received
    morning.cycle(REFERENCE + TICK)
    assert morning.checks().get().check_at == REFERENCE
    assert sorted(morning.rows().values_list("target_date", flat=True)) == sorted(DAYS)


def test_a_retry_of_a_recorded_check_from_the_earlier_release_keeps_its_record(
    morning: Morning,
) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.transport(
        lambda request: weather(request, missing=9) if is_gate(request, GFS) else weather(request)
    )
    morning.cycle(CATCH_UP[0] + TICK)
    record = morning.checks().values().get()
    issued = list(morning.rows().values())
    assert record["check_at"] == CATCH_UP[0]
    # Only the release before migration 0007 could retry the recorded check without a snapshot.
    MethodSlotJob.objects.filter(pk=morning.job().pk).update(
        status="retry",
        phase="catch_up",
        attempts=4,
        last_error="compute_budget",
        available_at=CATCH_UP[0] + 11 * MINUTE + 30 * SECOND,
        started_check_at=CATCH_UP[0],
        check_retry=None,
        finished_at=None,
    )
    morning.now = CATCH_UP[0] + 12 * MINUTE

    deliver_method_issue(morning.job().pk)

    assert list(morning.checks().values()) == [record]
    assert list(morning.rows().values()) == issued
    job = morning.job()
    assert (job.status, job.phase, job.available_at, job.last_error) == (
        "retry",
        "catch_up",
        CATCH_UP[1],
        "",
    )
    assert (job.started_check_at, job.check_retry, job.lease_token) == (CATCH_UP[0], None, None)

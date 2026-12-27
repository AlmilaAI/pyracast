from datetime import date, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from pyracast.background.deadlines import LEASE
from pyracast.forecast_method.contract import MethodOutput
from pyracast.hosted_weather.models import MorningOpportunity
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import issue, runtime
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.inputs import Prepared, SharedWork, WeatherSite, prepare
from pyracast.method_forecasts.models import MethodSlotJob
from pyracast.notifications.preparation import compose
from pyracast.plants.issue_choice import chosen_days
from pyracast.solar import forecast_cutoff
from tests.support.late_morning import LATE, LOCAL_MIDNIGHT, reminder
from tests.support.method_issues import fake_version, for_days
from tests.support.morning import (
    AFTER,
    DAY,
    DAYS,
    GFS,
    MINUTE,
    REFERENCE,
    TICK,
    TODAY,
    TOMORROW,
    WINDOW,
    Morning,
    is_gate,
    morning_version,
    weather,
)
from tests.support.morning import morning as morning

pytestmark = pytest.mark.django_db(transaction=True)
ISTANBUL = ZoneInfo("Europe/Istanbul")


@pytest.mark.parametrize("lose_lease", [False, True])
def test_tomorrows_rows_commit_before_today_under_the_same_lease(
    morning: Morning,
    lose_lease: bool,
) -> None:
    before = fake_version(morning.monkeypatch)
    forecast = issue.forecast
    replacement = uuid4()
    request_counts = []

    def observe(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        inputs = for_days(prepared, asked)
        request_counts.append(len(morning.received))
        if inputs.target_days == (TODAY,):
            job = morning.job()
            assert (job.status, job.attempts) == ("running", 1)
            assert list(morning.rows().values_list("target_date", flat=True)) == [TOMORROW, AFTER]
            if lose_lease:
                MethodSlotJob.objects.filter(pk=job.pk).update(lease_token=replacement)
        return forecast(calculation, prepared, asked)

    morning.monkeypatch.setattr(issue, "forecast", observe)
    morning.cycle(REFERENCE + TICK)
    assert [result.target_days for result in before] == [(TOMORROW, AFTER), (TODAY,)]
    assert request_counts == [4, 4]
    if lose_lease:
        assert morning.job().lease_token == replacement
        assert morning.rows().count() == 2
        assert morning.checks().count() == 0
    else:
        assert (morning.job().status, morning.job().attempts) == ("succeeded", 0)
        assert list(morning.rows().values_list("target_date", flat=True)) == list(DAYS)
        ahead, same_day = before
        assert same_day.history == tuple(run for run in ahead.history if run.day < TODAY)
        saved = morning.rows().get(target_date=TODAY)
        assert (saved.origin, saved.slot_at, saved.reference_at, saved.issued_at) == (
            "live",
            REFERENCE,
            REFERENCE,
            REFERENCE + TICK,
        )
        assert saved.cutoff_at == forecast_cutoff(TODAY, morning.system.region) < REFERENCE
        assert saved.inputs["target_days"] == [TODAY.isoformat()]
        assert saved.steps is not None
        assert len(saved.steps) == 24
        start, end = local_day_bounds(TODAY, morning.system.region.timezone)
        assert (saved.steps[0]["start"], saved.steps[-1]["end"]) == (
            start.isoformat(),
            end.isoformat(),
        )
        assert saved.payloads is not None
        assert saved.outage_scenarios is not None
        assert set(saved.payloads) == {"15", "60"}
        assert set(saved.outage_scenarios) == {"15", "60"}
        for resolution, count in (("15", 96), ("60", 24)):
            assert saved.payloads[resolution]["resolution_minutes"] == int(resolution)
            assert saved.payloads[resolution]["complete"] is True
            assert len(saved.payloads[resolution]["intervals"]) == count
            assert resolution in saved.outage_scenarios
        assert saved.payloads["15"]["energy_mwh"] == saved.payloads["60"]["energy_mwh"]
        assert morning.checks().count() == 1


@pytest.mark.parametrize("failure", ["budget", "prepare", "method"])
def test_a_failed_same_day_stage_keeps_ahead_rows_and_retries_held_inputs(
    morning: Morning,
    failure: str,
) -> None:
    calls = fake_version(morning.monkeypatch)
    original = issue.forecast
    failed = False

    def prepare_input(
        site: WeatherSite,
        as_of: datetime,
        errors: dict[str, str],
        *,
        weather_ids: list[int] | None = None,
        target_days: tuple[date, ...] | None = None,
        shared: SharedWork,
    ) -> Prepared:
        nonlocal failed
        if target_days == (TODAY,) and not failed and failure == "prepare":
            failed = True
            raise ValueError("Invalid input")
        return prepare(
            site, as_of, errors, weather_ids=weather_ids, target_days=target_days, shared=shared
        )

    def compute(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        inputs = for_days(prepared, asked)
        nonlocal failed
        if inputs.target_days == (TODAY,) and not failed and failure == "method":
            failed = True
            raise ArithmeticError("Calculation failed")
        return original(calculation, prepared, asked)

    def elapsed() -> float:
        return 90.0 if failure == "budget" and calls else 0.0

    morning.monkeypatch.setattr(runtime, "prepare", prepare_input)
    morning.monkeypatch.setattr(issue, "forecast", compute)
    sent = morning.cycle(REFERENCE + TICK, deliver=False)
    assert sent["method"] == [MorningOpportunity.objects.get().pk, morning.job().pk]
    runtime.deliver_method_issue(morning.job().pk, monotonic=elapsed)
    job = morning.job()
    assert (job.status, job.attempts) == ("retry", 1)
    assert job.last_error == ("compute_budget" if failure == "budget" else "method_error")
    ahead = list(morning.rows().values())
    assert [row["target_date"] for row in ahead] == [TOMORROW, AFTER]
    assert morning.checks().count() == 0

    requests = len(morning.received)
    morning.cycle(job.available_at)
    today = morning.rows().get(target_date=TODAY)
    assert (today.status, today.reference_at) == ("issued", REFERENCE)
    assert list(morning.rows().exclude(target_date=TODAY).values()) == ahead
    assert len(morning.received) == requests
    assert (morning.job().status, morning.job().attempts) == ("succeeded", 1)


@pytest.mark.parametrize("attempts", [0, 4])
def test_a_reclaimed_final_check_preserves_ahead_rows(morning: Morning, attempts: int) -> None:
    def stop() -> None:
        if calls[-1].target_days == (TODAY,):
            raise SystemExit

    calls = fake_version(morning.monkeypatch, before_return=stop)
    morning.transport(
        lambda request: (
            weather(request, missing=9)
            if is_gate(request, GFS) and morning.now < WINDOW[-1]
            else weather(request)
        )
    )
    for check in WINDOW[:-1]:
        morning.cycle(check + TICK)
    ahead = list(morning.rows().values())
    assert [row["target_date"] for row in ahead] == [TOMORROW, AFTER]
    MethodSlotJob.objects.filter(pk=morning.job().pk).update(attempts=attempts)

    with pytest.raises(SystemExit):
        morning.cycle(WINDOW[-1] + TICK)
    job = morning.job()
    assert (job.status, job.attempts) == ("running", attempts + 1)
    assert not morning.checks().filter(check_at=WINDOW[-1]).exists()

    requests = len(morning.received)
    calls = fake_version(morning.monkeypatch)
    morning.cycle(WINDOW[-1] + TICK + LEASE)
    job = morning.job()
    assert len(morning.received) == requests
    assert list(morning.rows().exclude(target_date=TODAY).values()) == ahead
    status = "attempts_exhausted" if attempts else "issued"
    today = morning.rows().get(target_date=TODAY)
    assert today.status == status
    if attempts:
        assert today.payloads is today.outage_scenarios is today.steps is None
        assert (job.status, job.phase, job.attempts) == ("retry", "catch_up", 0)
    else:
        assert (job.status, job.attempts) == ("succeeded", 1)
    assert [received.target_days for received in calls] == ([] if attempts else [(TODAY,)])


def test_an_already_recorded_check_does_not_reissue_the_forecasts(morning: Morning) -> None:
    calls = fake_version(morning.monkeypatch)
    morning.cycle(REFERENCE + TICK)
    original = list(morning.rows().values())
    check = morning.checks().values().get()
    calls.clear()
    morning.received.clear()
    MethodSlotJob.objects.filter(pk=morning.job().pk).update(status="pending", finished_at=None)
    morning.cycle(REFERENCE + TICK)

    assert list(morning.rows().values()) == original
    assert morning.checks().values().get() == check
    job = morning.job()
    assert (job.status, job.attempts, job.available_at) == ("retry", 0, WINDOW[1])
    assert calls == []
    assert morning.received == []


@pytest.mark.parametrize(
    "recovered_at", [LATE, LOCAL_MIDNIGHT - MINUTE], ids=["morning", "evening"]
)
def test_a_late_check_keeps_yesterdays_day_ahead_forecast_for_today(
    morning: Morning, recovered_at: datetime
) -> None:
    morning_version(morning)
    morning.hold_previous()
    morning.cycle(REFERENCE - DAY + TICK)
    yesterday = morning.rows().get(reference_at=REFERENCE - DAY, target_date=TODAY)

    morning.cycle(recovered_at)

    recovered = morning.rows().filter(reference_at=REFERENCE)
    assert sorted(recovered.values_list("target_date", flat=True)) == [TOMORROW, AFTER]
    for now in (recovered_at, REFERENCE + DAY + timedelta(hours=1)):
        chosen = chosen_days(morning.plant, TODAY, TODAY, now=now)
        assert chosen[TODAY].issue == yesterday
    assert compose(reminder(), recovered_at).today_issue == yesterday

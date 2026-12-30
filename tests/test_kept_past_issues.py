"""A plant's kept past from its preparation at night to the forecasts of the day, by version 7."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import psycopg
import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.db import OperationalError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker
from psycopg import sql

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.models import ServiceCursor
from pyracast.background.deadlines import LEASE
from pyracast.forecast_method.contract import DayDiagnostics, DayForecast, Member
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunWithdrawal,
    WithdrawalReplacementState,
)
from pyracast.incidents import capacity_in_service
from pyracast.incidents import operations as incident_operations
from pyracast.incidents.models import OutageEffect
from pyracast.incidents.operations import (
    create_incidents,
    finish_incident,
    move_end_from_production,
    save_incident,
)
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import (
    centre_weather,
    issue,
    kept_light,
    kept_past,
    past_codec,
    past_delivery,
    past_preparation,
    past_schedule,
    runtime,
)
from pyracast.method_forecasts.background_admission import BackgroundKind, Resource
from pyracast.method_forecasts.background_candidates import (
    ranked_background_candidates,
    reserve_background_candidate,
)
from pyracast.method_forecasts.inputs import Prepared
from pyracast.method_forecasts.models import KeptPast, MethodCheck, MethodSlotJob
from pyracast.method_forecasts.past_build import BUILD
from pyracast.method_forecasts.past_codec import KeptWeather
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.models import MethodIssue, Plant, ProductionObservation
from pyracast.shared_correction.centre_base import MET_OFFICE
from pyracast.shared_correction.centre_version import DayPast, NotLearntError
from pyracast.update_clock import window_checks
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.runs import (
    Source,
    cloud_run,
    ensemble_run,
    evening_run,
    morning_run,
    weathernext_runs,
)
from tests.support.centre_weather import keep
from tests.support.clouded_morning import (
    SITE,
    clouded_environment,
    clouded_plant,
    share_of_light,
    updated,
)
from tests.support.concurrency import committed_elsewhere, paused_in, short_lock_timeout
from tests.support.delivery_health import health_count
from tests.support.morning_history import (
    AFTER,
    DAY,
    HOUR,
    REFERENCE,
    TODAY,
    TOMORROW,
    run_morning_schedule,
    seed_meter_days,
)
from tests.support.prepared_rows import prepared
from tests.support.refused_tables import locked

pytestmark = pytest.mark.django_db(transaction=True)

RECORD_DAYS = 31
MINUTE = timedelta(minutes=1)
# After the recorded weather of the seeded days has come.
NIGHT = REFERENCE - 90 * MINUTE
_SHARE_LOCK_SQL = "LOCK TABLE {} IN SHARE MODE"
_MEMBER_TOMORROW = "member-tomorrow"


@pytest.fixture(autouse=True)
def silent_kept_past(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(past_schedule, "_last", None)


@pytest.fixture
def plant(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> Plant:
    def build() -> int:
        _, plant = clouded_plant(monkeypatch, settings, RECORD_DAYS)
        runs = (ensemble_run, evening_run, cloud_run)
        rows = keep(
            SITE,
            *(run(TOMORROW) for run in runs),
            *weathernext_runs(TOMORROW),
            *weathernext_runs(TODAY),
        )
        CentreRun.objects.filter(pk__in=[row.pk for row in rows]).update(
            published_at=REFERENCE - 5 * MINUTE, read_at=REFERENCE - 4 * MINUTE
        )
        return plant.pk

    pk = prepared("kept_past_issues", build)
    # Re-apply per-test socket guard, mock transport, frozen clock and solar curve on every test,
    # including cache hits where prepared() skips build().
    clouded_environment(monkeypatch, settings)
    return Plant.objects.select_related("region__tenant", "current_configuration").get(pk=pk)


def _prepare_at_night(monkeypatch: pytest.MonkeyPatch, now: datetime = NIGHT) -> KeptPast:
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(past_schedule, "_last", None)
    past_schedule.wake(now)
    (candidate,) = (
        candidate
        for candidate in ranked_background_candidates(now, Resource.COMPUTATION)
        if candidate.kind == BackgroundKind.KEPT_PAST
    )
    assert reserve_background_candidate(candidate, now)
    assert not past_schedule.waiting(now).exists()
    past_delivery.deliver_past(candidate.job_id)
    return KeptPast.objects.get(pk=candidate.job_id)


def _past_sources(plant: Plant, *, reference_at: datetime = REFERENCE) -> dict[date, str | None]:
    rows = MethodIssue.objects.filter(plant=plant, reference_at=reference_at)
    return {row.target_date: row.diagnostics.get("past") for row in rows}


def _figures(plant: Plant) -> list[object]:
    rows = MethodIssue.objects.filter(plant=plant).order_by("slot_at", "target_date")
    return [
        (
            row.target_date,
            row.status,
            row.version,
            row.steps,
            row.stages,
            (row.payloads or {}).get("60", {}).get("intervals"),
            row.inputs,
            {
                key: value
                for key, value in row.diagnostics.items()
                if key not in ("compute_seconds", "past")
            },
        )
        for row in rows
    ]


def _clear_issues() -> None:
    MethodIssue.objects.all().delete()
    MethodCheck.objects.all().delete()
    MethodSlotJob.objects.all().delete()


def _run_renewal(plant: Plant, monkeypatch: pytest.MonkeyPatch, renewal: datetime) -> MethodSlotJob:
    monkeypatch.setattr(timezone, "now", lambda: renewal)
    actors = register_actors(StubBroker())
    assert not dict(phases(actors, renewal))["method"]().error
    job = MethodSlotJob.objects.get(plant=plant, slot_at__gt=REFERENCE)
    assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    return job


def test_figures_from_the_kept_past_equal_the_full_calculation(
    plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO")
    prepared_row = _prepare_at_night(monkeypatch)
    assert (
        prepared_row.due_at,
        prepared_row.dispatched_at,
        prepared_row.lease_expires_at,
        prepared_row.finished_at,
    ) == (None, None, None, NIGHT)
    assert KeptPast.objects.filter(prepared_at__isnull=False).count() == 10
    # Without weather for the days ahead no forecast can judge the pasts yet.
    assert not kept_past.approved(plant.pk)

    run_morning_schedule(plant, monkeypatch)
    full_figures = _figures(plant)
    full_states = _past_sources(plant)

    renewal = REFERENCE + 3 * HOUR
    late = keep(SITE, morning_run(TOMORROW), share=lambda _: 0.2)
    CentreRun.objects.filter(pk__in=[row.pk for row in late]).update(
        published_at=renewal - 10 * MINUTE, read_at=renewal - 10 * MINUTE
    )
    assert _run_renewal(plant, monkeypatch, renewal).status == "succeeded"
    full_with_renewal = _figures(plant)
    _clear_issues()

    caplog.clear()
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE + HOUR)
    KeptPast.objects.filter(pk=prepared_row.pk).update(due_at=REFERENCE)
    past_delivery.deliver_past(prepared_row.pk)
    assert sum("past_judge" in message for message in caplog.messages) == 1
    assert kept_past.approved(plant.pk)

    run_morning_schedule(plant, monkeypatch)
    kept_figures = _figures(plant)
    kept_states = _past_sources(plant)

    assert _run_renewal(plant, monkeypatch, renewal).status == "succeeded"
    kept_with_renewal = _figures(plant)
    renewal_row = MethodIssue.objects.get(plant=plant, slot_at__gt=REFERENCE, target_date=TOMORROW)

    assert [row[:2] for row in full_figures] == [  # type: ignore[index]
        (day, "issued") for day in (TODAY, TOMORROW, AFTER)
    ]
    assert full_figures == kept_figures
    assert full_with_renewal == kept_with_renewal
    assert full_states == {TODAY: "not_approved", TOMORROW: "not_approved", AFTER: "not_approved"}
    assert kept_states == {TODAY: "kept", TOMORROW: "kept", AFTER: "kept"}
    assert renewal_row.diagnostics.get("past") == "kept"


def test_an_outage_of_the_day_is_computed_in_full_and_keeps_the_past(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_morning_schedule(plant, monkeypatch)
    KeptPast.objects.all().delete()
    rows = list(MethodIssue.objects.filter(target_date__gt=TODAY).order_by("target_date"))
    again = updated(rows, rows[0].capacity)
    assert KeptPast.objects.filter(prepared_at__isnull=False).count() == 2
    assert {item.diagnostics.get("past") for item in again.values()} == {"not_approved"}


def test_a_past_that_is_gone_before_the_publication_leads_to_a_full_calculation(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Of the morning and of the renewal after it."""
    run_morning_schedule(plant, monkeypatch)
    kept_past.approve(kept_past.begin_judge(plant.pk))
    expected = _figures(plant)
    _clear_issues()
    used: list[set[date]] = []
    verify = kept_past.Trial.verify

    def emptied_meanwhile(trial: kept_past.Trial) -> None:
        used.append({day for day, one in trial.candidates.items() if one.used})
        if used[-1]:
            KeptPast.objects.all().delete()
        verify(trial)

    monkeypatch.setattr(kept_past.Trial, "verify", emptied_meanwhile)
    run_morning_schedule(plant, monkeypatch)
    morning_job = MethodSlotJob.objects.get(plant=plant)
    assert (morning_job.status, morning_job.attempts) == ("succeeded", 0)
    assert used == [{TOMORROW, AFTER}, set(), set()]
    assert _figures(plant) == expected
    assert _past_sources(plant) == {TODAY: "changed", TOMORROW: "changed", AFTER: "changed"}

    used.clear()
    renewal = REFERENCE + 3 * HOUR
    late = keep(SITE, morning_run(TOMORROW), share=lambda _: 0.2)
    CentreRun.objects.filter(pk__in=[row.pk for row in late]).update(
        published_at=renewal - 10 * MINUTE, read_at=renewal - 10 * MINUTE
    )
    job = _run_renewal(plant, monkeypatch, renewal)
    assert (job.status, job.attempts) == ("succeeded", 0)
    assert used == [{TOMORROW}, set()]


def _prepare_again(row: KeptPast) -> None:
    KeptPast.objects.filter(pk=row.pk).update(due_at=NIGHT)
    past_delivery.deliver_past(row.pk)


def _held() -> dict[bytes, tuple[object, ...]]:
    rows = KeptPast.objects.filter(prepared_at__isnull=False)
    return {
        bytes(row.members) + row.target_date.isoformat().encode(): (row.prepared_at, row.body)
        for row in rows
    }


def test_only_a_damaged_past_is_made_again(plant: Plant, monkeypatch: pytest.MonkeyPatch) -> None:
    row = _prepare_at_night(monkeypatch)
    before = _held()
    victim = KeptPast.objects.filter(target_date=AFTER).earliest("pk")
    KeptPast.objects.filter(pk=victim.pk).update(body=b"damaged")
    later = NIGHT + MINUTE
    monkeypatch.setattr(timezone, "now", lambda: later)
    _prepare_again(row)
    after = _held()
    changed = [key for key in after if after[key] != before[key]]
    assert len(changed) == 1
    assert (after[changed[0]][0], after[changed[0]][1]) == (later, before[changed[0]][1])


@pytest.mark.parametrize("made", [0, 3])
def test_preparation_stops_for_live_work_and_goes_on_later(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, made: int
) -> None:
    turns = iter([True] * made + [False])
    with monkeypatch.context() as patch:
        patch.setattr(past_delivery, "may_prepare_past", lambda _: next(turns))
        row = _prepare_at_night(patch)
        assert KeptPast.objects.filter(prepared_at__isnull=False).count() == made
        assert row.due_at == NIGHT
    monkeypatch.setattr(timezone, "now", lambda: NIGHT)
    _prepare_again(row)
    assert KeptPast.objects.filter(prepared_at__isnull=False).count() == 10


def test_a_record_too_short_for_the_weather_centres_is_not_kept(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    short = SimpleNamespace(latest=SimpleNamespace(with_centres=None))
    monkeypatch.setattr(past_preparation, "past_maker", lambda *_, **__: lambda _m: short)
    assert _prepare_at_night(monkeypatch).due_at is None
    assert not KeptPast.objects.filter(prepared_at__isnull=False).exists()


def test_a_kept_past_that_cannot_answer_says_why(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.shared_correction.centre_version import OPEN_BLEND_V7, prepare_day_past
    from pyracast.shared_correction.old_readings import last_reading

    run_morning_schedule(plant, monkeypatch)
    now = REFERENCE + HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)
    KeptPast.objects.all().delete()
    *_, (source, prepared_inputs, _) = past_preparation._read(plant.pk, now)
    day = source.source.day
    record = prepared_inputs.record_for(day)
    last = last_reading(record, day, prepared_inputs.unlearnt_hours)
    past = prepare_day_past(
        OPEN_BLEND_V7,
        record,
        prepared_inputs.centre(day, OPEN_BLEND_V7),
        day,
        past_schedule.WITH_CENTRES,
        last_read=last,
    )
    source.keep(past, last, kept_past.kept_weather_for(prepared_inputs, day))

    def reason() -> str:
        assert source.applied(prepared_inputs) is None
        return source.reason

    KeptPast.objects.update(build=b"other")
    assert reason() == "build"
    KeptPast.objects.update(build=BUILD)
    with monkeypatch.context() as patch:
        patch.setattr(kept_past, "MIN_METER_DAYS", 1000)
        assert reason() == "full_record_required"
    with monkeypatch.context() as patch:
        patch.setattr(issue, "stands_above_level", lambda _: True)
        assert reason() == "full_record_required"
    assert source.applied(prepared_inputs)
    KeptPast.objects.all().delete()
    assert reason() == "missing"


def test_an_unknown_build_runs_in_full_without_reading_or_writing_pasts(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(kept_past, "BUILD", b"")
    run_morning_schedule(plant, monkeypatch)
    assert _past_sources(plant) == {TODAY: None, TOMORROW: None, AFTER: None}
    assert not KeptPast.objects.exists()
    assert [row[1] for row in _figures(plant)] == ["issued"] * 3  # type: ignore[index]


def test_a_locked_past_costs_no_figure_and_no_day(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Unapproved: begin() does not read KeptPast; finish() skips the locked write cleanly.
    with locked(KeptPast._meta.db_table):
        run_morning_schedule(plant, monkeypatch)
    assert _past_sources(plant) == {
        TODAY: "not_approved",
        TOMORROW: "not_approved",
        AFTER: "not_approved",
    }
    assert [row[1] for row in _figures(plant)] == ["issued"] * 3  # type: ignore[index]

    # Approved: begin() hits the lock and records it on each full issue.
    _clear_issues()
    kept_past.approve(kept_past.begin_judge(plant.pk))
    with locked(KeptPast._meta.db_table):
        run_morning_schedule(plant, monkeypatch)
    assert _past_sources(plant) == {TODAY: "locked", TOMORROW: "locked", AFTER: "locked"}
    assert [row[1] for row in _figures(plant)] == ["issued"] * 3  # type: ignore[index]


def test_judge_matches_full_calculation_with_a_partial_loss_ending_within_an_hour(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    run_morning_schedule(plant, monkeypatch)
    KeptPast.objects.all().delete()
    _clear_issues()
    member = User.objects.get(username=_MEMBER_TOMORROW)
    start, _ = local_day_bounds(TOMORROW, plant.region.timezone)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - 30 * MINUTE)
    create_incidents(
        WorkspaceMember(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        periods=((start + 13 * HOUR, start + 15 * HOUR),),
        kind="maintenance",
        title="",
        notes="",
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    with monkeypatch.context() as patch:
        patch.setattr(incident_operations, "_refuse_part_of_hour", lambda *_: None)
        patch.setattr(capacity_in_service, "is_whole_plant_hour", lambda *_: True)
        create_incidents(
            WorkspaceMember(member),
            plant.region.tenant_id,
            plant.region_id,
            plant.pk,
            periods=((start + 10 * HOUR, start + 11 * HOUR + 30 * MINUTE),),
            kind="maintenance",
            title="",
            notes="",
            effect=OutageEffect.REDUCED_CAPACITY,
            stations_out=[],
            available_dc_mw=75.0,
        )

    run_morning_schedule(plant, monkeypatch)
    full_figures = _figures(plant)
    tomorrow_row = MethodIssue.objects.get(plant=plant, target_date=TOMORROW)
    assert len(tomorrow_row.inputs["incident_revision_ids"]) == 2
    assert tomorrow_row.stages is not None
    assert tomorrow_row.payloads is not None
    whole_plant = tomorrow_row.stages["whole_plant"]
    assert whole_plant["losses"][0]["ends_at"] == (start + 11 * HOUR + 30 * MINUTE).isoformat()
    hourly = {
        datetime.fromisoformat(item["start"]): item["mean_power_mw"]
        for item in tomorrow_row.payloads["60"]["intervals"]
    }
    whole_11 = whole_plant["whole_mw"][11]
    assert 0.0 < hourly[start + 11 * HOUR] < whole_11
    _clear_issues()
    KeptPast.objects.all().delete()

    caplog.set_level("INFO")
    caplog.clear()
    after_morning = REFERENCE + HOUR
    monkeypatch.setattr(timezone, "now", lambda: after_morning)
    row = _prepare_at_night(monkeypatch, now=after_morning)
    assert row.finished_at == after_morning
    assert kept_past.approved(plant.pk)
    assert any("past_judge " in m and "comparison=equal" in m for m in caplog.messages)

    run_morning_schedule(plant, monkeypatch)
    assert _figures(plant) == full_figures
    assert _past_sources(plant) == {TODAY: "kept", TOMORROW: "kept", AFTER: "kept"}


def test_reading_arriving_between_preparation_and_publication_matches_full_calculation(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    member = User.objects.get(username=_MEMBER_TOMORROW)
    yesterday = TODAY - DAY
    y_start, y_end = local_day_bounds(yesterday, plant.region.timezone)
    ProductionObservation.objects.filter(
        plant=plant, starts_at__gte=y_start, starts_at__lt=y_end
    ).delete()

    # Prepare before yesterday's reading arrives (after the 05:00 Istanbul full look).
    early_look = REFERENCE - 45 * MINUTE
    _prepare_at_night(monkeypatch, now=early_look)
    assert KeptPast.objects.filter(prepared_at__isnull=False).count() == 8
    kept_past.approve(kept_past.begin_judge(plant.pk))

    # Yesterday's reading arrives after preparation and before the 08:30 morning cutoff.
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - 20 * MINUTE)
    seed_meter_days(plant, member, yesterday, yesterday, share=share_of_light)

    run_morning_schedule(plant, monkeypatch)
    with_kept = _figures(plant)
    # Tomorrow and the day after learn from yesterday (recomputed); today does not (reused).
    assert _past_sources(plant) == {TOMORROW: "inputs", AFTER: "inputs", TODAY: "kept"}

    _clear_issues()
    KeptPast.objects.all().delete()
    ServiceCursor.objects.filter(scope__startswith="past").delete()
    run_morning_schedule(plant, monkeypatch)
    assert with_kept == _figures(plant)


def test_late_reading_committed_after_calculation_restarts_the_morning_selection(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    day = TODAY - 12 * DAY
    start, end = local_day_bounds(day, plant.region.timezone)
    member = User.objects.get(username=_MEMBER_TOMORROW)
    ProductionObservation.objects.filter(
        plant=plant, starts_at__gte=start, starts_at__lt=end
    ).delete()
    store = runtime._store
    first: list[str] = []

    def store_after_arrival(
        lease: runtime.Lease, rows: list[MethodIssue], attempt: runtime.CheckAttempt
    ) -> None:
        if not first and rows:
            first.append(rows[0].inputs["meter_sha256"])
            with monkeypatch.context() as clock:
                clock.setattr(timezone, "now", lambda: REFERENCE - MINUTE)
                committed_elsewhere(lambda: seed_meter_days(plant, member, day, day))
        store(lease, rows, attempt)

    monkeypatch.setattr(runtime, "_store", store_after_arrival)
    run_morning_schedule(plant, monkeypatch)
    published = _figures(plant)
    assert len(published) == 3
    assert (
        MethodIssue.objects.get(plant=plant, target_date=TOMORROW).inputs["meter_sha256"]
        != first[0]
    )
    _clear_issues()
    KeptPast.objects.all().delete()
    run_morning_schedule(plant, monkeypatch)
    assert _figures(plant) == published


def test_judge_difference_stops_reuse_by_the_affected_plant_during_publication(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_morning_schedule(plant, monkeypatch)
    expected = _figures(plant)
    _clear_issues()
    kept_past.approve(kept_past.begin_judge(plant.pk))

    verify = kept_past.Trial.verify
    tripped = False

    def judge_finds_difference(trial: kept_past.Trial) -> None:
        nonlocal tripped
        if not tripped and any(one.used for one in trial.candidates.values()):
            tripped = True
            first = DayForecast(TOMORROW, "issued", (), (), DayDiagnostics({}, {}, 0.0, 0, 0), None)
            other = DayForecast(
                TOMORROW, "issued", (), (), DayDiagnostics({}, {}, -0.0, 0, 0), None
            )

            def compare() -> str:
                judgement = kept_past.begin_judge(plant.pk)
                return kept_past.compare(judgement, first, other)

            diff = committed_elsewhere(compare)
            assert diff == "day.diagnostics.blend_mwh"
            assert not kept_past.approved(plant.pk)
        verify(trial)

    monkeypatch.setattr(kept_past.Trial, "verify", judge_finds_difference)
    run_morning_schedule(plant, monkeypatch)
    job = MethodSlotJob.objects.get(plant=plant)
    assert tripped
    assert not kept_past.approved(plant.pk)
    assert (job.status, job.attempts) == ("succeeded", 0)
    assert _figures(plant) == expected
    assert _past_sources(plant) == {TODAY: "changed", TOMORROW: "changed", AFTER: "changed"}

    # A subsequent issue sees past_difference right in begin() and calculates in full.
    _clear_issues()
    run_morning_schedule(plant, monkeypatch)
    assert _past_sources(plant) == {
        TODAY: "past_difference",
        TOMORROW: "past_difference",
        AFTER: "past_difference",
    }
    assert _figures(plant) == expected


def test_weather_withdrawal_into_history_refusal_does_not_strand_morning_job(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_morning_schedule(plant, monkeypatch)
    kept_past.approve(kept_past.begin_judge(plant.pk))
    _clear_issues()

    owner = User.objects.earliest("pk")
    now = [window_checks(REFERENCE)[-1]]
    store = runtime._store
    withdrawn = False

    def withdraw_before_publish(
        lease: runtime.Lease, rows: list[MethodIssue], attempt: runtime.CheckAttempt
    ) -> None:
        nonlocal withdrawn
        if not withdrawn:
            withdrawn = True
            assert any(one.used for one in lease.trial.candidates.values())
            now[0] += timedelta(seconds=1)
            history_ids = list(
                HostedRun.objects.filter(kind="fixed_24h")
                .exclude(withdrawal__isnull=False)
                .values_list("pk", flat=True)
            )
            run_ids = list(dict.fromkeys([max(attempt.weather_ids), *history_ids]))
            HostedRunWithdrawal.objects.bulk_create(
                [
                    HostedRunWithdrawal(
                        run_id=run_id,
                        actor=owner,
                        withdrawn_at=now[0],
                        reason="corrupt",
                        replacement_state=WithdrawalReplacementState.REPAIR_QUEUED,
                    )
                    for run_id in run_ids
                ],
                ignore_conflicts=True,
            )
        store(lease, rows, attempt)

    monkeypatch.setattr(timezone, "now", lambda: now[0])
    monkeypatch.setattr(runtime, "_store", withdraw_before_publish)
    actors = register_actors(StubBroker())
    dict(phases(actors, now[0]))["method"]()
    job = MethodSlotJob.objects.get(plant=plant, slot_at=REFERENCE)
    assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert withdrawn
    assert (job.status, job.phase, job.attempts) == ("retry", "catch_up", 0)
    statuses = list(
        MethodIssue.objects.filter(plant=plant)
        .order_by("target_date")
        .values_list("status", flat=True)
    )
    assert statuses == ["short_meter_history"] * 3
    assert _past_sources(plant) == {TODAY: None, TOMORROW: None, AFTER: None}


def test_weather_withdrawal_during_renewal_discards_trial_state(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_morning_schedule(plant, monkeypatch)
    kept_past.approve(kept_past.begin_judge(plant.pk))
    owner = User.objects.earliest("pk")
    renewal = REFERENCE + 3 * HOUR
    late = keep(SITE, morning_run(TOMORROW), share=lambda _: 0.2)
    CentreRun.objects.filter(pk__in=[row.pk for row in late]).update(
        published_at=renewal - 10 * MINUTE, read_at=renewal - 10 * MINUTE
    )

    compute = runtime._compute_refresh
    seen: list[kept_past.Trial] = []

    def withdraw_after_compute(
        lease: runtime.Lease, *args: object, **kwargs: object
    ) -> runtime.RefreshResult:
        result = compute(lease, *args, **kwargs)  # type: ignore[arg-type]
        seen.append(lease.trial)
        HostedRunWithdrawal.objects.create(
            run_id=max(result.weather_ids),
            actor=owner,
            withdrawn_at=renewal,
            reason="corrupt",
            replacement_state=WithdrawalReplacementState.REPAIR_QUEUED,
        )
        return result

    monkeypatch.setattr(runtime, "_compute_refresh", withdraw_after_compute)
    job = _run_renewal(plant, monkeypatch, renewal)
    assert (job.status, job.last_error) == ("retry", "weather_withdrawn")
    (trial,) = seen
    assert not trial.candidates
    assert not MethodIssue.objects.filter(plant=plant, slot_at__gt=REFERENCE).exists()


def test_committed_difference_cannot_precede_publication_of_kept_figures(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_morning_schedule(plant, monkeypatch)
    expected = _figures(plant)
    _clear_issues()
    kept_past.approve(kept_past.begin_judge(plant.pk))

    from threading import Event

    issues_when_difference_committed: list[int] = []
    difference_committed = Event()

    def write_difference() -> str:
        first = DayForecast(TOMORROW, "issued", (), (), DayDiagnostics({}, {}, 0.0, 0, 0), None)
        other = DayForecast(TOMORROW, "issued", (), (), DayDiagnostics({}, {}, -0.0, 0, 0), None)
        judgement = kept_past.begin_judge(plant.pk)
        diff = kept_past.compare(judgement, first, other, morning=TODAY)
        issues_when_difference_committed.append(MethodIssue.objects.filter(plant=plant).count())
        difference_committed.set()
        return diff

    real_compute = runtime._compute

    def compute_today_after_difference(*args: object, **kwargs: object) -> object:
        if args[3] == (TODAY,):
            assert difference_committed.wait(timeout=5)
        return real_compute(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(runtime, "_compute", compute_today_after_difference)

    _, diff = paused_in(
        monkeypatch,
        runtime,
        "_publish",
        lambda: run_morning_schedule(plant, monkeypatch),
        write_difference,
        require_blocking=True,
    )
    assert diff == "day.diagnostics.blend_mwh"
    assert issues_when_difference_committed == [2]
    assert not kept_past.approved(plant.pk)
    assert _past_sources(plant) == {
        TOMORROW: "kept",
        AFTER: "kept",
        TODAY: "past_difference",
    }
    assert _figures(plant) == expected


def test_kept_morning_issue_does_not_unpack_historical_centre_weather(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_morning_schedule(plant, monkeypatch)
    expected = _figures(plant)
    _clear_issues()
    kept_past.approve(kept_past.begin_judge(plant.pk))

    with kept_light._lock:
        kept_light._runs.clear()
        kept_light._bytes = 0

    unpacked_days: list[date] = []
    real_stored = centre_weather.SourceReading._stored

    def trace_stored(self: centre_weather.SourceReading, runs: list[CentreRun]) -> object:
        unpacked_days.extend(run.day for run in runs)
        return real_stored(self, runs)

    monkeypatch.setattr(centre_weather.SourceReading, "_stored", trace_stored)
    run_morning_schedule(plant, monkeypatch)
    assert _past_sources(plant) == {TODAY: "kept", TOMORROW: "kept", AFTER: "kept"}
    assert unpacked_days
    assert all(day >= TODAY - DAY for day in unpacked_days)
    assert _figures(plant) == expected


def test_abandoned_full_calculation_is_not_counted_when_sibling_past_changes(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_morning_schedule(plant, monkeypatch)
    expected = _figures(plant)
    _clear_issues()
    kept_past.approve(kept_past.begin_judge(plant.pk))
    KeptPast.objects.filter(target_date=TOMORROW).delete()

    verify = kept_past.Trial.verify
    emptied = False

    def drop_sibling_before_verify(trial: kept_past.Trial) -> None:
        nonlocal emptied
        if not emptied and AFTER in trial.candidates:
            emptied = True
            KeptPast.objects.filter(target_date=AFTER).delete()
        verify(trial)

    monkeypatch.setattr(kept_past.Trial, "verify", drop_sibling_before_verify)
    run_morning_schedule(plant, monkeypatch)
    assert emptied
    assert MethodIssue.objects.filter(plant=plant).count() == 3
    assert _past_sources(plant) == {TODAY: "changed", TOMORROW: "changed", AFTER: "changed"}
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT coalesce(diagnostics->>'past', 'unrecorded') AS past,"
            " count(*) AS issues,"
            " round(sum((diagnostics->>'compute_seconds')::numeric), 2) AS seconds"
            " FROM plants_methodissue"
            " WHERE origin = 'live' AND reference_at = %s AND status = 'issued'"
            " GROUP BY 1 ORDER BY 2 DESC, 1",
            [REFERENCE],
        )
        summary = cursor.fetchall()
    assert len(summary) == 1
    assert summary[0][:2] == ("changed", 3)
    assert summary[0][2] >= 0
    assert _figures(plant) == expected


def test_kept_issue_never_reads_weather_history_arrays(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts import inputs

    run_morning_schedule(plant, monkeypatch)
    expected = _figures(plant)
    target_ids = {
        run["id"]
        for row in MethodIssue.objects.filter(plant=plant)
        for run in row.inputs["target_runs"].values()
    }
    history_ids = set(HostedRun.objects.values_list("pk", flat=True)) - target_ids
    assert history_ids
    _clear_issues()
    kept_past.approve(kept_past.begin_judge(plant.pk))

    read_ids: list[int] = []
    real_read = inputs.SharedWork.read_weather_rows

    def record_reads(self: inputs.SharedWork, chosen_ids: object) -> list[object]:
        ids = list(chosen_ids)  # type: ignore[call-overload]
        read_ids.extend(ids)
        return real_read(self, ids)  # type: ignore[return-value]

    monkeypatch.setattr(inputs.SharedWork, "read_weather_rows", record_reads)
    with CaptureQueriesContext(connection) as queries:
        run_morning_schedule(plant, monkeypatch)

    assert _past_sources(plant) == {TODAY: "kept", TOMORROW: "kept", AFTER: "kept"}
    assert _figures(plant) == expected
    assert read_ids
    assert set(read_ids) <= target_ids
    assert not (set(read_ids) & history_ids)
    array_queries = [
        q["sql"]
        for q in queries
        if "hosted_weather_hostedrun" in q["sql"]
        and any(col in q["sql"] for col in ('"ghi"', '"dni"', '"dhi"'))
        and "pg_column_size" not in q["sql"]
    ]
    assert array_queries
    for sql_text in array_queries:
        for hist_id in history_ids:
            assert f"({hist_id}," not in sql_text
            assert f" {hist_id})" not in sql_text

    # A renewal also reads target weather arrays only.
    read_ids.clear()
    renewal = REFERENCE + 3 * HOUR
    late = keep(SITE, morning_run(TOMORROW), share=lambda _: 0.2)
    CentreRun.objects.filter(pk__in=[row.pk for row in late]).update(
        published_at=renewal - 10 * MINUTE, read_at=renewal - 10 * MINUTE
    )
    assert _run_renewal(plant, monkeypatch, renewal).status == "succeeded"
    assert set(read_ids) <= target_ids
    assert not (set(read_ids) & history_ids)


def test_unserved_damaged_or_older_kept_past_prepares_group_in_full(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts import past_codec

    run_morning_schedule(plant, monkeypatch)
    expected = _figures(plant)
    kept_past.approve(kept_past.begin_judge(plant.pk))

    # One day of three missing (AFTER in the (TOMORROW, AFTER) group) prepares the group in full
    # without reading any weather run's arrays twice.
    from pyracast.method_forecasts import inputs

    _clear_issues()
    KeptPast.objects.filter(target_date=AFTER).delete()
    decoded: list[int] = []
    real_read_weather = inputs.read_weather

    def spy_read_weather(row: HostedRun) -> object:
        decoded.append(row.pk)
        return real_read_weather(row)

    monkeypatch.setattr(inputs, "read_weather", spy_read_weather)
    run_morning_schedule(plant, monkeypatch)
    monkeypatch.setattr(inputs, "read_weather", real_read_weather)
    assert len(decoded) == len(set(decoded))
    assert _past_sources(plant) == {TODAY: "kept", TOMORROW: "kept", AFTER: "missing"}
    assert _figures(plant) == expected
    assert KeptPast.objects.filter(target_date=AFTER, prepared_at__isnull=False).exists()

    # Damaged kept past falls back cleanly.
    _clear_issues()
    KeptPast.objects.filter(target_date=TOMORROW).update(body=b"corrupt")
    run_morning_schedule(plant, monkeypatch)
    assert _past_sources(plant) == {TODAY: "kept", TOMORROW: "damaged", AFTER: "kept"}
    assert _figures(plant) == expected

    # Older kept past encoding bare DayPast without KeptWeather is rejected and recomputed.
    _clear_issues()
    row = KeptPast.objects.filter(target_date=TODAY, prepared_at__isnull=False).earliest("pk")
    key = kept_past._key(row, plant.region.tenant_id)
    stored = past_codec.decode(bytes(row.body), key)
    older_body = past_codec.encode(stored.past, key)  # type: ignore[arg-type]
    KeptPast.objects.filter(pk=row.pk).update(body=older_body)
    run_morning_schedule(plant, monkeypatch)
    assert _past_sources(plant) == {TODAY: "damaged", TOMORROW: "kept", AFTER: "kept"}
    assert _figures(plant) == expected

    # Kept past with mismatched KeptWeather digest falls back with weather_evidence.
    _clear_issues()
    row = KeptPast.objects.filter(target_date=TODAY, prepared_at__isnull=False).earliest("pk")
    key = kept_past._key(row, plant.region.tenant_id)
    stored = past_codec.decode(bytes(row.body), key)
    stale_weather = past_codec.KeptWeather(stored.weather.first_day, (("other", "digest"),))
    KeptPast.objects.filter(pk=row.pk).update(
        body=past_codec.encode(past_codec.StoredPast(stored.past, stale_weather), key)
    )
    run_morning_schedule(plant, monkeypatch)
    assert _past_sources(plant) == {TODAY: "weather_evidence", TOMORROW: "kept", AFTER: "kept"}
    assert _figures(plant) == expected

    # Passing PreparedEvidence directly to full calculation refuses with TypeError.
    site = past_preparation._site(plant.pk, REFERENCE)
    assert site is not None
    evidence = inputs.prepare_evidence(site, REFERENCE, {}, target_days=(TOMORROW,))
    assert not hasattr(evidence, "inputs")
    assert not hasattr(evidence, "record_for")
    with pytest.raises(TypeError):
        issue.forecast(issue.SERVED[0], evidence, (TOMORROW,))


def _with_stations(plant: Plant, member: User, count: int) -> None:
    from dataclasses import replace

    from pyracast.plants.capacity import (
        CapacityStation,
        capacity_rows,
        latest_capacity,
        record_capacity,
    )
    from pyracast.plants.models import CapacityOrigin

    current = latest_capacity(plant.pk)
    assert current is not None
    stations = tuple(CapacityStation(number=i) for i in range(1, count + 1))
    rows = [
        replace(row, inverter_station_count=count, stations=stations)
        for row in capacity_rows(current)
    ]
    record_capacity(
        plant,
        rows,
        actor=member,
        origin=CapacityOrigin(current.origin),
        revision=current.revision + 1,
        recorded_at=REFERENCE - 2 * HOUR,
    )


def test_tomorrow_station_loss_reuses_kept_past_while_yesterday_station_loss_recomputes(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """First failing tests of WARM4B:
    - Tomorrow's partial loss of stations 3 and 4 (first partial loss of the plant, panel_dc
      from empty to filled) reuses the kept past and equals the full calculation to the bit.
    - Yesterday's partial loss of stations 3 and 4 leaves weather and meter digests equal yet
      changes the learnt past, so the kept past must not be reused.
    """
    member = User.objects.get(username=_MEMBER_TOMORROW)
    _with_stations(plant, member, 10)
    run_morning_schedule(plant, monkeypatch)
    kept_past.approve(kept_past.begin_judge(plant.pk))
    _clear_issues()

    # Tomorrow 10:00-13:00 stations 3 and 4 out (first partial loss -> panel_dc empty -> filled).
    t_start, _ = local_day_bounds(TOMORROW, plant.region.timezone)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - 20 * MINUTE)
    (tomorrow_loss,) = create_incidents(
        WorkspaceMember(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        periods=((t_start + 10 * HOUR, t_start + 13 * HOUR),),
        kind="maintenance",
        title="",
        notes="",
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[3, 4],
        available_dc_mw=None,
    )
    run_morning_schedule(plant, monkeypatch)
    tomorrow_kept_figures = _figures(plant)
    assert _past_sources(plant) == {TODAY: "kept", TOMORROW: "kept", AFTER: "kept"}

    # Compare against fresh full calculation (bit-equal).
    _clear_issues()
    KeptPast.objects.all().delete()
    run_morning_schedule(plant, monkeypatch)
    assert _past_sources(plant) == {TODAY: "missing", TOMORROW: "missing", AFTER: "missing"}
    assert tomorrow_kept_figures == _figures(plant)

    # Cancel tomorrow's loss, prepare a clean kept past, then enter yesterday's loss.
    _clear_issues()
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - 15 * MINUTE)
    finish_incident(
        WorkspaceMember(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        incident_id=tomorrow_loss.pk,
        expected_revision=tomorrow_loss.revision,
        cancel=True,
    )
    KeptPast.objects.all().delete()
    run_morning_schedule(plant, monkeypatch)
    clean_tomorrow = MethodIssue.objects.get(plant=plant, target_date=TOMORROW)
    _clear_issues()

    y_start, _ = local_day_bounds(TODAY - DAY, plant.region.timezone)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - 10 * MINUTE)
    create_incidents(
        WorkspaceMember(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        periods=((y_start + 10 * HOUR, y_start + 15 * HOUR),),
        kind="maintenance",
        title="",
        notes="",
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[3, 4],
        available_dc_mw=None,
    )
    run_morning_schedule(plant, monkeypatch)
    with_yesterday_loss = _figures(plant)
    recomputed_tomorrow = MethodIssue.objects.get(plant=plant, target_date=TOMORROW)
    # Weather and meter digests are equal, yet TOMORROW and AFTER learned from yesterday so must
    # NOT reuse the old past (TODAY learns only up to TODAY - 2 days, so TODAY still reuses).
    assert recomputed_tomorrow.inputs["history_sha256"] == clean_tomorrow.inputs["history_sha256"]
    assert recomputed_tomorrow.inputs["meter_sha256"] == clean_tomorrow.inputs["meter_sha256"]
    assert _past_sources(plant) == {TODAY: "kept", TOMORROW: "selection", AFTER: "selection"}

    _clear_issues()
    KeptPast.objects.all().delete()
    run_morning_schedule(plant, monkeypatch)
    assert with_yesterday_loss == _figures(plant)


def test_partial_loss_spanning_yesterday_to_tomorrow_and_record_lifecycle(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spanning yesterday->tomorrow, withdrawal, end move, meter-ended full stop, and reopen."""
    _with_stations(plant, User.objects.get(username=_MEMBER_TOMORROW), 10)
    member = User.objects.get(username=_MEMBER_TOMORROW)
    run_morning_schedule(plant, monkeypatch)
    kept_past.approve(kept_past.begin_judge(plant.pk))

    # 1. Partial loss beginning yesterday 14:00 and ending tomorrow 12:00 (#547).
    _clear_issues()
    y_start, _ = local_day_bounds(TODAY - DAY, plant.region.timezone)
    t_start, _ = local_day_bounds(TOMORROW, plant.region.timezone)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - 25 * MINUTE)
    (spanning,) = create_incidents(
        WorkspaceMember(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        periods=((y_start + 14 * HOUR, t_start + 12 * HOUR),),
        kind="maintenance",
        title="",
        notes="",
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[3, 4],
        available_dc_mw=None,
    )
    run_morning_schedule(plant, monkeypatch)
    spanning_figures = _figures(plant)
    assert _past_sources(plant) == {TODAY: "kept", TOMORROW: "selection", AFTER: "selection"}
    _clear_issues()
    KeptPast.objects.all().delete()
    run_morning_schedule(plant, monkeypatch)
    assert spanning_figures == _figures(plant)

    # 2. Moving the end within tomorrow leaves yesterday's effect unchanged for TOMORROW and
    # today's effect unchanged for AFTER -> both reuse the kept past, equal to the bit.
    _clear_issues()
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - 20 * MINUTE)
    moved_tomorrow = save_incident(
        WorkspaceMember(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        incident_id=spanning.pk,
        expected_revision=spanning.revision,
        starts_at=y_start + 14 * HOUR,
        ends_at=t_start + 15 * HOUR,
        kind="maintenance",
        title="",
        notes="",
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[3, 4],
        available_dc_mw=None,
    )
    run_morning_schedule(plant, monkeypatch)
    moved_figures = _figures(plant)
    assert _past_sources(plant) == {TODAY: "kept", TOMORROW: "kept", AFTER: "kept"}
    _clear_issues()
    KeptPast.objects.all().delete()
    run_morning_schedule(plant, monkeypatch)
    assert moved_figures == _figures(plant)

    # 3. Moving the end back into yesterday (16:00) changes yesterday's past -> recomputes.
    _clear_issues()
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - 18 * MINUTE)
    shortened = save_incident(
        WorkspaceMember(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        incident_id=moved_tomorrow.pk,
        expected_revision=moved_tomorrow.revision,
        starts_at=y_start + 14 * HOUR,
        ends_at=y_start + 16 * HOUR,
        kind="maintenance",
        title="",
        notes="",
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[3, 4],
        available_dc_mw=None,
    )
    run_morning_schedule(plant, monkeypatch)
    shortened_figures = _figures(plant)
    assert _past_sources(plant) == {TODAY: "kept", TOMORROW: "selection", AFTER: "selection"}
    _clear_issues()
    KeptPast.objects.all().delete()
    run_morning_schedule(plant, monkeypatch)
    assert shortened_figures == _figures(plant)

    # 4. Reopening the shortened loss (ends_at=None) extends it past yesterday 16:00 -> recomputes.
    _clear_issues()
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - 16 * MINUTE)
    reopened = save_incident(
        WorkspaceMember(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        incident_id=shortened.pk,
        expected_revision=shortened.revision,
        starts_at=y_start + 14 * HOUR,
        ends_at=None,
        kind="maintenance",
        title="",
        notes="",
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[3, 4],
        available_dc_mw=None,
    )
    run_morning_schedule(plant, monkeypatch)
    reopened_figures = _figures(plant)
    assert _past_sources(plant) == {TODAY: "kept", TOMORROW: "selection", AFTER: "selection"}
    _clear_issues()
    KeptPast.objects.all().delete()
    run_morning_schedule(plant, monkeypatch)
    assert reopened_figures == _figures(plant)

    # 5. Withdrawing (cancelling) the loss removes yesterday's effect -> recomputes.
    _clear_issues()
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - 14 * MINUTE)
    finish_incident(
        WorkspaceMember(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        incident_id=reopened.pk,
        expected_revision=reopened.revision,
        cancel=True,
    )
    run_morning_schedule(plant, monkeypatch)
    cancelled_figures = _figures(plant)
    assert _past_sources(plant) == {TODAY: "kept", TOMORROW: "selection", AFTER: "selection"}
    _clear_issues()
    KeptPast.objects.all().delete()
    run_morning_schedule(plant, monkeypatch)
    assert cancelled_figures == _figures(plant)

    # 6. Full stop on yesterday ended by the meter changes excluded meter hours -> recomputes.
    _clear_issues()
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - 12 * MINUTE)
    (full_stop,) = create_incidents(
        WorkspaceMember(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        periods=((y_start + 10 * HOUR, y_start + 15 * HOUR),),
        kind="fault",
        title="",
        notes="",
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
        available_dc_mw=None,
    )
    run_morning_schedule(plant, monkeypatch)
    assert _past_sources(plant) == {TODAY: "kept", TOMORROW: "selection", AFTER: "selection"}

    _clear_issues()
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - 10 * MINUTE)
    with transaction.atomic():
        move_end_from_production(plant, full_stop, y_start + 13 * HOUR)
    run_morning_schedule(plant, monkeypatch)
    ended_figures = _figures(plant)
    assert _past_sources(plant) == {TODAY: "kept", TOMORROW: "selection", AFTER: "selection"}
    _clear_issues()
    KeptPast.objects.all().delete()
    run_morning_schedule(plant, monkeypatch)
    assert ended_figures == _figures(plant)


@pytest.mark.parametrize("dual_from", [None, AFTER, TOMORROW])
def test_capacity_row_starting_tomorrow_reuses_kept_past(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, dual_from: date | None
) -> None:
    from decimal import Decimal

    from pyracast.plants.capacity import (
        assumed_array_for_mounting,
        capacity_rows,
        latest_capacity,
        record_capacity,
    )
    from pyracast.plants.models import CapacityOrigin

    member = User.objects.get(username=_MEMBER_TOMORROW)
    run_morning_schedule(plant, monkeypatch)
    kept_past.approve(kept_past.begin_judge(plant.pk))
    _clear_issues()

    current = latest_capacity(plant.pk)
    assert current is not None
    existing = list(capacity_rows(current))
    expanded = replace(
        existing[-1],
        entry=existing[-1].entry + 1,
        first_day=TOMORROW,
        dc_capacity_mw=120.0,
        export_limit_mw=95.0,
    )
    revised = [*existing, expanded]
    if dual_from is not None:
        dual = assumed_array_for_mounting("dual_axis")
        if dual_from == TOMORROW:
            revised[-1] = replace(expanded, arrays=(dual,))
        else:
            arrays = (
                replace(expanded.arrays[0], dc_share=Decimal("0.75")),
                replace(dual, dc_share=Decimal("0.25")),
            )
            revised.append(
                replace(expanded, entry=expanded.entry + 1, first_day=AFTER, arrays=arrays)
            )
    record_capacity(
        plant,
        revised,
        actor=member,
        origin=CapacityOrigin(current.origin),
        revision=current.revision + 1,
        recorded_at=REFERENCE - 10 * MINUTE,
    )
    run_morning_schedule(plant, monkeypatch)
    kept_figures = _figures(plant)
    dual_days = {day for day in (TOMORROW, AFTER) if dual_from is not None and day >= dual_from}
    assert _past_sources(plant) == {
        day: None if day in dual_days else "kept" for day in (TODAY, TOMORROW, AFTER)
    }
    payloads = list(MethodIssue.objects.order_by("target_date").values_list("payloads", flat=True))
    for day in dual_days:
        dual_issue = MethodIssue.objects.get(target_date=day)
        assert dual_issue.status == "issued"
        assert dual_issue.diagnostics["correction_withheld"] == "dual_axis"
        assert set(dual_issue.payloads or {}) == {"15", "60"}

    _clear_issues()
    KeptPast.objects.all().delete()
    run_morning_schedule(plant, monkeypatch)
    assert kept_figures == _figures(plant)
    assert payloads == list(
        MethodIssue.objects.order_by("target_date").values_list("payloads", flat=True)
    )


def test_cancellation_arriving_between_calculation_and_publication_recalculates_in_full(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_stations(plant, User.objects.get(username=_MEMBER_TOMORROW), 10)
    member = User.objects.get(username=_MEMBER_TOMORROW)
    t_start, _ = local_day_bounds(TOMORROW, plant.region.timezone)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - 20 * MINUTE)
    (loss,) = create_incidents(
        WorkspaceMember(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        periods=((t_start + 10 * HOUR, t_start + 13 * HOUR),),
        kind="maintenance",
        title="",
        notes="",
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[3, 4],
        available_dc_mw=None,
    )
    run_morning_schedule(plant, monkeypatch)
    kept_past.approve(kept_past.begin_judge(plant.pk))
    _clear_issues()

    store = runtime._store
    original_pin = loss.revisions.get(revision=loss.revision).pk
    cancelled = False

    def cancel_before_publish(
        lease: runtime.Lease, rows: list[MethodIssue], attempt: runtime.CheckAttempt
    ) -> None:
        nonlocal cancelled
        if not cancelled and any(one.used for one in lease.trial.candidates.values()):
            assert original_pin in next(
                row.inputs["incident_revision_ids"] for row in rows if row.target_date == TOMORROW
            )
            cancelled = True
            committed_elsewhere(
                lambda: finish_incident(
                    WorkspaceMember(member),
                    plant.region.tenant_id,
                    plant.region_id,
                    plant.pk,
                    incident_id=loss.pk,
                    expected_revision=loss.revision,
                    cancel=True,
                )
            )
        store(lease, rows, attempt)

    with monkeypatch.context() as publishing:
        publishing.setattr(runtime, "_store", cancel_before_publish)
        job = run_morning_schedule(plant, monkeypatch)
    assert cancelled
    assert (job.status, job.attempts) == ("succeeded", 0)
    assert _past_sources(plant) == {TODAY: "changed", TOMORROW: "changed", AFTER: "changed"}
    loss.refresh_from_db()
    assert loss.revision == 2
    assert loss.cancelled_at is not None
    issued = MethodIssue.objects.get(plant=plant, target_date=TOMORROW)
    assert issued.inputs["incident_revision_ids"] == [original_pin]
    actual = _figures(plant)

    _clear_issues()
    KeptPast.objects.all().delete()
    run_morning_schedule(plant, monkeypatch)
    assert actual == _figures(plant)


def _version_figures(plant: Plant) -> list[object]:
    from pyracast.plants.models import MethodIssueVersion

    rows = (
        MethodIssueVersion.objects.filter(plant=plant)
        .select_related("issue")
        .order_by("issue__target_date", "version_number")
    )
    return [
        (
            row.issue.target_date,
            row.version_number,
            row.steps,
            row.stages,
            (row.payloads or {}).get("60", {}).get("intervals"),
            row.inputs,
            {
                key: value
                for key, value in row.diagnostics.items()
                if key not in ("compute_seconds", "past")
            },
        )
        for row in rows
    ]


def test_outage_update_takes_kept_past_without_reading_weather_history(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts import (
        forecast_update_reconcile,
        forecast_update_runtime,
        inputs,
    )
    from pyracast.plants.models import ForecastUpdateState, MethodIssueVersion

    member = User.objects.get(username=_MEMBER_TOMORROW)
    _with_stations(plant, member, 10)
    run_morning_schedule(plant, monkeypatch)
    kept_past.approve(kept_past.begin_judge(plant.pk))

    target_ids = {
        run["id"]
        for row in MethodIssue.objects.filter(plant=plant)
        for run in row.inputs["target_runs"].values()
    }
    history_ids = set(HostedRun.objects.values_list("pk", flat=True)) - target_ids

    # Enter tomorrow's station loss after the morning has issued.
    t_start, _ = local_day_bounds(TOMORROW, plant.region.timezone)
    entry_time = REFERENCE + 40 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: entry_time)
    create_incidents(
        WorkspaceMember(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        periods=((t_start + 10 * HOUR, t_start + 13 * HOUR),),
        kind="maintenance",
        title="",
        notes="",
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[3, 4],
        available_dc_mw=None,
    )
    forecast_update_reconcile.reconcile_forecast_updates(entry_time)
    states = list(ForecastUpdateState.objects.filter(plant=plant).order_by("pk"))
    assert states

    read_ids: list[int] = []
    real_read = inputs.SharedWork.read_weather_rows

    def record_reads(self: inputs.SharedWork, chosen_ids: object) -> list[object]:
        ids = list(chosen_ids)  # type: ignore[call-overload]
        read_ids.extend(ids)
        return real_read(self, ids)  # type: ignore[return-value]

    monkeypatch.setattr(inputs.SharedWork, "read_weather_rows", record_reads)
    for state in states:
        forecast_update_runtime.deliver_forecast_update(state.pk, bypass_admission=True)

    assert not ForecastUpdateState.objects.filter(plant=plant).exists()
    versions = list(
        MethodIssueVersion.objects.filter(plant=plant)
        .select_related("issue")
        .order_by("issue__target_date")
    )
    assert versions
    assert all(row.diagnostics.get("past") == "kept" for row in versions)
    assert read_ids
    assert set(read_ids) <= target_ids
    assert not (set(read_ids) & history_ids)
    kept_versions = _version_figures(plant)

    # Compare against a fresh full forecast update (KeptPast emptied).
    MethodIssueVersion.objects.filter(plant=plant).delete()
    KeptPast.objects.all().delete()
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=entry_time)
    forecast_update_reconcile.reconcile_forecast_updates(entry_time)
    for state in ForecastUpdateState.objects.filter(plant=plant).order_by("pk"):
        forecast_update_runtime.deliver_forecast_update(state.pk, bypass_admission=True)
    full_versions = list(MethodIssueVersion.objects.filter(plant=plant))
    assert all(row.diagnostics.get("past") == "missing" for row in full_versions)
    assert kept_versions == _version_figures(plant)

    # Yesterday's station loss via outage update must NOT reuse kept past.
    y_start, _ = local_day_bounds(TODAY - DAY, plant.region.timezone)
    later = REFERENCE + 50 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: later)
    create_incidents(
        WorkspaceMember(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        periods=((y_start + 10 * HOUR, y_start + 15 * HOUR),),
        kind="maintenance",
        title="",
        notes="",
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[3, 4],
        available_dc_mw=None,
    )
    forecast_update_reconcile.reconcile_forecast_updates(later)
    for state in ForecastUpdateState.objects.filter(plant=plant).order_by("pk"):
        forecast_update_runtime.deliver_forecast_update(state.pk, bypass_admission=True)
    latest_v2 = {
        row.issue.target_date: row.diagnostics.get("past")
        for row in MethodIssueVersion.objects.filter(plant=plant, version_number=2).select_related(
            "issue"
        )
    }
    assert latest_v2[TOMORROW] == "selection"
    assert latest_v2[AFTER] == "selection"


def test_grid_limit_updates_reuse_the_past_and_match_full_calculation(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from django.test import Client

    from pyracast.method_forecasts import forecast_update_runtime
    from pyracast.orchestration import background
    from pyracast.plants.models import ForecastUpdateState, MethodIssueVersion

    run_morning_schedule(plant, monkeypatch)
    kept_past.approve(kept_past.begin_judge(plant.pk))
    monkeypatch.setattr(background, "make_broker", lambda **_: StubBroker())
    client = Client()
    client.force_login(User.objects.get(username=_MEMBER_TOMORROW))
    scope = f"/api/tenants/{plant.region.tenant_id}/regions/{plant.region_id}/plants/{plant.pk}"
    url = f"{scope}/outages/"
    original = MethodIssue.objects.get(plant=plant, target_date=TOMORROW)
    assert original.payloads

    def deliver(number: int, source: str) -> dict[date, MethodIssueVersion]:
        jobs = ForecastUpdateState.objects.filter(plant=plant).order_by("pk")
        for job_id in jobs.values_list("pk", flat=True):
            forecast_update_runtime.deliver_forecast_update(job_id, bypass_admission=True)
        assert not jobs.exists()
        rows = MethodIssueVersion.objects.filter(plant=plant, version_number=number).select_related(
            "issue"
        )
        versions = {row.issue.target_date: row for row in rows}
        assert {day: row.diagnostics.get("past") for day, row in versions.items()} == dict.fromkeys(
            (TODAY, TOMORROW, AFTER), source
        )
        return versions

    def check_update(number: int) -> float:
        # Roll back the full calculation so both paths see the same pending jobs and revisions.
        with transaction.atomic():
            KeptPast.objects.filter(plant=plant).delete()
            full = deliver(number, "missing")
            transaction.set_rollback(True)
        kept = deliver(number, "kept")
        for day, row in kept.items():
            assert row.incident_revision_ids == full[day].incident_revision_ids
            assert row.inputs == full[day].inputs
            assert row.steps == full[day].steps
            assert row.stages == full[day].stages
            assert set(row.payloads) == {"15", "60"}
            assert row.payloads == full[day].payloads
        return float(kept[TOMORROW].payloads["60"]["energy_mwh"])

    now = REFERENCE + 40 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: now)
    payload = {
        "kind": "grid",
        "title": "",
        "effect": "grid_limit",
        "starts_at": (now - 10 * MINUTE).isoformat(),
        "grid_limit_mw": 1,
    }
    created = client.post(url, payload, content_type="application/json")
    assert created.status_code == 201, created.content
    limited = check_update(1)

    now += MINUTE
    detail = f"{url}{created.json()['id']}/"
    changed = client.put(
        detail,
        payload | {"expected_revision": 1, "grid_limit_mw": 0},
        content_type="application/json",
    )
    assert changed.status_code == 200, changed.content
    stopped = check_update(2)

    now += MINUTE
    ended = client.post(
        f"{detail}resolve/",
        {"expected_revision": 2, "ends_at": now.isoformat()},
        content_type="application/json",
    )
    assert ended.status_code == 200, ended.content
    restored = check_update(3)
    assert 0 <= stopped < limited < restored
    assert restored == original.payloads["60"]["energy_mwh"]


def test_outage_update_rolls_back_before_first_version_and_recalculates_in_full_once(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts import forecast_update_reconcile, forecast_update_runtime
    from pyracast.plants.models import ForecastUpdateState, MethodIssueVersion

    member = User.objects.get(username=_MEMBER_TOMORROW)
    _with_stations(plant, member, 10)
    run_morning_schedule(plant, monkeypatch)
    kept_past.approve(kept_past.begin_judge(plant.pk))

    t_start, _ = local_day_bounds(TOMORROW, plant.region.timezone)
    entry_time = REFERENCE + 40 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: entry_time)
    create_incidents(
        WorkspaceMember(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        periods=((t_start + 10 * HOUR, t_start + 13 * HOUR),),
        kind="maintenance",
        title="",
        notes="",
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[3, 4],
        available_dc_mw=None,
    )
    forecast_update_reconcile.reconcile_forecast_updates(entry_time)
    (state,) = ForecastUpdateState.objects.filter(plant=plant)
    assert state.attempts == 0

    real_verify = kept_past.Trial.verify
    verify_calls = 0
    versions_at_verify: list[int] = []

    def fail_on_second_group(trial: kept_past.Trial) -> None:
        nonlocal verify_calls
        verify_calls += 1
        versions_at_verify.append(MethodIssueVersion.objects.filter(plant=plant).count())
        if verify_calls == 2:
            KeptPast.objects.all().delete()
        real_verify(trial)

    monkeypatch.setattr(kept_past.Trial, "verify", fail_on_second_group)
    forecast_update_runtime.deliver_forecast_update(state.pk, bypass_admission=True)

    # Zero versions existed when verification ran and failed on the second group.
    assert versions_at_verify[:2] == [0, 0]
    assert not ForecastUpdateState.objects.filter(plant=plant).exists()
    versions = list(
        MethodIssueVersion.objects.filter(plant=plant)
        .select_related("issue")
        .order_by("issue__target_date")
    )
    assert {row.issue.target_date for row in versions} >= {TOMORROW, AFTER}
    assert all(row.diagnostics.get("past") == "changed" for row in versions)
    after_rollback = _version_figures(plant)

    MethodIssueVersion.objects.filter(plant=plant).delete()
    KeptPast.objects.all().delete()
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=entry_time)
    forecast_update_reconcile.reconcile_forecast_updates(entry_time)
    monkeypatch.setattr(kept_past.Trial, "verify", real_verify)
    for retry_state in ForecastUpdateState.objects.filter(plant=plant):
        forecast_update_runtime.deliver_forecast_update(retry_state.pk, bypass_admission=True)
    assert after_rollback == _version_figures(plant)


def test_outage_update_keeps_pinned_older_fit_and_recorded_reading_age(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.shared_correction.centre_version import CENTRE_VERSIONS, OPEN_BLEND_V7

    run_morning_schedule(plant, monkeypatch)
    kept_past.approve(kept_past.begin_judge(plant.pk))
    rows = list(MethodIssue.objects.filter(target_date=TOMORROW))
    assert len(rows) == 1
    row = rows[0]

    # 1. A row pinned to another fit must not reuse or overwrite the day's kept past.
    current_fit = CENTRE_VERSIONS[OPEN_BLEND_V7].fit_on(TOMORROW)
    other_fit = next(fit for fit in CENTRE_VERSIONS[OPEN_BLEND_V7].fits if fit != current_fit)
    current_body = bytes(KeptPast.objects.filter(target_date=TOMORROW).earliest("pk").body)
    pinned_inputs = {
        **row.inputs,
        "calculation": {**row.inputs["calculation"], "fit": other_fit.digests},
    }
    row.inputs = pinned_inputs
    again = updated([row], row.capacity)
    assert again[row.pk].diagnostics.get("past") == "full_record_required"
    assert bytes(KeptPast.objects.filter(target_date=TOMORROW).earliest("pk").body) == current_body

    # 2. A row with no recorded old_readings must NOT gain old_readings when reusing a kept past
    # whose last_read is older than last_readable.
    from pyracast.method_forecasts import past_codec

    kp = KeptPast.objects.filter(target_date=TOMORROW).earliest("pk")
    stored = past_codec.decode(bytes(kp.body), kept_past._key(kp, plant.region.tenant_id))
    kp.last_read = TODAY - 10 * DAY
    kp.body = past_codec.encode(stored, kept_past._key(kp, plant.region.tenant_id))
    kp.save(update_fields=["last_read", "body"])
    row.inputs = {
        **row.inputs,
        "calculation": {
            key: value for key, value in row.inputs["calculation"].items() if key != "old_readings"
        },
    }
    row.inputs["calculation"]["fit"] = current_fit.digests
    reused = updated([row], row.capacity)[row.pk]
    assert reused.diagnostics.get("past") == "kept"
    assert "old_readings" not in reused.inputs["calculation"]  # type: ignore[operator]

    # 3. A row pinned to an older meter snapshot subset misses selection and computes in full.
    if len(row.inputs["meter_snapshot_ids"]) > 1:
        row.inputs = {
            **row.inputs,
            "meter_snapshot_ids": row.inputs["meter_snapshot_ids"][:-1],
        }
        older_meter = updated([row], row.capacity)[row.pk]
        assert older_meter.diagnostics.get("past") == "selection"


def test_overlapping_partial_outage_intra_hour_boundary_stays_bit_equal(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pyracast.method_forecasts import forecast_update_reconcile, forecast_update_runtime
    from pyracast.plants.models import ForecastUpdateState, MethodIssueVersion

    member = User.objects.get(username=_MEMBER_TOMORROW)
    y_start, _ = local_day_bounds(TODAY - DAY, plant.region.timezone)

    # First partial outage yesterday: 72.82 MWp across 10:00..15:00 before the morning issue.
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - 20 * MINUTE)
    create_incidents(
        WorkspaceMember(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        periods=((y_start + 10 * HOUR, y_start + 15 * HOUR),),
        kind="maintenance",
        title="",
        notes="",
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=72.82,
    )
    run_morning_schedule(plant, monkeypatch)
    kept_past.approve(kept_past.begin_judge(plant.pk))

    # Add an overlapping looser limit (88 MWp) from 12:10 to 13:00 yesterday. Combined effective
    # DC stays 72.82 MWp, yet base_record splits [12:00, 13:00) at 12:10 (1 ULP rounding shift).
    entry_time = REFERENCE + 40 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: entry_time)
    create_incidents(
        WorkspaceMember(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        periods=((y_start + 12 * HOUR + 10 * MINUTE, y_start + 13 * HOUR),),
        kind="maintenance",
        title="",
        notes="",
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=88.0,
    )
    forecast_update_reconcile.reconcile_forecast_updates(entry_time)
    for state in ForecastUpdateState.objects.filter(plant=plant).order_by("pk"):
        forecast_update_runtime.deliver_forecast_update(state.pk, bypass_admission=True)
    with_kept = _version_figures(plant)
    kept_sources = {
        row.issue.target_date: row.diagnostics.get("past")
        for row in MethodIssueVersion.objects.filter(plant=plant).select_related("issue")
    }

    MethodIssueVersion.objects.filter(plant=plant).delete()
    ForecastUpdateState.objects.filter(plant=plant).delete()
    KeptPast.objects.all().delete()
    Plant.objects.filter(pk=plant.pk).update(forecast_updates_dirty_since=entry_time)
    forecast_update_reconcile.reconcile_forecast_updates(entry_time)
    for state in ForecastUpdateState.objects.filter(plant=plant).order_by("pk"):
        forecast_update_runtime.deliver_forecast_update(state.pk, bypass_admission=True)

    assert kept_sources[TOMORROW] == "selection"
    assert kept_sources[AFTER] == "selection"
    assert with_kept == _version_figures(plant)


def _late_icon_for_today(plant: Plant, arrival: datetime) -> None:
    from pyracast.openmeteo.series import Model
    from tests.support.morning_history import seed_weather_history

    # Today's ICON changes the full selection without changing tomorrow's learnt period.
    seed_weather_history(
        float(plant.region.latitude),
        float(plant.region.longitude),
        TODAY,
        TODAY,
        models=(Model.ICON_GLOBAL,),
        fetched_at=arrival,
    )


def test_background_preparation_refreshes_weather_evidence_when_full_selection_changes(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare_at_night(monkeypatch)
    kept_past.approve(kept_past.begin_judge(plant.pk))
    _late_icon_for_today(plant, NIGHT + 20 * MINUTE)

    # Second preparation runs before morning without deleting the existing KeptPast rows.
    second_run = NIGHT + 30 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: second_run)
    assert past_preparation.prepare_plant(plant.pk, second_run)

    run_morning_schedule(plant, monkeypatch)
    kept_sources = _past_sources(plant)
    kept_figures = _figures(plant)
    assert kept_sources[TOMORROW] == "kept"

    _clear_issues()
    KeptPast.objects.all().delete()
    run_morning_schedule(plant, monkeypatch)
    assert kept_figures == _figures(plant)


def test_background_preparation_recomputes_a_past_invalidated_during_weather_refresh(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare_at_night(monkeypatch)
    kept_past.approve(kept_past.begin_judge(plant.pk))
    _late_icon_for_today(plant, NIGHT + 20 * MINUTE)
    second_run = NIGHT + 30 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: second_run)
    full = DayForecast(TOMORROW, "issued", (), (), DayDiagnostics({}, {}, 0.0, 0, 0), None)
    different = replace(full, diagnostics=replace(full.diagnostics, blend_mwh=-0.0))

    def invalidate_during_refresh(prepared: Prepared, day: date) -> KeptWeather:
        if day == TOMORROW:
            judgement = kept_past.begin_judge(plant.pk)
            assert committed_elsewhere(lambda: kept_past.compare(judgement, full, different))
        return kept_past.kept_weather_for(prepared, day)

    monkeypatch.setattr(past_preparation, "kept_weather_for", invalidate_during_refresh)
    assert past_preparation.prepare_plant(plant.pk, second_run)

    assert not kept_past.approved(plant.pk)
    rows = KeptPast.objects.filter(plant=plant, target_date=TOMORROW)
    assert set(rows.values_list("prepared_at", flat=True)) == {second_run}


def test_weather_evidence_cannot_restore_a_past_invalidated_by_a_judgement(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _prepare_at_night(monkeypatch)
    candidate, call = next(
        (candidate, call)
        for candidate, call, _ in past_preparation._read(plant.pk, NIGHT)
        if candidate.source.day == TOMORROW
    )
    row = candidate.rows().filter(prepared_at__isnull=False).earliest("pk")
    stored = kept_past.restore(row, candidate.tenant)
    weather = kept_past.kept_weather_for(call, TOMORROW)
    judgement = kept_past.begin_judge(plant.pk)
    full = DayForecast(TOMORROW, "issued", (), (), DayDiagnostics({}, {}, 0.0, 0, 0), None)
    different = replace(full, diagnostics=replace(full.diagnostics, blend_mwh=-0.0))
    assert committed_elsewhere(lambda: kept_past.compare(judgement, full, different))

    assert not candidate.refresh_weather(row, stored.past, weather)
    current = KeptPast.objects.get(pk=row.pk)
    assert current.prepared_at is None
    assert (
        current.due_at,
        current.dispatched_at,
        current.lease_expires_at,
        current.finished_at,
    ) == (row.due_at, row.dispatched_at, row.lease_expires_at, row.finished_at)


def test_interrupted_judgement_blocks_its_plant_while_another_reuses_and_judges(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    run_morning_schedule(plant, monkeypatch)
    expected = _figures(plant)
    _clear_issues()
    kept_past.approve(kept_past.begin_judge(plant.pk + 2))

    other = plant.pk + 1
    started = REFERENCE + HOUR
    monkeypatch.setattr(timezone, "now", lambda: started)
    abandoned = committed_elsewhere(lambda: kept_past.begin_judge(other))
    assert not kept_past.approved(other)
    run_morning_schedule(plant, monkeypatch)
    assert _past_sources(plant) == dict.fromkeys((TODAY, TOMORROW, AFTER), "kept")
    assert _figures(plant) == expected

    assert health_count("past_difference", started) == 0
    assert health_count("past_difference", started + HOUR) == 1
    monkeypatch.setattr(timezone, "now", lambda: started)
    with caplog.at_level("INFO"):
        assert past_preparation.prepare_plant(plant.pk, started)
    assert any(f"plant={plant.pk} " in m and "comparison=equal" in m for m in caplog.messages)
    assert kept_past.approved(plant.pk)
    assert not kept_past.approved(other)

    now = started + LEASE
    monkeypatch.setattr(timezone, "now", lambda: now)
    kept_past.judge_due(plant.pk, now)
    assert health_count("past_difference", now) == 1

    # An old comparison returning after recovery has no authority over a new comparison.
    next_judgement = kept_past.begin_judge(other)
    kept_past.approve(abandoned)
    assert ServiceCursor.objects.filter(pk=next_judgement.pk).exists()
    kept_past.approve(next_judgement)
    assert not kept_past.approved(other)

    monkeypatch.setattr(timezone, "now", lambda: now + DAY)
    assert kept_past.approved(other)
    assert health_count("past_difference", now + DAY) == 0


def test_replacing_a_judgement_quarantines_its_plant_and_ignores_the_old_difference(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE)
    kept_past.approve(kept_past.begin_judge(plant.pk))
    abandoned = kept_past.begin_judge(plant.pk)
    replacement = kept_past.begin_judge(plant.pk)

    assert health_count("past_difference", REFERENCE) == 1
    assert not kept_past.approved(plant.pk)

    next_day = REFERENCE + DAY
    monkeypatch.setattr(timezone, "now", lambda: next_day)
    kept_past.approve(replacement)
    assert kept_past.approved(plant.pk)
    assert health_count("past_difference", next_day) == 0

    full = DayForecast(TOMORROW, "issued", (), (), DayDiagnostics({}, {}, 0.0, 0, 0), None)
    different = replace(full, diagnostics=replace(full.diagnostics, blend_mwh=-0.0))
    assert kept_past.compare(abandoned, full, different) == "day.diagnostics.blend_mwh"
    assert kept_past.approved(plant.pk)
    assert health_count("past_difference", next_day) == 0


@pytest.mark.parametrize("next_day", [False, True], ids=["same-day", "after-midnight"])
def test_failed_judgement_write_cannot_publish_suspect_pinned_outage_figures(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, next_day: bool
) -> None:
    from pyracast.method_forecasts import forecast_update_reconcile, forecast_update_runtime
    from pyracast.plants.models import ForecastUpdateState, MethodIssueVersion

    member = User.objects.get(username=_MEMBER_TOMORROW)
    _with_stations(plant, member, 10)
    first = REFERENCE + HOUR
    second = first + MINUTE
    runs = CentreRun.objects.filter(source=Source.MET_OFFICE, day=TOMORROW)
    assert runs.update(published_at=second, first_seen_at=second, read_at=second)
    keep_past = kept_past.Candidate.keep
    distorted = False

    def keep_different_past(
        candidate: kept_past.Candidate,
        past: DayPast,
        last: date | None,
        weather: KeptWeather,
    ) -> None:
        nonlocal distorted
        base = past.latest.with_centres
        if (
            past.day == TOMORROW
            and base is not None
            and MET_OFFICE not in past.members.with_centres
        ):
            distorted = True
            whole = replace(base.whole, levels={m: v * 0.99 for m, v in base.whole.levels.items()})
            past = replace(
                past, latest=replace(past.latest, with_centres=replace(base, whole=whole))
            )
        keep_past(candidate, past, last, weather)

    with monkeypatch.context() as faulty:
        faulty.setattr(kept_past.Candidate, "keep", keep_different_past)
        run_morning_schedule(plant, monkeypatch)
    assert distorted
    kept_past.approve(kept_past.begin_judge(plant.pk + 1))
    compare = kept_past.compare

    def fail_difference_write(
        judgement: ServiceCursor, full: DayForecast, applied: DayForecast, *, morning: date | None
    ) -> str:
        assert full.day == TOMORROW
        assert kept_past.first_difference(full, applied)
        with psycopg.connect(**connection.get_connection_params()) as holder, short_lock_timeout():
            holder.execute(
                sql.SQL(_SHARE_LOCK_SQL).format(sql.Identifier(ServiceCursor._meta.db_table))
            )
            return compare(judgement, full, applied, morning=morning)

    monkeypatch.setattr(timezone, "now", lambda: first)
    with monkeypatch.context() as locked_writer:
        locked_writer.setattr(kept_past, "compare", fail_difference_write)
        with pytest.raises(OperationalError, match="lock timeout"):
            past_preparation.prepare_plant(plant.pk, first)
    assert not kept_past.approved(plant.pk)
    connection.close()

    monkeypatch.setattr(timezone, "now", lambda: second)
    with caplog.at_level("INFO"):
        assert past_preparation.prepare_plant(plant.pk, second)
    assert any(f"day={TOMORROW} comparison=equal" in m for m in caplog.messages)
    assert not kept_past.approved(plant.pk)
    assert health_count("past_difference", second) == 1

    t_start, _ = local_day_bounds(TOMORROW, plant.region.timezone)
    entry = t_start + 5 * MINUTE if next_day else second + MINUTE
    monkeypatch.setattr(timezone, "now", lambda: entry)
    if next_day:
        assert kept_past.approved(plant.pk)
        assert health_count("past_difference", entry) == 0
    (loss,) = create_incidents(
        WorkspaceMember(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        periods=((t_start + 10 * HOUR, t_start + 13 * HOUR),),
        kind="maintenance",
        title="",
        notes="",
        effect=OutageEffect.STATIONS_OUT,
        stations_out=[3, 4],
        available_dc_mw=None,
    )

    def deliver() -> None:
        forecast_update_reconcile.reconcile_forecast_updates(entry)
        for state in ForecastUpdateState.objects.filter(plant=plant).order_by("pk"):
            forecast_update_runtime.deliver_forecast_update(state.pk, bypass_admission=True)

    versions = MethodIssueVersion.objects.filter(plant=plant).order_by("issue_id")
    figures = versions.values_list("issue_id", "incident_revision_ids", "payloads", "inputs")
    assert not versions.exists()
    with transaction.atomic(), monkeypatch.context() as full:
        full.setattr(kept_past, "enabled", lambda: False)
        deliver()
        expected = list(figures.all())
        transaction.set_rollback(True)

    deliver()
    connection.close()
    actual = list(figures.all())
    assert len(actual) == len(expected) == 2
    assert kept_past.first_difference(expected, actual) == ""
    pin = loss.revisions.get(revision=loss.revision).pk
    assert all(version.incident_revision_ids == [pin] for version in versions)
    assert {version.diagnostics.get("past") for version in versions} == {
        "kept" if next_day else "past_difference"
    }


def test_morning_issue_batches_fingerprint_queries_across_ahead_days(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_morning_schedule(plant, monkeypatch)
    _clear_issues()
    kept_past.approve(kept_past.begin_judge(plant.pk))
    with CaptureQueriesContext(connection) as queries:
        run_morning_schedule(plant, monkeypatch)
    assert _past_sources(plant) == {TODAY: "kept", TOMORROW: "kept", AFTER: "kept"}
    # Ahead (2 days): 1 query in begin + 1 in verify; Today (1 day): 1 in begin + 1 in verify.
    fingerprint_queries = [item["sql"] for item in queries if "sha256(record_send(" in item["sql"]]
    assert len(fingerprint_queries) == 4


def test_batch_verify_fails_on_second_candidate_change_and_handles_empty_or_timeout(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_morning_schedule(plant, monkeypatch)
    kept_past.approve(kept_past.begin_judge(plant.pk))
    now = REFERENCE + HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)
    entries = past_preparation._read(plant.pk, now)
    by_day = {
        candidate.source.day: (candidate, prepared_day) for candidate, prepared_day, _ in entries
    }
    tomorrow_cand, tomorrow_prep = by_day[TOMORROW]
    after_cand, after_prep = by_day[AFTER]
    site = tomorrow_cand.source.site

    # Empty day group issues zero queries.
    with CaptureQueriesContext(connection) as empty_queries:
        assert kept_past.Candidate.of_group(site, (), now, now) == {}
    assert not empty_queries

    assert tomorrow_cand.applied(tomorrow_prep) is not None
    assert after_cand.applied(after_prep) is not None
    assert tomorrow_cand.used is not None
    assert after_cand.used is not None

    # Second candidate's KeptPast row replaced -> batch verify fails on second candidate in 1 query.
    original_body = bytes(after_cand.used.body)
    KeptPast.objects.filter(pk=after_cand.used.pk).update(body=b"tampered")
    trial = kept_past.Trial({TOMORROW: tomorrow_cand, AFTER: after_cand})
    with (
        CaptureQueriesContext(connection) as verify_queries,
        pytest.raises(kept_past.PastChangedError),
    ):
        trial.verify()
    assert len([q for q in verify_queries if "sha256(record_send(" in q["sql"]]) == 1
    assert after_cand.reason == "replaced"
    assert trial.changed
    assert not trial.candidates
    KeptPast.objects.filter(pk=after_cand.used.pk).update(body=original_body)

    # Timeout during Trial.begin falls back cleanly with reason "timeout".
    def raise_timeout(*_: object, **__: object) -> dict[date, object]:
        raise OperationalError("timeout") from psycopg.errors.QueryCanceled("timeout")

    with monkeypatch.context() as patch:
        patch.setattr(kept_past, "fingerprints", raise_timeout)
        fallback = kept_past.Trial().begin(site, tomorrow_prep, now, days=(TOMORROW, AFTER))
    assert fallback.days is not None
    assert fallback.days.source == {TOMORROW: "timeout", AFTER: "timeout"}
    assert not fallback.days.keep

    # Change affecting only AFTER's learnt window (CentreRun on TODAY) leaves TOMORROW matching
    # and fails batch verify specifically on the second candidate with reason "inputs".
    updated_count = CentreRun.objects.filter(day=TODAY).update(seconds=99.5)
    assert updated_count > 0
    assert tomorrow_cand.fingerprint == tomorrow_cand.source.fingerprint()
    trial = kept_past.Trial({TOMORROW: tomorrow_cand, AFTER: after_cand})
    with pytest.raises(kept_past.PastChangedError):
        trial.verify()
    assert after_cand.reason == "inputs"
    assert trial.changed


def test_operator_fleet_stop_inserted_during_batch_row_checks_aborts_ahead_publication(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_morning_schedule(plant, monkeypatch)
    expected = _figures(plant)
    _clear_issues()
    kept_past.approve(kept_past.begin_judge(plant.pk))

    real_row_current = kept_past.Candidate._row_current
    stopped = False

    def stop_after_first_row(candidate: kept_past.Candidate, used: KeptPast) -> bool:
        nonlocal stopped
        ok = real_row_current(candidate, used)
        if ok and not stopped:
            stopped = True
            committed_elsewhere(
                lambda: ServiceCursor.objects.create(
                    scope=kept_past.PAST_DIFFERENCE, updated_at=REFERENCE
                )
            )
        return ok

    monkeypatch.setattr(kept_past.Candidate, "_row_current", stop_after_first_row)
    run_morning_schedule(plant, monkeypatch)
    assert stopped
    assert _past_sources(plant) == {TODAY: "changed", TOMORROW: "changed", AFTER: "changed"}
    assert _figures(plant) == expected


def test_candidate_of_group_reads_unprefetched_region_inside_storage_lock_timeout(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from time import monotonic

    from pyracast.plants.models import PlantMethodFacts
    from pyracast.regions.models import Region

    run_morning_schedule(plant, monkeypatch)
    now = REFERENCE + HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)
    candidate, prepared_day, _ = past_preparation._read(plant.pk, now)[0]
    unprefetched_facts = PlantMethodFacts.objects.get(pk=candidate.source.site.facts.pk)
    unprefetched_site = replace(candidate.source.site, facts=unprefetched_facts)

    started = monotonic()
    with locked(Region._meta.db_table):
        fallback = kept_past.Trial().begin(unprefetched_site, prepared_day, now, days=(TOMORROW,))
    elapsed = monotonic() - started
    assert elapsed < 1.0
    assert fallback.days is not None
    assert fallback.days.source == {TOMORROW: "locked"}
    assert not fallback.days.keep


def test_applied_prefilters_members_in_sql_and_preserves_not_learnt_reason(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_morning_schedule(plant, monkeypatch)
    now = REFERENCE + HOUR
    monkeypatch.setattr(timezone, "now", lambda: now)
    _prepare_at_night(monkeypatch, now=now)
    entries = past_preparation._read(plant.pk, now)
    tomorrow_cand, tomorrow_prep, _ = next(
        entry for entry in entries if entry[0].source.day == TOMORROW
    )

    # Put the non-matching ordinary-member row (without GFS) earliest, then WITH_CENTRES, then
    # _WITHOUT_MET_OFFICE so tie-breaking on frozen `now` is deterministic.
    without_gfs_key = kept_past.members_key(
        past_preparation._without(Member.GFS, past_schedule.WITH_CENTRES)
    )
    with_centres_key = kept_past.members_key(past_schedule.WITH_CENTRES)
    KeptPast.objects.filter(plant=plant, target_date=TOMORROW, members=without_gfs_key).update(
        prepared_at=now - timedelta(minutes=10)
    )
    KeptPast.objects.filter(plant=plant, target_date=TOMORROW, members=with_centres_key).update(
        prepared_at=now - timedelta(minutes=5)
    )

    decoded: list[bytes] = []
    real_decode = past_codec.decode

    def spy_decode(body: bytes, key: bytes) -> past_codec.StoredPast:
        decoded.append(key)
        return real_decode(body, key)

    with monkeypatch.context() as patch:
        patch.setattr(past_codec, "decode", spy_decode)
        with CaptureQueriesContext(connection) as queries:
            result = tomorrow_cand.applied(tomorrow_prep)
    assert result is not None
    assert tomorrow_cand.used is not None
    assert bytes(tomorrow_cand.used.members) != without_gfs_key
    assert any('"method_forecasts_keptpast"."members" IN (' in item["sql"] for item in queries)
    assert len(decoded) == 1

    # Matching ordinary-member row raising NotLearntError stops before mismatched centre variants.
    decoded.clear()

    def raise_dcac(*_: object, **__: object) -> DayForecast:
        raise NotLearntError("outside_what_was_learnt:dcac")

    with monkeypatch.context() as patch:
        patch.setattr(past_codec, "decode", spy_decode)
        patch.setattr(kept_past, "apply_day", raise_dcac)
        assert tomorrow_cand.applied(tomorrow_prep) is None
    assert tomorrow_cand.reason == "outside_what_was_learnt:dcac"
    assert len(decoded) == 1

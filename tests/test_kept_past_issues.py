"""A plant's kept past from its preparation at night to the forecasts of the day, by version 7."""

from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.incidents.models import OutageEffect
from pyracast.incidents.operations import create_incidents
from pyracast.local_time import local_day_bounds

from pyracast.method_forecasts import issue, kept_past, past_preparation, past_schedule
from pyracast.method_forecasts.background_admission import BackgroundKind, Resource
from pyracast.method_forecasts.background_candidates import (
    ranked_background_candidates,
    reserve_background_candidate,
)
from pyracast.method_forecasts.models import KeptPast, MethodCheck, MethodSlotJob
from pyracast.method_forecasts.past_build import BUILD
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.models import MethodIssue, Plant
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.runs import (
    cloud_run,
    ensemble_run,
    evening_run,
    morning_run,
    weathernext_runs,
)
from tests.support.centre_weather import keep
from tests.support.clouded_morning import SITE, clouded_plant, updated
from tests.support.morning_history import (
    AFTER,
    HOUR,
    REFERENCE,
    TODAY,
    TOMORROW,
    run_morning_schedule,
)
from tests.support.prepared_rows import prepared
from tests.support.refused_tables import locked

pytestmark = pytest.mark.django_db(transaction=True)

RECORD_DAYS = 31
MINUTE = timedelta(minutes=1)
# After the recorded weather of the seeded days has come.
NIGHT = REFERENCE - 90 * MINUTE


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
    past_preparation.deliver_past(candidate.job_id)
    return KeptPast.objects.get(pk=candidate.job_id)


def _logged(caplog: pytest.LogCaptureFixture) -> list[dict[str, str]]:
    return [
        dict(part.split("=", 1) for part in message.split()[1:])
        for message in caplog.messages
        if message.startswith("past_issue ")
    ]


def _states(caplog: pytest.LogCaptureFixture) -> dict[date, str]:
    return {date.fromisoformat(line["day"]): line["state"] for line in _logged(caplog)}


def _figures(plant: Plant) -> list[object]:
    rows = MethodIssue.objects.filter(plant=plant).order_by("slot_at", "target_date")
    return [
        (row.target_date, row.status, row.version, row.steps, row.stages, row.inputs)
        for row in rows
    ]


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
    assert KeptPast.objects.filter(prepared_at__isnull=False).count() == 8
    # Without weather for the days ahead no forecast can judge the pasts yet.
    assert not kept_past.approved()

    caplog.clear()
    run_morning_schedule(plant, monkeypatch)
    full_figures = _figures(plant)
    full_states = _states(caplog)
    MethodIssue.objects.all().delete()
    MethodCheck.objects.all().delete()
    MethodSlotJob.objects.all().delete()

    caplog.clear()
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE + HOUR)
    KeptPast.objects.filter(pk=prepared_row.pk).update(due_at=REFERENCE)
    past_preparation.deliver_past(prepared_row.pk)
    assert sum("past_judge" in message for message in caplog.messages) == 1
    assert kept_past.approved()

    caplog.clear()
    run_morning_schedule(plant, monkeypatch)
    kept_figures = _figures(plant)
    kept_states = _states(caplog)

    assert [row[:2] for row in full_figures] == [  # type: ignore[index]
        (day, "issued") for day in (TODAY, TOMORROW, AFTER)
    ]
    assert full_figures == kept_figures
    assert full_states == {TODAY: "not_approved", TOMORROW: "not_approved", AFTER: "not_approved"}
    assert kept_states == {TODAY: "kept", TOMORROW: "kept", AFTER: "kept"}


def test_an_outage_of_the_day_is_computed_in_full_and_keeps_the_past(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    run_morning_schedule(plant, monkeypatch)
    KeptPast.objects.all().delete()
    caplog.set_level("INFO")
    caplog.clear()
    rows = list(MethodIssue.objects.filter(target_date__gt=TODAY).order_by("target_date"))
    updated(rows, rows[0].capacity)
    assert KeptPast.objects.filter(prepared_at__isnull=False).count() == 2
    calls = {fields["call"] for fields in _logged(caplog) if fields["state"] == "full"}
    assert calls == {"full"}


def test_a_past_that_is_gone_before_the_publication_leads_to_a_full_calculation(
    plant: Plant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Of the morning and of the renewal after it."""
    run_morning_schedule(plant, monkeypatch)
    kept_past.approve(plant.pk)
    expected = _figures(plant)
    MethodIssue.objects.all().delete()
    MethodCheck.objects.all().delete()
    MethodSlotJob.objects.all().delete()
    used: list[set[date]] = []
    verify = kept_past.Trial.verify

    def emptied_meanwhile(trial: kept_past.Trial) -> None:
        used.append({day for day, one in trial.candidates.items() if one.used})
        if used[-1]:
            KeptPast.objects.all().delete()
        verify(trial)

    monkeypatch.setattr(kept_past.Trial, "verify", emptied_meanwhile)
    run_morning_schedule(plant, monkeypatch)
    assert used == [{TOMORROW, AFTER}, set(), set()]
    assert _figures(plant) == expected

    used.clear()
    renewal = REFERENCE + 3 * HOUR
    late = keep(SITE, morning_run(TOMORROW), share=lambda _: 0.2)
    CentreRun.objects.filter(pk__in=[row.pk for row in late]).update(
        published_at=renewal - 10 * MINUTE, read_at=renewal - 10 * MINUTE
    )
    monkeypatch.setattr(timezone, "now", lambda: renewal)
    actors = register_actors(StubBroker())
    assert not dict(phases(actors, renewal))["method"]().error
    job = MethodSlotJob.objects.get(plant=plant, slot_at__gt=REFERENCE)
    assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert job.status == "succeeded"
    assert used == [{TOMORROW}, set()]


def _prepare_again(row: KeptPast) -> None:
    KeptPast.objects.filter(pk=row.pk).update(due_at=NIGHT)
    past_preparation.deliver_past(row.pk)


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
        patch.setattr(past_preparation, "may_prepare_past", lambda _: next(turns))
        row = _prepare_at_night(patch)
        assert KeptPast.objects.filter(prepared_at__isnull=False).count() == made
        assert row.due_at == NIGHT
    monkeypatch.setattr(timezone, "now", lambda: NIGHT)
    _prepare_again(row)
    assert KeptPast.objects.filter(prepared_at__isnull=False).count() == 8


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
    source.keep(past, last)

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


def test_a_locked_past_costs_no_figure_and_no_day(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    with locked(KeptPast._meta.db_table):
        run_morning_schedule(plant, monkeypatch)
    assert {fields["state"] for fields in _logged(caplog)} == {"locked"}
    assert [row[1] for row in _figures(plant)] == ["issued"] * 3  # type: ignore[index]


def test_judge_matches_full_calculation_with_a_partial_loss_ending_within_an_hour(
    plant: Plant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    run_morning_schedule(plant, monkeypatch)
    KeptPast.objects.all().delete()
    member = User.objects.get(username="member-tomorrow")
    start, end = local_day_bounds(TOMORROW, plant.region.timezone)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - 30 * MINUTE)
    create_incidents(
        WorkspaceMember(member),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        periods=((start, end),),
        kind="maintenance",
        title="",
        notes="",
        effect=OutageEffect.REDUCED_CAPACITY,
        stations_out=[],
        available_dc_mw=75.0,
    )
    caplog.set_level("INFO")
    caplog.clear()
    after_morning = REFERENCE + HOUR
    monkeypatch.setattr(timezone, "now", lambda: after_morning)
    row = _prepare_at_night(monkeypatch, now=after_morning)
    assert row.finished_at == after_morning
    assert kept_past.approved()
    assert any("past_judge " in m and "comparison=equal" in m for m in caplog.messages)

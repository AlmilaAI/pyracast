"""Boundary tests for continuous forecast refreshes on newer weather and meter data."""

from datetime import UTC, date, datetime, time, timedelta
from unittest.mock import patch

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.models import Tenant
from pyracast.background.deadlines import LEASE
from pyracast.forecast_method.contract import Site
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunWithdrawal,
    WithdrawalReplacementState,
)
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import runtime as method_runtime
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob, SlotStatus
from pyracast.method_forecasts.morning_turns import deliver_in_turn, waiting_turns
from pyracast.method_forecasts.refresh import accepts_refresh_row, component_regressed
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import ForecastUpdates, NotificationDelivery
from pyracast.notifications.scheduler import enqueue_due
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.issue_choice import chosen_days
from pyracast.plants.issued_forecasts import day_ahead_issues
from pyracast.plants.models import (
    ForecastUpdateLane,
    ForecastUpdateState,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    MethodIssueVersion,
    Plant,
    ProductionObservation,
)
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.runs import (
    bid_run,
    cloud_run,
    ensemble_run,
    evening_run,
    morning_run,
    weathernext_runs,
)
from tests.support.api import verified_admin
from tests.support.centre_weather import keep, stored_run
from tests.support.clouded_morning import SITE, clouded_plant, share_of_light
from tests.support.method_email import local_mail as local_mail
from tests.support.morning_history import (
    AFTER,
    DAY,
    HOUR,
    REFERENCE,
    TODAY,
    TOMORROW,
    make_tracker_site,
    run_morning_schedule,
    seed_meter_days,
    seed_weather_history,
)
from tests.support.notifications import confirmed_save

pytestmark = pytest.mark.django_db(transaction=True)

SECOND = timedelta(seconds=1)
MINUTE = timedelta(minutes=1)
RECORD_DAYS = 181
# 09:05 Istanbul = 06:05 UTC; 09:20 Istanbul = 06:20 UTC; 10:00 Istanbul = 07:00 UTC.
MET_OFFICE_LATE = datetime.combine(TODAY, time(6, 5), UTC)
PROTECTION_END = datetime.combine(TODAY, time(6, 21), UTC)
UPLOAD_1000 = datetime.combine(TODAY, time(7, 0), UTC)
BID_TIME = datetime.combine(TODAY, time(7, 35), UTC)
CLOSING_QUIET_START = datetime.combine(TODAY, time(9, 10), UTC)
MIDNIGHT_BEFORE = datetime.combine(TODAY, time(20, 59, 50), UTC)
MIDNIGHT_AFTER = datetime.combine(TODAY, time(21, 0, 10), UTC)


def _dispatch_method(now: datetime, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(timezone, "now", lambda: now)
    actors = register_actors(StubBroker())
    outcome = dict(phases(actors, now))["method"]()
    assert not outcome.error
    return outcome.published or 0


def _refresh_jobs(plant: Plant, *, morning: datetime = REFERENCE) -> list[MethodSlotJob]:
    return list(
        MethodSlotJob.objects.filter(
            plant=plant, slot_at__gt=morning, slot_at__lt=morning + DAY
        ).order_by("slot_at")
    )


def _day_issues(plant: Plant, day: date) -> list[MethodIssue]:
    return list(
        MethodIssue.objects.filter(
            plant=plant,
            target_date=day,
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
        ).order_by("reference_at", "slot_at", "pk")
    )


def _keep_at(
    *runs: object,
    site: Site = SITE,
    at: datetime,
    share: float = 0.2,
) -> list[CentreRun]:
    rows = keep(site, *runs, share=lambda _: share)  # type: ignore[arg-type]
    CentreRun.objects.filter(pk__in=[r.pk for r in rows]).update(published_at=at, read_at=at)
    for row in rows:
        row.refresh_from_db()
    return rows


def _setup_morning(
    monkeypatch: pytest.MonkeyPatch,
    settings: LazySettings,
    *,
    with_met_office_morning: bool = True,
    last_read: date = TODAY - DAY,
) -> tuple[User, Plant]:
    owner = clouded_plant(monkeypatch, settings, RECORD_DAYS, last_read=last_read)[0]
    plant = Plant.objects.select_related("region__tenant").get()
    runs = [
        ensemble_run(TOMORROW),
        evening_run(TOMORROW),
        cloud_run(TOMORROW),
        *weathernext_runs(TOMORROW),
        *weathernext_runs(TODAY),
    ]
    if with_met_office_morning:
        runs.append(morning_run(TOMORROW))
    seeded = keep(SITE, *runs)
    # Seeded morning runs arrived before the 05:40 UTC morning look so the morning uses all of them.
    CentreRun.objects.filter(pk__in=[r.pk for r in seeded]).update(
        published_at=REFERENCE - 5 * MINUTE, read_at=REFERENCE - 4 * MINUTE
    )
    run_morning_schedule(plant, monkeypatch)
    return owner, plant


def test_next_morning_never_regresses_today_to_older_weathernext(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    """A day shown with WeatherNext 00 UTC from yesterday's pre-bid round must not regress to
    18 UTC on the next morning, even if the 00 UTC run later becomes unavailable."""
    _, plant = _setup_morning(monkeypatch, settings)
    _keep_at(bid_run(TOMORROW), at=BID_TIME, share=0.15)
    after_gather = BID_TIME + timedelta(seconds=90)
    assert _dispatch_method(after_gather, monkeypatch) >= 1
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    pre_bid_row = _day_issues(plant, TOMORROW)[-1]
    assert pre_bid_row.inputs["centre_runs"]["target"]["weathernext"]["starts_at"] == (
        bid_run(TOMORROW).starts_at.isoformat()
    )

    next_morning = REFERENCE + DAY
    keep(
        SITE,
        ensemble_run(AFTER),
        evening_run(AFTER),
        morning_run(AFTER),
        cloud_run(AFTER),
        *weathernext_runs(AFTER),
    )
    run_morning_schedule(plant, monkeypatch, reference=next_morning)

    shown_today = chosen_days(plant, TOMORROW, AFTER, now=next_morning + HOUR)[TOMORROW].issue
    assert shown_today is not None
    shown_wn = datetime.fromisoformat(
        shown_today.inputs["centre_runs"]["target"]["weathernext"]["starts_at"]
    )
    assert shown_wn >= bid_run(TOMORROW).starts_at
    # The next morning still updated today with newer hosted runs while keeping 00 UTC WeatherNext.
    assert shown_today.reference_at == next_morning

    # Also verify the guard when bid_run is gone: next morning must not overwrite with 18 UTC.
    MethodIssue.objects.filter(plant=plant, reference_at=next_morning).delete()
    MethodCheck.objects.filter(job__plant=plant, job__slot_at=next_morning).delete()
    MethodSlotJob.objects.filter(plant=plant, slot_at=next_morning).delete()
    CentreRun.objects.filter(starts_at=bid_run(TOMORROW).starts_at).delete()
    run_morning_schedule(plant, monkeypatch, reference=next_morning)
    guarded = chosen_days(plant, TOMORROW, AFTER, now=next_morning + HOUR)[TOMORROW].issue
    assert guarded is not None
    assert guarded.pk == pre_bid_row.pk


def test_late_met_office_at_0905_waits_for_protection_and_refreshes_tomorrow_only(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings, with_met_office_morning=False)
    morning_row = _day_issues(plant, TOMORROW)[0]
    assert morning_row.inputs["centre_runs"]["target"]["met_office"]["starts_at"] == (
        evening_run(TOMORROW).starts_at.isoformat()
    )

    # Met Office 00 UTC arrives at 09:05 Istanbul (06:05 UTC), inside 08:30-09:20 protection.
    _keep_at(morning_run(TOMORROW), at=MET_OFFICE_LATE, share=0.15)
    _dispatch_method(MET_OFFICE_LATE + 2 * MINUTE, monkeypatch)
    assert _refresh_jobs(plant) == []

    # At 09:20 Istanbul (06:20 UTC), protection ends; 90s already passed, so one refresh opens.
    assert _dispatch_method(PROTECTION_END, monkeypatch) >= 1
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert job.status == SlotStatus.SUCCEEDED

    refreshed = _day_issues(plant, TOMORROW)[-1]
    assert refreshed.inputs["centre_runs"]["target"]["met_office"]["starts_at"] == (
        morning_run(TOMORROW).starts_at.isoformat()
    )
    assert len(_day_issues(plant, TODAY)) == 1
    assert len(_day_issues(plant, AFTER)) == 1

    # Scores still judge the morning row.
    cutoff = local_day_bounds(TOMORROW, plant.region.timezone)[0]
    assert day_ahead_issues(plant.pk, {TOMORROW: cutoff})[TOMORROW].pk == morning_row.pk


def test_yesterday_production_uploaded_at_1000_refreshes_tomorrow_and_after_after_gather(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings, last_read=TODAY - 2 * DAY)
    morning_tomorrow = _day_issues(plant, TOMORROW)[0]
    before_days = morning_tomorrow.diagnostics["method"]["meter_days"]

    monkeypatch.setattr(timezone, "now", lambda: UPLOAD_1000)
    seed_meter_days(plant, owner, TODAY - DAY, TODAY - DAY, share=share_of_light)

    # Inside the 90s gather window: nothing opens yet.
    _dispatch_method(UPLOAD_1000 + timedelta(seconds=60), monkeypatch)
    assert _refresh_jobs(plant) == []

    # After 90s quiet: one refresh job opens and updates tomorrow and day after, not today.
    ready_at = UPLOAD_1000 + timedelta(seconds=90)
    assert _dispatch_method(ready_at, monkeypatch) >= 1
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert job.status == SlotStatus.SUCCEEDED

    refreshed_tomorrow = _day_issues(plant, TOMORROW)[-1]
    assert refreshed_tomorrow.diagnostics["method"]["meter_days"] == before_days + 1
    assert len(_day_issues(plant, AFTER)) == 2
    assert len(_day_issues(plant, TODAY)) == 1


def test_late_older_run_does_not_open_refresh_and_regression_is_refused(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings)
    morning_row = _day_issues(plant, TOMORROW)[0]
    # Remove evening Met Office (older than morning 00 UTC already used), then let it arrive late.
    CentreRun.objects.filter(starts_at=evening_run(TOMORROW).starts_at).delete()
    _keep_at(evening_run(TOMORROW), at=UPLOAD_1000, share=0.1)
    _dispatch_method(UPLOAD_1000 + 2 * MINUTE, monkeypatch)
    assert _refresh_jobs(plant) == []

    # If a hosted run used by the morning is withdrawn when a newer centre run arrives, the
    # candidate regresses that component and is refused without changing the page or looping.
    icon_id = morning_row.inputs["target_runs"]["icon_global"]["id"]
    HostedRunWithdrawal.objects.create(
        run=HostedRun.objects.get(pk=icon_id),
        withdrawn_at=BID_TIME,
        reason="corrupt",
        actor=owner,
        replacement_state=WithdrawalReplacementState.REPAIR_QUEUED,
    )
    _keep_at(bid_run(TOMORROW), at=BID_TIME, share=0.15)
    after_gather = BID_TIME + timedelta(seconds=90)
    assert _dispatch_method(after_gather, monkeypatch) >= 1
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert (job.status, job.last_error) == (SlotStatus.NO_NEW_RUN, "older_weather")
    assert len(_day_issues(plant, TOMORROW)) == 1

    # Next scheduler tick never opens a second job for the same refused inputs.
    _dispatch_method(after_gather + 5 * MINUTE, monkeypatch)
    assert len(_refresh_jobs(plant)) == 1
    assert component_regressed({}, morning_row.inputs)


def test_same_run_or_identical_meter_read_again_does_not_reissue_or_loop(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings)
    # Re-keeping the exact same WeatherNext 00 UTC run after a first refresh opens nothing twice.
    _keep_at(bid_run(TOMORROW), at=BID_TIME, share=0.15)
    ready = BID_TIME + timedelta(seconds=90)
    assert _dispatch_method(ready, monkeypatch) >= 1
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    assert len(_day_issues(plant, TOMORROW)) == 2

    # Same run attempted again with ignore_conflicts: no new job.
    CentreRun.objects.bulk_create(
        [stored_run(SITE, bid_run(TOMORROW), 0.15)], ignore_conflicts=True
    )
    _dispatch_method(ready + 5 * MINUTE, monkeypatch)
    assert len(_refresh_jobs(plant)) == 1

    # Re-uploading identical production values for yesterday: refused as not_newer, never retried.
    reupload_at = ready + 10 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: reupload_at)
    obs = (
        ProductionObservation.objects.filter(
            plant=plant,
            is_current=True,
            starts_at__gte=local_day_bounds(TODAY - DAY, plant.region.timezone)[0],
        )
        .order_by("starts_at")
        .first()
    )
    assert obs is not None
    # Supersede one hour with the exact same MWh value (new created_at, identical meter_sha256).
    ProductionObservation.objects.filter(pk=obs.pk).update(is_current=False)
    ProductionObservation.objects.create(
        plant=obs.plant,
        configuration=obs.configuration,
        measurement_basis=obs.measurement_basis,
        starts_at=obs.starts_at,
        ends_at=obs.ends_at,
        energy_mwh=obs.energy_mwh,
        quality=obs.quality,
        source=obs.source,
        recorded_by=owner,
        supersedes=obs,
        is_current=True,
    )
    _dispatch_method(reupload_at + timedelta(seconds=90), monkeypatch)
    assert len(_refresh_jobs(plant)) == 2
    second_job = _refresh_jobs(plant)[-1]
    assert deliver_method_issue(second_job.pk)
    second_job.refresh_from_db()
    assert (second_job.status, second_job.last_error) == (SlotStatus.NO_NEW_RUN, "not_newer")
    assert len(_day_issues(plant, TOMORROW)) == 2

    # Subsequent tick does not open a third job for the same identical re-upload.
    _dispatch_method(reupload_at + 5 * MINUTE, monkeypatch)
    assert len(_refresh_jobs(plant)) == 2


def test_partial_point_run_refreshes_covered_plant_and_skips_or_refuses_others(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant_a = _setup_morning(monkeypatch, settings)

    # Second plant at a different point that is NOT in WeatherNext's points list.
    other_site = Site(SITE.latitude + 1.0, SITE.longitude + 1.0, SITE.altitude_m)
    first = TODAY - RECORD_DAYS * DAY
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    owner_b, _, _, _, plant_b = make_tracker_site(
        label="other", first_day=first, latitude=other_site.latitude, longitude=other_site.longitude
    )
    seed_weather_history(other_site.latitude, other_site.longitude, first, TODAY - DAY)
    seed_meter_days(plant_b, owner_b, first, TODAY - DAY, share=share_of_light)
    run_morning_schedule(plant_b, monkeypatch)

    # WeatherNext 00 UTC contains only plant_a's point.
    (kept,) = _keep_at(bid_run(TOMORROW), site=SITE, at=BID_TIME, share=0.15)
    after_gather = BID_TIME + timedelta(seconds=90)
    _dispatch_method(after_gather, monkeypatch)
    assert len(_refresh_jobs(plant_a)) == 1
    assert _refresh_jobs(plant_b) == []
    assert deliver_method_issue(_refresh_jobs(plant_a)[0].pk)
    assert len(_day_issues(plant_a, TOMORROW)) == 2

    # If a point IS listed in layout["points"] but its stored values are damaged/unusable, the job
    # refuses cleanly as point_missing without writing an issue.
    CentreRun.objects.filter(pk=kept.pk).update(
        layout={**kept.layout, "points": [[other_site.latitude, other_site.longitude]]},
        content=b"corrupt",
    )
    _dispatch_method(after_gather + 2 * MINUTE, monkeypatch)
    (job_b,) = _refresh_jobs(plant_b)
    assert deliver_method_issue(job_b.pk)
    job_b.refresh_from_db()
    assert (job_b.status, job_b.last_error) == (SlotStatus.NO_NEW_RUN, "point_missing")
    assert len(_day_issues(plant_b, TOMORROW)) == 1


def test_two_arrivals_in_a_minute_gather_into_one_job_with_three_minute_cap(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _setup_morning(
        monkeypatch, settings, with_met_office_morning=False, last_read=TODAY - 2 * DAY
    )
    first_at = UPLOAD_1000
    second_at = UPLOAD_1000 + timedelta(seconds=30)

    _keep_at(morning_run(TOMORROW), at=first_at, share=0.15)
    _keep_at(bid_run(TOMORROW), at=second_at, share=0.2)

    # At 10:01:30 (90s after first, only 60s after second): still gathering.
    _dispatch_method(first_at + timedelta(seconds=90), monkeypatch)
    assert _refresh_jobs(plant) == []

    # At 10:02:00 (90s after second): one single job opens with slot_at == second_at.
    assert _dispatch_method(second_at + timedelta(seconds=90), monkeypatch) >= 1
    (job,) = _refresh_jobs(plant)
    assert job.slot_at == second_at
    assert deliver_method_issue(job.pk)
    refreshed = _day_issues(plant, TOMORROW)[-1]
    assert refreshed.inputs["centre_runs"]["target"]["met_office"]["starts_at"] == (
        morning_run(TOMORROW).starts_at.isoformat()
    )
    assert refreshed.inputs["centre_runs"]["target"]["weathernext"]["starts_at"] == (
        bid_run(TOMORROW).starts_at.isoformat()
    )

    # Verify 3-minute cap from first arrival even when arrivals keep coming within 90s.
    t0 = UPLOAD_1000 + 10 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: t0)
    seed_meter_days(plant, owner, TODAY - DAY, TODAY - DAY, share=share_of_light)
    _keep_at(cloud_run(AFTER), at=t0 + timedelta(seconds=80), share=0.3)
    _dispatch_method(t0 + timedelta(seconds=160), monkeypatch)
    assert len(_refresh_jobs(plant)) == 1
    _keep_at(evening_run(AFTER), at=t0 + timedelta(seconds=150), share=0.3)
    assert _dispatch_method(t0 + timedelta(seconds=180), monkeypatch) >= 1
    assert len(_refresh_jobs(plant)) == 2


def test_outage_entered_while_refresh_calculates_wakes_update_without_changing_weather_time(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings)
    _keep_at(bid_run(TOMORROW), at=BID_TIME, share=0.15)
    ready = BID_TIME + timedelta(seconds=90)
    _dispatch_method(ready, monkeypatch)
    (job,) = _refresh_jobs(plant)

    today_start, _ = local_day_bounds(TODAY, plant.region.timezone)
    real_compute = method_runtime._compute_refresh
    mid_flight = ready + timedelta(seconds=10)
    commit_at = ready + timedelta(seconds=20)
    clock = [ready]

    def compute_with_concurrent_outage(*args: object, **kwargs: object) -> object:
        result = real_compute(*args, **kwargs)  # type: ignore[arg-type]
        clock[0] = mid_flight
        save_incident(
            WorkspaceMember(owner),
            plant.region.tenant_id,
            plant.region_id,
            plant.pk,
            kind="inverter",
            title="Mid-refresh panel loss",
            notes="",
            starts_at=today_start,
            ends_at=None,
            effect="reduced_capacity",
            stations_out=[],
            available_dc_mw=90.0,
        )
        clock[0] = commit_at
        return result

    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    with patch.object(
        method_runtime, "_compute_refresh", side_effect=compute_with_concurrent_outage
    ):
        assert deliver_method_issue(job.pk)

    refreshed = _day_issues(plant, TOMORROW)[-1]
    plant.refresh_from_db()
    assert plant.forecast_updates_dirty_since is not None

    client = Client()
    client.force_login(owner)
    url = (
        f"/api/tenants/{plant.region.tenant_id}/regions/{plant.region_id}"
        f"/plants/{plant.pk}/forecast/"
    )
    before_ver = client.get(url, {"date": TOMORROW.isoformat()}).json()

    update_at = commit_at + MINUTE
    monkeypatch.setattr(timezone, "now", lambda: update_at)
    reconcile_forecast_updates(update_at)
    for state in ForecastUpdateState.objects.filter(plant=plant, lane=ForecastUpdateLane.FORWARD):
        deliver_forecast_update(state.pk, lane=ForecastUpdateLane.FORWARD)
    assert MethodIssueVersion.objects.filter(issue=refreshed).exists()

    after_ver = client.get(url, {"date": TOMORROW.isoformat()}).json()
    assert after_ver["issue"]["weather_from"] == before_ver["issue"]["weather_from"]
    assert after_ver["issue"]["weather_through"] == before_ver["issue"]["weather_through"]
    assert after_ver["forecast_update"]["state"] == "updated"


def test_release_in_the_middle_reclaims_interrupted_refresh_once(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings)
    _keep_at(bid_run(TOMORROW), at=BID_TIME, share=0.15)
    ready = BID_TIME + timedelta(seconds=90)
    _dispatch_method(ready, monkeypatch)
    (job,) = _refresh_jobs(plant)

    monkeypatch.setattr(timezone, "now", lambda: ready)
    with (
        patch.object(method_runtime, "_compute_refresh", side_effect=RuntimeError("deploy_stop")),
        pytest.raises(RuntimeError, match="deploy_stop"),
    ):
        deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert job.status == SlotStatus.RUNNING
    assert len(_day_issues(plant, TOMORROW)) == 1

    # After release restarts worker and lease expires, the same job is reclaimed once.
    after_restart = ready + LEASE + MINUTE
    _dispatch_method(after_restart, monkeypatch)
    assert len(_refresh_jobs(plant)) == 1
    deliver_in_turn(job.pk)
    job.refresh_from_db()
    assert job.status == SlotStatus.SUCCEEDED
    assert len(_day_issues(plant, TOMORROW)) == 2


def test_plant_approved_at_noon_opens_no_refresh_today(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, existing = _setup_morning(monkeypatch, settings)
    noon = datetime.combine(TODAY, time(9, 0), UTC)  # 12:00 Istanbul
    monkeypatch.setattr(timezone, "now", lambda: noon)
    first = TODAY - RECORD_DAYS * DAY
    member, _, _, _, noon_plant = make_tracker_site(label="noon", first_day=first)
    seed_meter_days(noon_plant, member, first, TODAY - DAY, share=share_of_light)

    _keep_at(bid_run(TOMORROW), at=noon + 30 * MINUTE, share=0.15)
    _dispatch_method(noon + 35 * MINUTE, monkeypatch)
    assert len(_refresh_jobs(existing)) == 1
    assert _refresh_jobs(noon_plant) == []


def test_failed_morning_opens_no_refresh(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings)
    # Simulate a morning that failed: no ISSUED morning forecast exists.
    MethodIssue.objects.filter(plant=plant, reference_at=REFERENCE).delete()
    MethodSlotJob.objects.filter(plant=plant, slot_at=REFERENCE).update(
        status=SlotStatus.FAILED, last_error="attempts_exhausted", finished_at=PROTECTION_END
    )
    _keep_at(bid_run(TOMORROW), at=BID_TIME, share=0.15)
    _dispatch_method(BID_TIME + 2 * MINUTE, monkeypatch)
    assert _refresh_jobs(plant) == []


def test_target_day_beginning_while_refresh_calculates_aborts_without_commit(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings)
    late_evening = datetime.combine(TODAY, time(20, 55), UTC)  # 23:55 Istanbul
    _keep_at(cloud_run(AFTER), at=late_evening, share=0.25)
    _dispatch_method(late_evening + timedelta(seconds=90), monkeypatch)
    (job,) = _refresh_jobs(plant)

    real_compute = method_runtime._compute_refresh
    clock = [MIDNIGHT_BEFORE]

    def cross_midnight(*args: object, **kwargs: object) -> object:
        result = real_compute(*args, **kwargs)  # type: ignore[arg-type]
        clock[0] = MIDNIGHT_AFTER
        return result

    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    with patch.object(method_runtime, "_compute_refresh", side_effect=cross_midnight):
        assert deliver_method_issue(job.pk)

    job.refresh_from_db()
    assert (job.status, job.last_error) == (SlotStatus.STALE, "superseded")
    assert len(_day_issues(plant, AFTER)) == 1


def test_fifty_plants_refreshing_do_not_delay_outage_or_pre_bid_round(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings, with_met_office_morning=False)
    morning_row = _day_issues(plant, TOMORROW)[0]
    template_region = plant.region
    template_config = plant.current_configuration
    assert template_config is not None

    # Create 49 additional customer plants with pending Met Office refresh jobs (50 total).
    extra_plants: list[Plant] = []
    other_lat, other_lon = SITE.latitude + 2.0, SITE.longitude + 2.0
    for idx in range(49):
        tenant = Tenant.objects.create(name=f"Solar {idx}", is_internal=False)
        reg = template_region.__class__.objects.create(
            tenant=tenant,
            name=f"Site {idx}",
            latitude=other_lat,
            longitude=other_lon,
            timezone=template_region.timezone,
            status=template_region.status,
            revision=template_region.revision,
            approved_revision=template_region.approved_revision,
            approved_at=template_region.approved_at,
        )
        p = Plant.objects.create(region=reg, name=f"Plant {idx}")
        cfg = template_config.__class__.objects.create(
            plant=p,
            region=reg,
            revision=1,
            region_revision=reg.revision,
            latitude=reg.latitude,
            longitude=reg.longitude,
            timezone=reg.timezone,
            measurement_basis=template_config.measurement_basis,
            production_start=template_config.production_start,
            created_at=template_config.created_at,
            created_by=owner,
        )
        p.current_configuration = cfg
        p.save(update_fields=("current_configuration",))
        extra_plants.append(p)
        MethodSlotJob.objects.create(plant=p, slot_at=PROTECTION_END, available_at=PROTECTION_END)

    # Plant 0 also has a pending refresh job, AND receives WeatherNext 00 UTC (pre-bid priority).
    MethodSlotJob.objects.create(
        plant=plant, slot_at=PROTECTION_END + MINUTE, available_at=PROTECTION_END
    )
    _keep_at(bid_run(TOMORROW), site=SITE, at=BID_TIME, share=0.15)

    # Plant 0 also receives an outage -> forward outage updates must beat ALL 50 refreshes.
    today_start, _ = local_day_bounds(TODAY, plant.region.timezone)
    check_at = BID_TIME + 2 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: check_at)
    save_incident(
        WorkspaceMember(owner),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        kind="inverter",
        title="Urgent inverter fault",
        notes="",
        starts_at=today_start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=85.0,
    )
    reconcile_forecast_updates(check_at)
    outage_ids = set(
        ForecastUpdateState.objects.filter(
            plant=plant, lane=ForecastUpdateLane.FORWARD
        ).values_list("pk", flat=True)
    )
    assert outage_ids

    turns = waiting_turns(check_at)
    # Forward outage updates come first (Tier 0), ahead of all 50 refreshes.
    tier0 = turns[: len(outage_ids)]
    assert {item[2] for item in tier0} == outage_ids
    # Next is the pre-bid refresh for `plant` (Tier 1), ahead of the 49 ordinary refreshes (Tier 2).
    pre_bid_turn = turns[len(outage_ids)]
    ordinary_turn = turns[len(outage_ids) + 1]
    pre_bid_job = MethodSlotJob.objects.get(plant=plant, slot_at=PROTECTION_END + MINUTE)
    assert pre_bid_turn[2] == pre_bid_job.pk
    assert tier0[-1][0] < pre_bid_turn[0] < ordinary_turn[0]

    # Delivering one turn runs the outage update immediately (not held by the 50 refresh jobs!).
    deliver_in_turn(0)
    assert MethodIssueVersion.objects.filter(issue=morning_row).exists()


def test_early_refresh_holds_sale_gate_weather_mail_until_pre_bid_done_or_1210(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, local_mail: None
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings, with_met_office_morning=False)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE)
    schedule = confirmed_save(
        owner,
        plant.region.tenant_id,
        plant.region_id,
        enabled=True,
        recipients=["trader@example.com"],
        hide_recipients=True,
        send_time=time(9, 0),
        language="en",
        updates=ForecastUpdates.PLAN,
        now=REFERENCE,
    )
    nine_am = datetime.combine(TODAY, time(6, 0), UTC)
    monkeypatch.setattr(timezone, "now", lambda: nine_am)
    enqueue_due(nine_am)
    regular = NotificationDelivery.objects.get(schedule=schedule, gate="")
    assert process_notification(regular.pk, nine_am)
    mail.outbox.clear()

    # Early Met Office refresh at 09:20 moves tomorrow significantly (> 3%).
    _keep_at(morning_run(TOMORROW), at=MET_OFFICE_LATE, share=0.05)
    _dispatch_method(PROTECTION_END, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)

    # At 09:45 Istanbul (after 15 min quiet): pre-bid round is still to come, so NO sale mail yet!
    check_early = PROTECTION_END + 25 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: check_early)
    for delivery_id in enqueue_due(check_early):
        process_notification(delivery_id, check_early)
    assert mail.outbox == []
    assert NotificationDelivery.objects.filter(schedule=schedule, gate="sale").count() == 0

    # At 12:10 Istanbul (09:10 UTC), pre-bid never came -> held change is judged for 12:25.
    monkeypatch.setattr(timezone, "now", lambda: CLOSING_QUIET_START)
    due_ids = enqueue_due(CLOSING_QUIET_START)
    assert due_ids
    for delivery_id in due_ids:
        process_notification(delivery_id, CLOSING_QUIET_START)
    assert len(mail.outbox) == 1
    sale = NotificationDelivery.objects.get(schedule=schedule, gate="sale")
    assert sale.status == "sent"


def test_early_refresh_mail_judged_once_pre_bid_round_finishes(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, local_mail: None
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings, with_met_office_morning=False)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE)
    schedule = confirmed_save(
        owner,
        plant.region.tenant_id,
        plant.region_id,
        enabled=True,
        recipients=["trader@example.com"],
        hide_recipients=True,
        send_time=time(9, 0),
        language="en",
        updates=ForecastUpdates.PLAN,
        now=REFERENCE,
    )
    nine_am = datetime.combine(TODAY, time(6, 0), UTC)
    monkeypatch.setattr(timezone, "now", lambda: nine_am)
    enqueue_due(nine_am)
    regular = NotificationDelivery.objects.get(schedule=schedule, gate="")
    assert process_notification(regular.pk, nine_am)
    mail.outbox.clear()

    # Early Met Office refresh moves tomorrow, but sale mail waits for pre-bid round.
    _keep_at(morning_run(TOMORROW), at=MET_OFFICE_LATE, share=0.05)
    _dispatch_method(PROTECTION_END, monkeypatch)
    assert deliver_method_issue(_refresh_jobs(plant)[0].pk)
    early_check = PROTECTION_END + 25 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: early_check)
    enqueue_due(early_check)
    assert NotificationDelivery.objects.filter(schedule=schedule, gate="sale").count() == 0

    # Pre-bid round arrives at 10:35 and finishes at 10:37 -> sale mail is judged immediately after.
    _keep_at(bid_run(TOMORROW), at=BID_TIME, share=0.05)
    bid_ready = BID_TIME + timedelta(seconds=90)
    _dispatch_method(bid_ready, monkeypatch)
    bid_job = _refresh_jobs(plant)[-1]
    assert deliver_method_issue(bid_job.pk)

    after_bid_quiet = bid_ready + 16 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: after_bid_quiet)
    due_ids = enqueue_due(after_bid_quiet)
    assert due_ids
    for delivery_id in due_ids:
        process_notification(delivery_id, after_bid_quiet)
    assert len(mail.outbox) == 1
    sale = NotificationDelivery.objects.get(schedule=schedule, gate="sale")
    assert sale.method_issue_id == _day_issues(plant, TOMORROW)[-1].pk


def test_api_reports_weather_range_refresh_state_and_operations_health_line(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings, with_met_office_morning=False)
    client = Client()
    client.force_login(owner)
    url = (
        f"/api/tenants/{plant.region.tenant_id}/regions/{plant.region_id}"
        f"/plants/{plant.pk}/forecast/"
    )

    monkeypatch.setattr(timezone, "now", lambda: PROTECTION_END)
    before = client.get(url, {"date": TOMORROW.isoformat()}).json()
    assert before["issue"]["weather_from"] is not None
    assert before["issue"]["weather_through"] is not None
    assert before["refresh_state"] == "none"

    # Late Met Office opens a pending refresh: calculating for tomorrow, none for today.
    _keep_at(morning_run(TOMORROW), at=MET_OFFICE_LATE, share=0.15)
    _dispatch_method(PROTECTION_END, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert client.get(url, {"date": TOMORROW.isoformat()}).json()["refresh_state"] == "calculating"
    assert client.get(url, {"date": TODAY.isoformat()}).json()["refresh_state"] == "none"

    # Once done, refresh_state returns to "none" and weather_through reflects the newer run.
    deliver_method_issue(job.pk)
    after = client.get(url, {"date": TOMORROW.isoformat()}).json()
    assert after["refresh_state"] == "none"

    # An outage correction does NOT change weather_from / weather_through.
    today_start, _ = local_day_bounds(TODAY, plant.region.timezone)
    outage_at = PROTECTION_END + 10 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: outage_at)
    save_incident(
        WorkspaceMember(owner),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        kind="inverter",
        title="Partial loss",
        notes="",
        starts_at=today_start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=90.0,
    )
    reconcile_forecast_updates(outage_at)
    for state in ForecastUpdateState.objects.filter(plant=plant, lane=ForecastUpdateLane.FORWARD):
        deliver_forecast_update(state.pk, lane=ForecastUpdateLane.FORWARD)
    after_outage = client.get(url, {"date": TOMORROW.isoformat()}).json()
    assert (after_outage["issue"]["weather_from"], after_outage["issue"]["weather_through"]) == (
        after["issue"]["weather_from"],
        after["issue"]["weather_through"],
    )

    # Failed refresh keeps last good figures and reports refresh_state == "failed".
    _keep_at(bid_run(TOMORROW), at=BID_TIME, share=0.15)
    failed_ready = BID_TIME + timedelta(seconds=90)
    _dispatch_method(failed_ready, monkeypatch)
    failed_job = _refresh_jobs(plant)[-1]
    MethodSlotJob.objects.filter(pk=failed_job.pk).update(
        status=SlotStatus.FAILED, last_error="method_error", finished_at=failed_ready + MINUTE
    )
    monkeypatch.setattr(timezone, "now", lambda: failed_ready + 2 * MINUTE)
    failed_payload = client.get(url, {"date": TOMORROW.isoformat()}).json()
    assert failed_payload["refresh_state"] == "failed"
    assert failed_payload["result"]["energy_mwh"] is not None

    # Console operations page shows the refresh health line.
    admin_client, _ = verified_admin()
    resp = admin_client.get(reverse("admin:workspace_operations"))
    assert resp.status_code == 200
    body = resp.content.decode()
    assert "Refreshes" in body
    assert "1/2" in body
    assert accepts_refresh_row(
        MethodIssue(status=MethodIssueStatus.METHOD_ERROR, inputs={}),
        _day_issues(plant, TOMORROW)[0],
    ) == (False, MethodIssueStatus.METHOD_ERROR)

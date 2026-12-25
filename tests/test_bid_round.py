"""Boundary tests for the pre-bid forecast round."""

from datetime import UTC, datetime, time, timedelta
from unittest.mock import patch

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core import mail
from django.db import OperationalError
from django.db.models import F
from django.test import Client
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.background.deadlines import LEASE
from pyracast.background.retry_policy import METHOD_ISSUE
from pyracast.forecast_method.contract import Site
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunWithdrawal,
    WithdrawalReplacementState,
)
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import runtime as method_runtime
from pyracast.method_forecasts.bid_round import accepts_bid_row, bid_context, point_values_usable
from pyracast.method_forecasts.centre_weather import read_source
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import deliver_forecast_update
from pyracast.method_forecasts.inputs import Prepared, recorded_call, recorded_inputs_match
from pyracast.method_forecasts.models import MethodSlotJob, SlotPhase, SlotStatus
from pyracast.method_forecasts.morning_turns import deliver_in_turn
from pyracast.method_forecasts.retrospective_throttle import live_work_open
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.method_forecasts.slots import open_method_slots
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import ForecastUpdates, NotificationDelivery
from pyracast.notifications.scheduler import enqueue_due
from pyracast.openmeteo.series import Point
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
    PlantCapacity,
    PlantMethodFacts,
)
from pyracast.plants.morning_work import method_work_due
from pyracast.update_clock import (
    bid_finish_end,
    bid_recovery_end,
    in_bid_closing_quiet,
    in_morning_protection,
    morning_of,
)
from pyracast.weather_centres.models import CentreRun
from pyracast.weather_centres.runs import (
    Source,
    bid_run,
    cloud_run,
    ensemble_run,
    evening_run,
    morning_run,
    weathernext_runs,
)
from tests.support.centre_weather import keep
from tests.support.clouded_morning import SITE, clouded_plant
from tests.support.method_email import local_mail as local_mail
from tests.support.morning_history import (
    DAY,
    REFERENCE,
    TODAY,
    TOMORROW,
    run_morning_schedule,
)
from tests.support.notifications import confirmed_save

pytestmark = pytest.mark.django_db(transaction=True)

MINUTE = timedelta(minutes=1)
RECORD_DAYS = 181
# 10:35 Istanbul = 07:35 UTC; 10:50 Istanbul = 07:50 UTC; 13:15 Istanbul = 10:15 UTC.
BID_TIME = datetime.combine(TODAY, time(7, 35), UTC)
OUTAGE_1050 = datetime.combine(TODAY, time(7, 50), UTC)
LATE_RUN_TIME = datetime.combine(TODAY, time(10, 15), UTC)


@pytest.fixture
def owner_and_plant(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> tuple[User, Plant]:
    owner = clouded_plant(monkeypatch, settings, RECORD_DAYS)[0]
    plant = Plant.objects.select_related("region__tenant").get()
    keep(
        SITE,
        ensemble_run(TOMORROW),
        evening_run(TOMORROW),
        morning_run(TOMORROW),
        cloud_run(TOMORROW),
        *weathernext_runs(TOMORROW),
        *weathernext_runs(TODAY),
    )
    run_morning_schedule(plant, monkeypatch)
    return owner, plant


def _keep_bid(
    *,
    site: Site = SITE,
    at: datetime = BID_TIME,
    share: float = 0.2,
) -> CentreRun:
    (row,) = keep(site, bid_run(TOMORROW), share=lambda _: share)
    CentreRun.objects.filter(pk=row.pk).update(published_at=at, read_at=at)
    row.refresh_from_db()
    return row


def _dispatch_method(now: datetime, monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(timezone, "now", lambda: now)
    actors = register_actors(StubBroker())
    outcome = dict(phases(actors, now))["method"]()
    assert not outcome.error
    return outcome.published or 0


def _bid_jobs(plant: Plant) -> list[MethodSlotJob]:
    return list(
        MethodSlotJob.objects.filter(plant=plant, slot_at__gt=REFERENCE).order_by("slot_at")
    )


def _tomorrow_issues(plant: Plant) -> list[MethodIssue]:
    return list(
        MethodIssue.objects.filter(
            plant=plant,
            target_date=TOMORROW,
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
        ).order_by("reference_at", "slot_at", "pk")
    )


def test_bid_round_updates_page_and_api_while_morning_stays_in_score_and_history(
    owner_and_plant: tuple[User, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, plant = owner_and_plant
    morning_row = _tomorrow_issues(plant)[0]
    assert morning_row.payloads is not None
    morning_energy = morning_row.payloads["60"]["energy_mwh"]
    assert morning_row.reference_at == REFERENCE

    _keep_bid(at=BID_TIME, share=0.15)
    assert _dispatch_method(BID_TIME, monkeypatch) >= 1
    (bid_job,) = _bid_jobs(plant)
    assert deliver_method_issue(bid_job.pk)

    bid_job.refresh_from_db()
    assert bid_job.status == SlotStatus.SUCCEEDED
    issues = _tomorrow_issues(plant)
    assert len(issues) == 2
    morning_after, bid_row = issues
    assert morning_after.pk == morning_row.pk
    assert bid_row.reference_at == BID_TIME
    # Tomorrow only: today stays on its morning issue.
    assert (
        MethodIssue.objects.filter(
            plant=plant, target_date=TODAY, reference_at=BID_TIME, origin=MethodIssueOrigin.LIVE
        ).count()
        == 0
    )
    assert bid_row.inputs["centre_runs"]["target"]["weathernext"]["starts_at"] == (
        bid_run(TOMORROW).starts_at.isoformat()
    )
    assert bid_row.payloads is not None
    assert bid_row.payloads["60"]["energy_mwh"] != morning_energy
    # Replay reproduces the bid issue's exact recorded inputs.
    assert recorded_inputs_match(bid_row, recorded_call(bid_row).prepare())

    # Forecast page / API returns the newest (bid) issue.
    noon = BID_TIME + 90 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: noon)
    chosen_tomorrow = chosen_days(plant, TODAY, TOMORROW, now=noon)[TOMORROW].issue
    assert chosen_tomorrow is not None
    assert chosen_tomorrow.pk == bid_row.pk

    client = Client()
    client.force_login(owner)
    response = client.get(
        f"/api/tenants/{plant.region.tenant_id}/regions/{plant.region_id}"
        f"/plants/{plant.pk}/forecast/",
        {"date": TOMORROW.isoformat()},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["issue"]["slot_at"] == bid_row.slot_at.isoformat().replace("+00:00", "Z")
    assert payload["result"]["energy_mwh"] == bid_row.payloads["60"]["energy_mwh"]

    # Score cohort (day_ahead_issues) still judges the morning's forecast, not the bid round.
    cutoff = local_day_bounds(TOMORROW, plant.region.timezone)[0]
    scored = day_ahead_issues(plant.pk, {TOMORROW: cutoff})
    assert scored[TOMORROW].pk == morning_row.pk

    # A morning catch-up row (reference_at=05:40, later slot_at=07:55) never hides the bid issue.
    catchup_row = MethodIssue.objects.create(
        plant=plant,
        configuration=morning_row.configuration,
        facts=morning_row.facts,
        capacity=morning_row.capacity,
        version=morning_row.version,
        reference_at=REFERENCE,
        slot_at=BID_TIME + 20 * MINUTE,
        target_date=TOMORROW,
        cutoff_at=morning_row.cutoff_at,
        issued_at=BID_TIME + 20 * MINUTE,
        mode=morning_row.mode,
        origin=MethodIssueOrigin.LIVE,
        status=MethodIssueStatus.ISSUED,
        payloads=morning_row.payloads,
        outage_scenarios=morning_row.outage_scenarios,
        steps=morning_row.steps,
        inputs=morning_row.inputs,
        diagnostics=morning_row.diagnostics,
    )
    chosen_after = chosen_days(plant, TODAY, TOMORROW, now=noon)[TOMORROW].issue
    assert chosen_after is not None
    assert chosen_after.pk == bid_row.pk
    assert day_ahead_issues(plant.pk, {TOMORROW: cutoff})[TOMORROW].pk == catchup_row.pk

    # Corrections history never sees the bid run, even if published_at is backdated.
    CentreRun.objects.filter(starts_at=bid_run(TOMORROW).starts_at).update(
        published_at=F("starts_at")
    )
    later = read_source(
        Source.WEATHERNEXT,
        SITE,
        TOMORROW,
        TOMORROW + DAY,
        known_at=noon + DAY,
        include_bid=True,
    )
    assert TOMORROW not in later.by_day or all(
        run.starts_at < bid_run(TOMORROW).starts_at for run in later.runs if run.day == TOMORROW
    )


def test_late_run_recovers_once_until_1440_and_never_runs_twice(
    owner_and_plant: tuple[User, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = owner_and_plant
    # At 11:30 Istanbul (08:30 UTC) the run is still missing: nothing opens, nothing issues.
    eleven_thirty = datetime.combine(TODAY, time(8, 30), UTC)
    _dispatch_method(eleven_thirty, monkeypatch)
    assert _bid_jobs(plant) == []
    assert len(_tomorrow_issues(plant)) == 1

    # Run arrives late at 13:15 Istanbul (10:15 UTC, before 14:40 recovery end): one recovery runs.
    _keep_bid(at=LATE_RUN_TIME, share=0.15)
    assert _dispatch_method(LATE_RUN_TIME, monkeypatch) >= 1
    (bid_job,) = _bid_jobs(plant)
    assert deliver_method_issue(bid_job.pk)
    bid_job.refresh_from_db()
    assert bid_job.status == SlotStatus.SUCCEEDED
    assert len(_tomorrow_issues(plant)) == 2

    # Subsequent ticks before 14:40 never open a second bid job.
    _dispatch_method(LATE_RUN_TIME + 30 * MINUTE, monkeypatch)
    assert len(_bid_jobs(plant)) == 1


def test_point_without_value_and_regressed_component_issue_nothing(
    owner_and_plant: tuple[User, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, plant = owner_and_plant
    # Bid run stored for a different weather point (plant's point absent): issues nothing.
    other_site = Site(SITE.latitude + 1.0, SITE.longitude + 1.0, SITE.altitude_m)
    kept = _keep_bid(site=other_site, at=BID_TIME, share=0.15)
    _dispatch_method(BID_TIME, monkeypatch)
    (job,) = _bid_jobs(plant)
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert job.status == SlotStatus.NO_NEW_RUN
    assert job.last_error == "point_missing"
    assert len(_tomorrow_issues(plant)) == 1

    # Now replace with a run covering SITE, but withdraw a hosted model run used by the morning so
    # that component would fall back to an older run: old weather must never look new.
    CentreRun.objects.filter(pk=kept.pk).delete()
    MethodSlotJob.objects.filter(pk=job.pk).delete()
    _keep_bid(site=SITE, at=BID_TIME, share=0.15)
    morning_row = _tomorrow_issues(plant)[0]
    icon_id = morning_row.inputs["target_runs"]["icon_global"]["id"]
    HostedRunWithdrawal.objects.create(
        run=HostedRun.objects.get(pk=icon_id),
        withdrawn_at=BID_TIME - MINUTE,
        reason="corrupt",
        actor=owner,
        replacement_state=WithdrawalReplacementState.REPAIR_QUEUED,
    )
    _dispatch_method(BID_TIME, monkeypatch)
    (second_job,) = _bid_jobs(plant)
    assert deliver_method_issue(second_job.pk)
    second_job.refresh_from_db()
    assert second_job.status == SlotStatus.NO_NEW_RUN
    assert second_job.last_error == "older_weather"
    assert len(_tomorrow_issues(plant)) == 1


def test_bid_round_pauses_in_morning_and_closing_quiet_and_regular_mail_keeps_morning(
    owner_and_plant: tuple[User, Plant],
    local_mail: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner, plant = owner_and_plant
    morning_row = _tomorrow_issues(plant)[0]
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
        now=REFERENCE,
    )
    # Morning protection (08:30-09:20 Istanbul) refuses to open or run a bid round.
    in_protection = datetime.combine(TODAY, time(6, 5), UTC)
    _keep_bid(at=in_protection, share=0.15)
    _dispatch_method(in_protection, monkeypatch)
    assert _bid_jobs(plant) == []

    # Closing quiet (12:10-12:25 Istanbul) refuses to run a waiting bid job.
    in_closing = datetime.combine(TODAY, time(9, 15), UTC)
    job = MethodSlotJob.objects.create(plant=plant, slot_at=BID_TIME, available_at=BID_TIME)
    monkeypatch.setattr(timezone, "now", lambda: in_closing)
    assert not deliver_method_issue(job.pk)
    assert len(_tomorrow_issues(plant)) == 1

    # Outside quiet windows the bid job runs, yet the 09:00 regular mail still carries the morning.
    monkeypatch.setattr(timezone, "now", lambda: BID_TIME)
    assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert job.status == SlotStatus.SUCCEEDED
    assert len(_tomorrow_issues(plant)) == 2
    enqueue_due(BID_TIME)
    regular = NotificationDelivery.objects.get(schedule=schedule, gate="")
    assert process_notification(regular.pk, BID_TIME)
    regular.refresh_from_db()
    assert len(mail.outbox) == 1
    assert regular.method_issue_id == morning_row.pk


def test_outage_at_1050_is_reflected_both_before_and_after_bid_round(
    owner_and_plant: tuple[User, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, plant = owner_and_plant
    # Case A: outage entered at 10:50 Istanbul before the bid round runs at 10:52.
    _keep_bid(at=BID_TIME, share=0.15)
    today_start, _ = local_day_bounds(TODAY, plant.region.timezone)
    monkeypatch.setattr(timezone, "now", lambda: OUTAGE_1050)
    incident = save_incident(
        WorkspaceMember(owner),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        kind="inverter",
        title="Reduced panel capacity",
        notes="",
        starts_at=today_start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=92.0,
    )
    run_at = OUTAGE_1050 + 2 * MINUTE
    _dispatch_method(run_at, monkeypatch)
    (bid_job,) = _bid_jobs(plant)
    assert deliver_method_issue(bid_job.pk)
    _, bid_row = _tomorrow_issues(plant)
    assert bid_row.inputs["incident_revision_ids"]

    # Case B: a further outage edit after the bid issue updates it via MethodIssueVersion.
    later_outage = run_at + 5 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: later_outage)
    save_incident(
        WorkspaceMember(owner),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        incident_id=incident.pk,
        expected_revision=incident.revision,
        kind="inverter",
        title="Further loss",
        notes="",
        starts_at=today_start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=88.0,
    )
    reconcile_forecast_updates(later_outage)
    for state in ForecastUpdateState.objects.filter(plant=plant, lane=ForecastUpdateLane.FORWARD):
        deliver_forecast_update(state.pk, lane=ForecastUpdateLane.FORWARD)
    assert MethodIssueVersion.objects.filter(issue=bid_row).exists()


def test_restart_in_the_middle_reclaims_expired_lease_once_and_closing_quiet_holds(
    owner_and_plant: tuple[User, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = owner_and_plant
    _keep_bid(at=BID_TIME, share=0.15)
    _dispatch_method(BID_TIME, monkeypatch)
    (bid_job,) = _bid_jobs(plant)

    # Simulate a worker crash mid-computation: the lease was taken, compute raised before commit.
    monkeypatch.setattr(timezone, "now", lambda: BID_TIME)
    with (
        patch(
            "pyracast.method_forecasts.runtime._compute_bid",
            side_effect=RuntimeError("worker_killed"),
        ),
        pytest.raises(RuntimeError, match="worker_killed"),
    ):
        deliver_method_issue(bid_job.pk)

    bid_job.refresh_from_db()
    assert bid_job.status == SlotStatus.RUNNING
    assert len(_tomorrow_issues(plant)) == 1

    # Before lease expiry, another worker does not claim it.
    monkeypatch.setattr(timezone, "now", lambda: BID_TIME + MINUTE)
    assert not deliver_method_issue(bid_job.pk)

    # After restart and lease expiry, the worker reclaims and finishes cleanly — nothing twice.
    after_restart = BID_TIME + LEASE + MINUTE
    monkeypatch.setattr(timezone, "now", lambda: after_restart)
    _dispatch_method(after_restart, monkeypatch)
    assert len(_bid_jobs(plant)) == 1
    deliver_in_turn(bid_job.pk)
    bid_job.refresh_from_db()
    assert bid_job.status == SlotStatus.SUCCEEDED
    assert len(_tomorrow_issues(plant)) == 2

    # Morning protection (08:30-09:20 Istanbul) and closing quiet (12:10-12:25 Istanbul) hold off.
    assert in_morning_protection(datetime.combine(TODAY, time(5, 30), UTC))
    assert in_morning_protection(datetime.combine(TODAY, time(6, 15), UTC))
    assert not in_morning_protection(datetime.combine(TODAY, time(6, 21), UTC))
    assert in_bid_closing_quiet(datetime.combine(TODAY, time(9, 15), UTC))
    assert not in_bid_closing_quiet(datetime.combine(TODAY, time(9, 25), UTC))
    assert bid_finish_end(morning_of(BID_TIME)) == datetime.combine(TODAY, time(12, 10), UTC)
    assert bid_recovery_end(morning_of(BID_TIME)) == datetime.combine(TODAY, time(11, 40), UTC)


def test_bid_job_expires_stale_at_plan_closing_cutoff(
    owner_and_plant: tuple[User, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = owner_and_plant
    _keep_bid(at=BID_TIME, share=0.15)
    _dispatch_method(BID_TIME, monkeypatch)
    (bid_job,) = _bid_jobs(plant)

    past_finish = datetime.combine(TODAY, time(12, 10), UTC)
    _dispatch_method(past_finish, monkeypatch)
    bid_job.refresh_from_db()
    assert bid_job.status == SlotStatus.STALE
    assert len(_tomorrow_issues(plant)) == 1


def test_transient_centre_read_timeout_retries_and_persistent_timeout_ends_failed(
    owner_and_plant: tuple[User, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = owner_and_plant
    _keep_bid(at=BID_TIME, share=0.15)
    _dispatch_method(BID_TIME, monkeypatch)
    (bid_job,) = _bid_jobs(plant)

    # One PostgreSQL read timeout must retry, not close as no_new_run / older_weather.
    real_centre = Prepared.centre
    calls = 0

    def flaky_centre(self: Prepared, day: object, version: str) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OperationalError("canceling statement due to statement timeout")
        return real_centre(self, day, version)  # type: ignore[arg-type]

    monkeypatch.setattr(timezone, "now", lambda: BID_TIME)
    with patch.object(Prepared, "centre", flaky_centre):
        assert deliver_method_issue(bid_job.pk)
    bid_job.refresh_from_db()
    assert bid_job.status == SlotStatus.RETRY
    assert bid_job.last_error == "method_error"
    assert len(_tomorrow_issues(plant)) == 1

    # Once the read succeeds on retry, the bid forecast is issued.
    monkeypatch.setattr(timezone, "now", lambda: bid_job.available_at)
    with patch.object(Prepared, "centre", flaky_centre):
        assert deliver_method_issue(bid_job.pk)
    bid_job.refresh_from_db()
    assert bid_job.status == SlotStatus.SUCCEEDED
    assert len(_tomorrow_issues(plant)) == 2

    # Persistent timeouts exhaust the retry budget and end visibly as FAILED.
    MethodSlotJob.objects.filter(pk=bid_job.pk).delete()
    MethodIssue.objects.filter(plant=plant, reference_at=BID_TIME).delete()
    _dispatch_method(BID_TIME, monkeypatch)
    (stuck_job,) = _bid_jobs(plant)
    at = BID_TIME
    with patch.object(Prepared, "centre", side_effect=OperationalError("statement timeout")):
        for _ in range(METHOD_ISSUE.max_attempts):
            monkeypatch.setattr(timezone, "now", lambda now=at: now)
            assert deliver_method_issue(stuck_job.pk)
            stuck_job.refresh_from_db()
            at = stuck_job.available_at
    assert stuck_job.status == SlotStatus.FAILED
    assert stuck_job.last_error == "method_error"


def test_run_kept_before_1440_still_opens_at_1440_02_while_run_kept_after_1440_does_not(
    owner_and_plant: tuple[User, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = owner_and_plant
    # Run kept at 14:40:05 Istanbul (11:40:05 UTC): past 14:40 limit, never opens.
    too_late = datetime.combine(TODAY, time(11, 40, 5), UTC)
    late_row = _keep_bid(at=too_late, share=0.15)
    _dispatch_method(too_late + timedelta(seconds=5), monkeypatch)
    assert _bid_jobs(plant) == []

    # Run kept at 14:39:30 Istanbul (11:39:30 UTC), dispatcher ticks at 14:40:02: opens and issues.
    CentreRun.objects.filter(pk=late_row.pk).delete()
    in_time = datetime.combine(TODAY, time(11, 39, 30), UTC)
    _keep_bid(at=in_time, share=0.15)
    tick_after = datetime.combine(TODAY, time(11, 40, 2), UTC)
    assert _dispatch_method(tick_after, monkeypatch) >= 1
    (bid_job,) = _bid_jobs(plant)
    assert bid_job.slot_at == in_time
    monkeypatch.setattr(timezone, "now", lambda: tick_after)
    assert deliver_method_issue(bid_job.pk)
    bid_job.refresh_from_db()
    assert bid_job.status == SlotStatus.SUCCEEDED
    assert len(_tomorrow_issues(plant)) == 2


def test_same_day_shadow_job_does_not_block_bid_round(
    owner_and_plant: tuple[User, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = owner_and_plant
    shadow_at = datetime.combine(TODAY, time(10, 15), UTC)
    MethodSlotJob.objects.create(
        plant=plant,
        slot_at=shadow_at,
        phase=SlotPhase.SHADOW,
        status=SlotStatus.SUCCEEDED,
        available_at=shadow_at,
    )
    _keep_bid(at=BID_TIME, share=0.15)
    assert _dispatch_method(BID_TIME, monkeypatch) >= 1
    live_bid = MethodSlotJob.objects.get(plant=plant, slot_at=BID_TIME, phase=SlotPhase.WINDOW)
    monkeypatch.setattr(timezone, "now", lambda: BID_TIME)
    assert deliver_method_issue(live_bid.pk)
    live_bid.refresh_from_db()
    assert live_bid.status == SlotStatus.SUCCEEDED
    assert len(_tomorrow_issues(plant)) == 2


def test_corrupt_bid_layout_counts_against_attempts_and_ends_failed(
    owner_and_plant: tuple[User, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = owner_and_plant
    kept = _keep_bid(at=BID_TIME, share=0.15)
    CentreRun.objects.filter(pk=kept.pk).update(layout={"points": None})
    _dispatch_method(BID_TIME, monkeypatch)
    (bid_job,) = _bid_jobs(plant)

    at = BID_TIME
    for expected_attempt in range(1, METHOD_ISSUE.max_attempts + 1):
        monkeypatch.setattr(timezone, "now", lambda now=at: now)
        assert deliver_method_issue(bid_job.pk)
        bid_job.refresh_from_db()
        assert bid_job.attempts == expected_attempt
        at = bid_job.available_at
    assert bid_job.status == SlotStatus.FAILED
    assert bid_job.last_error == "method_error"
    assert len(_tomorrow_issues(plant)) == 1


def test_outage_saved_between_claim_and_commit_updates_bid_row_and_holds_change_mail(
    owner_and_plant: tuple[User, Plant],
    local_mail: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner, plant = owner_and_plant
    # Send the 09:00 regular mail with change mails enabled until plan.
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
    assert len(mail.outbox) == 1
    mail.outbox.clear()

    # Keep a distinct bid run so the weather move alone is material for a change mail.
    _keep_bid(at=BID_TIME, share=0.15)
    _dispatch_method(BID_TIME, monkeypatch)
    (bid_job,) = _bid_jobs(plant)

    today_start, _ = local_day_bounds(TODAY, plant.region.timezone)
    real_compute = method_runtime._compute_bid
    mid_flight = BID_TIME + timedelta(seconds=20)
    commit_at = BID_TIME + timedelta(seconds=40)
    clock = [BID_TIME]

    def compute_while_outage_lands(*args: object, **kwargs: object) -> object:
        result = real_compute(*args, **kwargs)  # type: ignore[arg-type]
        clock[0] = mid_flight
        save_incident(
            WorkspaceMember(owner),
            plant.region.tenant_id,
            plant.region_id,
            plant.pk,
            kind="inverter",
            title="Mid-round panel loss",
            notes="",
            starts_at=today_start,
            ends_at=None,
            effect="reduced_capacity",
            stations_out=[],
            available_dc_mw=92.0,
        )
        # Even if reconciliation clears dirty_since before commit, commit must re-stamp it.
        reconcile_forecast_updates(mid_flight)
        clock[0] = commit_at
        return result

    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    with patch.object(method_runtime, "_compute_bid", side_effect=compute_while_outage_lands):
        assert deliver_method_issue(bid_job.pk)
    _, bid_row = _tomorrow_issues(plant)
    plant.refresh_from_db()
    assert plant.forecast_updates_dirty_since is not None

    # Even after the 15-minute quiet period, no change mail leaves while the outage update is open.
    before_update = commit_at + timedelta(minutes=16)
    monkeypatch.setattr(timezone, "now", lambda: before_update)
    for delivery_id in enqueue_due(before_update):
        process_notification(delivery_id, before_update)
    assert mail.outbox == []

    # Reconciling and delivering the update builds a MethodIssueVersion on bid_row itself.
    update_at = before_update + MINUTE
    monkeypatch.setattr(timezone, "now", lambda: update_at)
    reconcile_forecast_updates(update_at)
    for state in ForecastUpdateState.objects.filter(plant=plant, lane=ForecastUpdateLane.FORWARD):
        deliver_forecast_update(state.pk, lane=ForecastUpdateLane.FORWARD)
    version = MethodIssueVersion.objects.get(issue=bid_row)

    # Once updated and quiet period passes, the change mail sends with bid_row's updated version.
    send_at = update_at + timedelta(minutes=16)
    monkeypatch.setattr(timezone, "now", lambda: send_at)
    for delivery_id in enqueue_due(send_at):
        process_notification(delivery_id, send_at)
    update_mail = NotificationDelivery.objects.filter(schedule=schedule).exclude(gate="").get()
    assert len(mail.outbox) == 1
    assert update_mail.method_issue_id == bid_row.pk
    assert update_mail.method_issue_version_id == version.pk


def test_past_days_and_market_history_yield_to_live_bid_job_but_not_paused_expired_or_failed(
    owner_and_plant: tuple[User, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = owner_and_plant
    _keep_bid(at=BID_TIME, share=0.15)
    _dispatch_method(BID_TIME, monkeypatch)
    (bid_job,) = _bid_jobs(plant)

    # Open bid job at 10:35 Istanbul makes past-day renewals and market history yield.
    assert open_method_slots(BID_TIME, BID_TIME + MINUTE).filter(pk=bid_job.pk).exists()
    assert live_work_open(BID_TIME, market=False) is True
    assert method_work_due(BID_TIME, BID_TIME + MINUTE) is True

    # Paused during closing quiet (12:15 Istanbul): does not hold past days back.
    in_closing = datetime.combine(TODAY, time(9, 15), UTC)
    assert not open_method_slots(in_closing, in_closing + MINUTE).exists()
    assert live_work_open(in_closing, market=False) is False
    assert method_work_due(in_closing, in_closing + MINUTE) is False

    # Past 15:10 Istanbul cutoff (before dispatcher expires it): does not hold past days back.
    past_finish = datetime.combine(TODAY, time(12, 12), UTC)
    assert not open_method_slots(past_finish, past_finish + MINUTE).exists()
    assert live_work_open(past_finish, market=False) is False
    assert method_work_due(past_finish, past_finish + MINUTE) is False

    # Failed bid job does not hold past days back even during live bid hours.
    MethodSlotJob.objects.filter(pk=bid_job.pk).update(
        status=SlotStatus.FAILED, finished_at=BID_TIME + MINUTE
    )
    assert not open_method_slots(BID_TIME + 2 * MINUTE, BID_TIME + 3 * MINUTE).exists()
    assert live_work_open(BID_TIME + 2 * MINUTE, market=False) is False
    assert method_work_due(BID_TIME + 2 * MINUTE, BID_TIME + 3 * MINUTE) is False


def test_bid_round_guard_and_commit_edge_cases(
    owner_and_plant: tuple[User, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    owner, plant = owner_and_plant
    morning = morning_of(BID_TIME)
    morning_row = _tomorrow_issues(plant)[0]
    bid_starts = bid_run(TOMORROW).starts_at

    # Direct guard branches: missing run, missing morning, damaged/missing point values, row checks.
    assert bid_context(plant.pk, morning, TOMORROW, plant.region, BID_TIME) == "run_missing"
    kept = _keep_bid(at=BID_TIME, share=0.15)
    site_point = Point(SITE.latitude, SITE.longitude)
    assert point_values_usable(kept.pk + 99999, site_point) is False
    CentreRun.objects.filter(pk=kept.pk).update(content=b"corrupt")
    assert point_values_usable(kept.pk, site_point) is False
    assert accepts_bid_row(
        MethodIssue(status=MethodIssueStatus.METHOD_ERROR, inputs={}), morning_row, bid_starts
    ) == (False, MethodIssueStatus.METHOD_ERROR)
    assert accepts_bid_row(
        MethodIssue(status=MethodIssueStatus.ISSUED, inputs=morning_row.inputs),
        morning_row,
        bid_starts,
    ) == (False, "run_unused")
    prev_wn = morning_row.inputs["centre_runs"]["target"]["weathernext"]["starts_at"]
    assert accepts_bid_row(
        MethodIssue(status=MethodIssueStatus.ISSUED, inputs=morning_row.inputs),
        morning_row,
        datetime.fromisoformat(prev_wn),
    ) == (False, "not_newer")

    # Unusable point values end the job cleanly as point_missing without writing an issue.
    job = MethodSlotJob.objects.create(plant=plant, slot_at=BID_TIME, available_at=BID_TIME)
    monkeypatch.setattr(timezone, "now", lambda: BID_TIME)
    assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert (job.status, job.last_error) == (SlotStatus.NO_NEW_RUN, "point_missing")

    # Restore valid bid run and verify cutoff expiry and withdrawn weather during compute.
    CentreRun.objects.filter(pk=kept.pk).delete()
    _keep_bid(at=BID_TIME, share=0.15)
    real_compute = method_runtime._compute_bid
    job.delete()
    job = MethodSlotJob.objects.create(plant=plant, slot_at=BID_TIME, available_at=BID_TIME)
    clock = [datetime.combine(TODAY, time(12, 8), UTC)]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])

    # Finishing past 15:10 Istanbul cutoff while lease is still live ends the job STALE.
    def finish_past_cutoff(*args: object, **kwargs: object) -> object:
        result = real_compute(*args, **kwargs)  # type: ignore[arg-type]
        clock[0] = datetime.combine(TODAY, time(12, 11), UTC)
        return result

    with patch.object(method_runtime, "_compute_bid", side_effect=finish_past_cutoff):
        assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert (job.status, job.last_error) == (SlotStatus.STALE, "superseded")
    assert len(_tomorrow_issues(plant)) == 1

    # Withdrawn hosted run during compute triggers weather_withdrawn retry.
    job.delete()
    job = MethodSlotJob.objects.create(plant=plant, slot_at=BID_TIME, available_at=BID_TIME)
    clock[0] = datetime.combine(TODAY, time(9, 26), UTC)
    icon_id = morning_row.inputs["target_runs"]["icon_global"]["id"]

    def withdraw_during_compute(*args: object, **kwargs: object) -> object:
        result = real_compute(*args, **kwargs)  # type: ignore[arg-type]
        HostedRunWithdrawal.objects.create(
            run=HostedRun.objects.get(pk=icon_id),
            withdrawn_at=clock[0],
            reason="corrupt",
            actor=owner,
            replacement_state=WithdrawalReplacementState.REPAIR_QUEUED,
        )
        return result

    with patch.object(method_runtime, "_compute_bid", side_effect=withdraw_during_compute):
        assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert (job.status, job.last_error) == (SlotStatus.RETRY, "weather_withdrawn")

    # Claim-time refusal paths: exhausted attempts, layout refusal, missing capacity, missing facts.
    monkeypatch.setattr(timezone, "now", lambda: BID_TIME)
    exhausted = MethodSlotJob.objects.create(
        plant=plant,
        slot_at=BID_TIME + MINUTE,
        available_at=BID_TIME,
        attempts=METHOD_ISSUE.max_attempts,
    )
    assert not deliver_method_issue(exhausted.pk)
    exhausted.refresh_from_db()
    assert (exhausted.status, exhausted.last_error) == (SlotStatus.FAILED, "attempts_exhausted")

    refused_job = MethodSlotJob.objects.create(
        plant=plant, slot_at=BID_TIME + 2 * MINUTE, available_at=BID_TIME
    )
    with patch.object(method_runtime, "refusal", return_value=MethodIssueStatus.NO_CONFIGURATION):
        assert not deliver_method_issue(refused_job.pk)
    refused_job.refresh_from_db()
    assert (refused_job.status, refused_job.last_error) == (
        SlotStatus.FAILED,
        MethodIssueStatus.NO_CONFIGURATION,
    )

    no_cap = MethodSlotJob.objects.create(
        plant=plant, slot_at=BID_TIME + 3 * MINUTE, available_at=BID_TIME
    )
    with patch.object(method_runtime, "latest_capacity", return_value=None):
        assert not deliver_method_issue(no_cap.pk)
    no_cap.refresh_from_db()
    assert (no_cap.status, no_cap.last_error) == (
        SlotStatus.NO_NEW_RUN,
        MethodIssueStatus.FACTS_INCOMPLETE,
    )

    no_facts = MethodSlotJob.objects.create(
        plant=plant, slot_at=BID_TIME + 4 * MINUTE, available_at=BID_TIME
    )
    with patch.object(method_runtime, "latest_site_facts", return_value=None):
        assert not deliver_method_issue(no_facts.pk)
    no_facts.refresh_from_db()
    assert (no_facts.status, no_facts.last_error) == (
        SlotStatus.NO_NEW_RUN,
        MethodIssueStatus.FACTS_INCOMPLETE,
    )

    # Missing morning forecast returns no_morning_forecast.
    MethodIssue.objects.filter(plant=plant, target_date=TOMORROW).delete()
    assert bid_context(plant.pk, morning, TOMORROW, plant.region, BID_TIME) == "no_morning_forecast"
    assert PlantCapacity.objects.filter(plant=plant).exists()
    assert PlantMethodFacts.objects.filter(plant=plant).exists()


def test_lost_bid_lease_on_failure_leaves_other_workers_state_untouched(
    owner_and_plant: tuple[User, Plant], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, plant = owner_and_plant
    _keep_bid(at=BID_TIME, share=0.15)
    _dispatch_method(BID_TIME, monkeypatch)
    (bid_job,) = _bid_jobs(plant)

    real_compute = method_runtime._compute_bid
    clock = [BID_TIME]
    first_worker = True

    def fail_after_other_worker_takes_over(*args: object, **kwargs: object) -> object:
        nonlocal first_worker
        if first_worker:
            first_worker = False
            clock[0] = BID_TIME + LEASE + MINUTE
            assert deliver_method_issue(bid_job.pk)
            raise OperationalError("stale_worker_timeout")
        return real_compute(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    with patch.object(
        method_runtime, "_compute_bid", side_effect=fail_after_other_worker_takes_over
    ):
        assert deliver_method_issue(bid_job.pk)

    bid_job.refresh_from_db()
    assert (bid_job.status, bid_job.last_error) == (SlotStatus.SUCCEEDED, "")
    assert len(_tomorrow_issues(plant)) == 2

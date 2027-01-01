"""Boundary tests for continuous forecast refreshes on newer weather and meter data."""

from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from copy import copy, deepcopy
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from multiprocessing import get_context
from multiprocessing.connection import Connection
from threading import Event
from typing import Any
from unittest.mock import MagicMock, patch

import django
import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core import mail
from django.db import connection, connections, transaction
from django.db.models import Model
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.models import Tenant
from pyracast.background.deadlines import LEASE
from pyracast.forecast_method.contract import Member, Site
from pyracast.forecast_method.weather_selection import daylight_starts
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunWithdrawal,
    WithdrawalReplacementState,
)
from pyracast.incidents.models import OutageEffect, PlantIncident
from pyracast.incidents.operations import save_incident
from pyracast.local_time import local_day_bounds
from pyracast.metering.models import EpiasConnection, MeterEdition
from pyracast.metering.periods import withdraw_meter_edition
from pyracast.method_forecasts import runtime as method_runtime
from pyracast.method_forecasts import scheduler
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.method_forecasts.centre_weather import read_source
from pyracast.method_forecasts.forecast_update_impact import incident_impact_for_write
from pyracast.method_forecasts.forecast_update_reconcile import reconcile_forecast_updates
from pyracast.method_forecasts.forecast_update_runtime import _claim_state, deliver_forecast_update
from pyracast.method_forecasts.forecast_update_scope import recorded_meter_window_end
from pyracast.method_forecasts.gate import target_candidates
from pyracast.method_forecasts.inputs import prepare, recorded_call, recorded_inputs_match
from pyracast.method_forecasts.kgup_reads import KgupDay, kgup_forecast_days
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.method_forecasts.morning_turns import deliver_in_turn, waiting_turns
from pyracast.method_forecasts.refresh import Change, RefreshPlan, Run, Shown, newer_for_day
from pyracast.method_forecasts.refresh_reads import due_refreshes, meter_states, refresh_plans
from pyracast.method_forecasts.refresh_status import bid_round_settled, day_refresh_state
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import ForecastUpdates, NotificationDelivery, ReminderSchedule
from pyracast.notifications.scheduler import enqueue_due
from pyracast.notifications.update_assessment import current_assessment_key
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.openmeteo.public_store.child import NOT_READY
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.plants.capacity import Add, Correct, assumed_array_for_mounting, capacity_rows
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
    PlantCapacityArray,
    PlantCapacityRow,
    PlantConfiguration,
    PlantMethodFacts,
    PlantRegime,
    PlantRegimeRow,
    ProductionObservation,
)
from pyracast.plants.plan_source import MARKET_ZONE, MarketGate, gate_window
from pyracast.regions.models import AuditEvent, Region
from pyracast.stored_data import DamagedStoredDataError
from pyracast.update_clock import morning_of
from pyracast.weather_centres import collection
from pyracast.weather_centres.collection import _dispatch as dispatch_weather
from pyracast.weather_centres.damaged_runs import empty_damaged_run, filled_again
from pyracast.weather_centres.models import CentreRun, WeatherNextBox
from pyracast.weather_centres.reading.child import ReadRun
from pyracast.weather_centres.runs import Run as CentreRunKey
from pyracast.weather_centres.runs import (
    Source,
    bid_run,
    cloud_run,
    ensemble_run,
    evening_run,
    morning_run,
    weathernext_runs,
)
from tests.support.centre_weather import keep, light_for_today, stored_run
from tests.support.clouded_morning import (
    SITE,
    by_the_release_before,
    clouded_plant,
    share_of_light,
)
from tests.support.invariants import stored_again
from tests.support.meter_acquisition import bind_projection
from tests.support.meter_periods import job_for, meter_source, snapshot_of
from tests.support.metering import day_data, run_admitted_epias_job
from tests.support.method_email import local_mail as local_mail
from tests.support.method_issues import capacity_of, enrol_capacity
from tests.support.morning import ICON, hold_run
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
from tests.support.rabbitmq import install_fake_rabbitmq
from tests.support.refused_tables import application_role as application_role
from tests.support.refused_tables import locked, revoked
from tests.support.weather_centres import deliver

pytestmark = pytest.mark.django_db(transaction=True)

SECOND = timedelta(seconds=1)
MINUTE = timedelta(minutes=1)
RECORD_DAYS = 181
# 09:05 Istanbul = 06:05 UTC; 09:20 Istanbul = 06:20 UTC; 10:00 Istanbul = 07:00 UTC.
MET_OFFICE_LATE = datetime.combine(TODAY, time(6, 5), UTC)
MET_OFFICE_READ = datetime.combine(TODAY, time(5, 46, 10), UTC)
PROTECTION_END = datetime.combine(TODAY, time(6, 21), UTC)
UPLOAD_1000 = datetime.combine(TODAY, time(7, 0), UTC)
BID_TIME = datetime.combine(TODAY, time(7, 35), UTC)
CLOSING_QUIET_START = datetime.combine(TODAY, time(9, 10), UTC)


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
    dc_mw: float | None = None,
    late_today: bool = False,
    last_read: date = TODAY - DAY,
) -> tuple[User, Plant]:
    owner = clouded_plant(monkeypatch, settings, RECORD_DAYS, last_read=last_read)[0]
    plant = Plant.objects.select_related("region__tenant").get()
    if dc_mw is not None:
        (row,) = capacity_rows(capacity_of(plant))
        enrol_capacity(plant, owner, REFERENCE - HOUR, (replace(row, dc_capacity_mw=dc_mw),))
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
    if late_today:
        early = morning_run(TODAY)
        CentreRun.objects.filter(source=early.source, starts_at=early.starts_at).delete()
        _keep_at(evening_run(TODAY), at=REFERENCE - 6 * MINUTE, share=0.9)
    run_morning_schedule(plant, monkeypatch)
    return owner, plant


_DCAC = "outside_what_was_learnt:dcac"


@pytest.mark.parametrize(
    "reason", ["dual_axis", _DCAC, _DCAC + "+sun", "outside_what_was_learnt:sun+dcac"]
)
def test_only_planning_ignores_centres_for_an_ineligible_day(reason: str) -> None:
    shown = Shown(REFERENCE, {"calculation": {"corrected": False}}, reason)
    weather = {"weathernext": Run(bid_run(TOMORROW).starts_at, 1, BID_TIME)}
    ignored = newer_for_day(TOMORROW, TOMORROW, shown, weather, {})
    assert ignored == newer_for_day(TOMORROW, TOMORROW, shown, {}, {})
    assert ignored.reason == "not_newer"
    assert ignored.bid_settled
    assert not ignored.bid
    assert not ignored.arrivals
    published = newer_for_day(TOMORROW, TOMORROW, shown, weather, {}, calculated={})
    assert published.bid
    assert published.sources == {"weathernext"}
    hosted = {"icon_global": Run(REFERENCE, 2, UPLOAD_1000)}
    changed = newer_for_day(TOMORROW, TOMORROW, shown, weather | hosted, {"day": 1})
    assert changed == newer_for_day(TOMORROW, TOMORROW, shown, hosted, {"day": 1})
    assert changed.arrivals == [UPLOAD_1000]
    assert changed.sources == {"icon_global"}
    assert changed.meter_changed


@pytest.mark.parametrize(
    "reason",
    [
        None,
        "",
        "dual_axis_other",
        "dcac",
        "other:" + _DCAC,
        _DCAC + "_power",
        "outside_what_was_learnt:acdcac",
        "outside_what_was_learnt:sun+kb",
        "short_record",
        "no_hour_to_answer_for",
        "no_run_of_a_weather_centre",
    ],
)
def test_other_refusals_still_wait_for_and_take_the_bid_run(reason: str | None) -> None:
    shown = Shown(REFERENCE, {"calculation": {"corrected": False}}, reason)
    assert not newer_for_day(TOMORROW, TOMORROW, shown, {}, {}).bid_settled
    weather = {"weathernext": Run(bid_run(TOMORROW).starts_at, 1, BID_TIME)}
    assert newer_for_day(TOMORROW, TOMORROW, shown, weather, {}).bid


def test_dcac_base_does_not_wait_or_recalculate_for_a_late_centre(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings, with_met_office_morning=False, dc_mw=78.4)
    (morning,) = _day_issues(plant, TOMORROW)
    assert morning.diagnostics["correction_withheld"] == _DCAC
    assert morning.inputs["calculation"] == {"corrected": False}
    assert "centre_runs" not in morning.inputs
    _keep_at(morning_run(TOMORROW), at=MET_OFFICE_LATE)
    for now in (PROTECTION_END, UPLOAD_1000):
        _dispatch_method(now, monkeypatch)
        assert not _refresh_jobs(plant)
        assert _day_issues(plant, TOMORROW) == [morning]
        assert day_refresh_state(plant, TOMORROW, REFERENCE, now) == "none"
        assert bid_round_settled(plant, TOMORROW, REFERENCE, now)


def test_the_first_round_after_the_release_corrects_a_base_that_it_need_not_keep(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    with by_the_release_before():
        _, plant = _setup_morning(monkeypatch, settings, dc_mw=84.8)
        before = {day: _day_issues(plant, day)[0] for day in (TODAY, TOMORROW, AFTER)}
        assert refresh_plans(REFERENCE, UPLOAD_1000, [plant.pk])[plant.pk].pending == {}
        assert bid_round_settled(plant, TOMORROW, REFERENCE, UPLOAD_1000)
    for morning in before.values():
        assert morning.diagnostics["correction_withheld"] == _DCAC

    # No weather came since: the runs that the morning left unused make their days due.
    _dispatch_method(UPLOAD_1000, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert not bid_round_settled(plant, TOMORROW, REFERENCE, UPLOAD_1000)
    assert deliver_method_issue(job.pk)

    def assert_renewed(*days: date) -> None:
        for day in days:
            first, renewed = _day_issues(plant, day)
            assert first == before[day]
            assert renewed.inputs["calculation"]["corrected"]
            assert renewed.inputs["centre_runs"]["target"]
            assert "correction_withheld" not in renewed.diagnostics

    assert_renewed(TODAY, TOMORROW)
    assert _day_issues(plant, AFTER) == [before[AFTER]]
    _dispatch_method(UPLOAD_1000 + 10 * MINUTE, monkeypatch)
    assert _refresh_jobs(plant) == [job]
    # The day after tomorrow waits, as at every plant, for the first run that reaches it.
    _keep_at(cloud_run(AFTER), at=BID_TIME)
    _dispatch_method(BID_TIME + 2 * MINUTE, monkeypatch)
    (_, later) = _refresh_jobs(plant)
    assert deliver_method_issue(later.pk)
    assert_renewed(AFTER)


def _change_dc(
    owner: User,
    plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
    dc: float,
    *,
    first: date | None = None,
) -> None:
    install_fake_rabbitmq(monkeypatch)
    capacity = capacity_of(plant)
    (row,) = capacity_rows(capacity)
    monkeypatch.setattr(timezone, "now", lambda: UPLOAD_1000)
    save_capacity(
        WorkspaceMember(owner),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        capacity.revision,
        Correct(replace(row, dc_capacity_mw=dc))
        if first is None
        else Add(replace(row, entry=0, first_day=first, dc_capacity_mw=dc)),
    )
    reconcile_forecast_updates(UPLOAD_1000)
    for state in ForecastUpdateState.objects.filter(plant=plant, lane=ForecastUpdateLane.FORWARD):
        deliver_forecast_update(state.pk, lane=ForecastUpdateLane.FORWARD)


def test_restoring_capacity_reopens_centre_refresh_for_a_dcac_base(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings, with_met_office_morning=False, dc_mw=78.4)
    (morning,) = _day_issues(plant, TOMORROW)
    assert morning.diagnostics["correction_withheld"] == _DCAC
    capacity = capacity_of(plant)
    _change_dc(owner, plant, monkeypatch, 100.0)
    version = morning.versions.get()
    assert version.diagnostics["correction_withheld"] == "no_correction_served"
    assert version.inputs["calculation"] == {"corrected": False}
    assert "centre_runs" not in version.inputs
    morning.refresh_from_db()
    assert morning.diagnostics["correction_withheld"] == _DCAC
    assert morning.capacity_id == capacity.pk
    (late,) = _keep_at(morning_run(TOMORROW), at=BID_TIME)
    _dispatch_method(BID_TIME + 2 * MINUTE, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    _, renewed = _day_issues(plant, TOMORROW)
    assert renewed.inputs["centre_runs"]["target"]["met_office"]["id"] == late.pk


def test_a_dated_dc_change_keeps_the_bid_idle_while_today_refreshes(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings, late_today=True)
    (morning,) = _day_issues(plant, TOMORROW)
    assert morning.inputs["calculation"]["corrected"]
    _change_dc(owner, plant, monkeypatch, 78.4, first=TOMORROW)
    assert morning.versions.get().diagnostics["correction_withheld"] == _DCAC
    _keep_at(morning_run(TODAY), bid_run(TOMORROW), at=BID_TIME)
    now = BID_TIME + 2 * MINUTE
    _dispatch_method(now, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert day_refresh_state(plant, TODAY, REFERENCE, now) == "calculating"
    assert day_refresh_state(plant, TOMORROW, REFERENCE, now) == "none"
    assert bid_round_settled(plant, TOMORROW, REFERENCE, now)
    assert deliver_method_issue(job.pk)
    assert len(_day_issues(plant, TODAY)) == 2
    assert _day_issues(plant, TOMORROW) == [morning]


@pytest.mark.parametrize(("dc_mw", "available"), [(78.4, 70.0), (148.0, 100.0), (78.4, None)])
def test_dcac_still_excludes_the_whole_plant_after_an_edit(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, dc_mw: float, available: float | None
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings, dc_mw=dc_mw)
    (morning,) = _day_issues(plant, TOMORROW)
    assert morning.diagnostics["correction_withheld"] == _DCAC
    if available is not None:
        install_fake_rabbitmq(monkeypatch)
        _take_a_little_out(owner, plant, monkeypatch, available_dc_mw=available)
    else:
        _change_dc(owner, plant, monkeypatch, 79.2)
    version = morning.versions.get()
    assert version.diagnostics["correction_withheld"] == _DCAC
    assert version.steps != morning.steps
    _keep_at(bid_run(TOMORROW), at=BID_TIME)
    _dispatch_method(BID_TIME + 2 * MINUTE, monkeypatch)
    assert not _refresh_jobs(plant)


@pytest.mark.parametrize("meter", [True, False])
def test_a_dcac_base_renews_without_waiting_for_the_bid(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, local_mail: None, *, meter: bool
) -> None:
    owner, plant = _setup_morning(
        monkeypatch, settings, dc_mw=78.4, last_read=TODAY - 2 * DAY if meter else TODAY - DAY
    )
    schedule = _regular_mail(owner, plant, monkeypatch, ForecastUpdates.PLAN)
    monkeypatch.setattr(timezone, "now", lambda: UPLOAD_1000)
    if meter:
        seed_meter_days(plant, owner, TODAY - DAY, TODAY - DAY, share=share_of_light)
    else:
        hosted = hold_run(Member.AIFS025, datetime.combine(TODAY, time(), UTC), UPLOAD_1000)
    now = UPLOAD_1000 + 2 * MINUTE
    _dispatch_method(now, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    before, renewed = _day_issues(plant, TOMORROW)
    if meter:
        assert renewed.inputs["meter_sha256"] != before.inputs["meter_sha256"]
    else:
        assert renewed.inputs["target_runs"][Member.AIFS025]["id"] == hosted
    assert renewed.inputs["calculation"] == {"corrected": False}
    assert renewed.diagnostics["correction_withheld"] == _DCAC
    bid = bid_run(TOMORROW)
    assert not CentreRun.objects.filter(source=bid.source, starts_at=bid.starts_at).exists()
    evidence = current_assessment_key(schedule, gate_window(MarketGate.SALE, TOMORROW), now)
    assert evidence is not None
    assert evidence.key.issue_id == renewed.pk
    assert not evidence.key.awaiting_bid_round


def test_morning_is_blocked_only_if_every_shared_run_is_older() -> None:
    midnight = datetime.combine(TODAY - DAY, time(), UTC)
    shown = {
        "target_runs": {
            name: {"initialised_at": midnight.isoformat()} for name in ("icon_global", "gfs_global")
        }
    }

    def refusal(weather: dict[str, Run], reference: datetime = REFERENCE) -> str:
        return newer_for_day(
            TODAY, TOMORROW, Shown(reference, shown), weather, {}, calculated={}, morning=REFERENCE
        ).reason

    fallback = Run(midnight - DAY, 1)
    both = {"icon_global": fallback, "gfs_global": fallback}
    assert refusal(both, REFERENCE - DAY) == ""
    assert refusal(both) == "older_weather"
    assert refusal(both, BID_TIME) == "older_weather"
    assert refusal({"icon_global": fallback, "gfs_global": Run(midnight, 2)}) == ""


_START = datetime.combine(TODAY - DAY, time(18), UTC)
_NEWEST = _START + 6 * HOUR
_METER = (TODAY - 2 * DAY).isoformat()
_HOSTED = {"icon_global": 1, "gfs_global": 2}
_CENTRES = ("ensemble", "weathernext")


def _renewal(
    lost: tuple[str, ...] = (),
    *,
    newer: tuple[str, ...] = ("gfs_global",),
    meter: int = 1,
    withdrawn: int | None = None,
    **calculated: object,
) -> Change:
    at = _START.isoformat()
    shown = {
        "target_runs": {k: {"id": pk, "initialised_at": at} for k, pk in _HOSTED.items()},
        "centre_runs": {"target": {k: {"id": 1, "starts_at": at} for k in _CENTRES}},
        "calculation": {"corrected": True},
        "incident_revision_ids": [3, 4],
        "capacity_id": 1,
        "meter_state": {_METER: 1},
        "meter_sha256": "1",
    }
    weather = {
        name: Run(_NEWEST if name in newer else _START, _HOSTED.get(name, 1))
        for name in (*_HOSTED, *_CENTRES)
        if name not in lost
    }
    return newer_for_day(
        TOMORROW,
        TOMORROW,
        Shown(REFERENCE, shown),
        weather,
        {_METER: meter},
        calculated={
            "calculation": {"corrected": True},
            "incident_revision_ids": [4],
            "capacity_id": 1,
            "meter_sha256": str(meter),
        }
        | calculated,
        withdrawn=set() if withdrawn is None else {withdrawn},
    )


_UNCORRECTED = {"corrected": False}
_ALL = (*_HOSTED, *_CENTRES)


@pytest.mark.parametrize(
    ("renewal", "reason"),
    [
        (partial(_renewal), ""),
        # No newer run of others makes up for a lost source or the lost correction.
        (partial(_renewal, ("icon_global",), newer=("gfs_global", "weathernext")), "knows_less"),
        (partial(_renewal, ("ensemble",), newer=_ALL), "knows_less"),
        (partial(_renewal, newer=_ALL, calculation=_UNCORRECTED), "knows_less"),
        # A change of the plant's record is always shown.
        (partial(_renewal, ("icon_global",), meter=2), ""),
        (partial(_renewal, meter=2, calculation=_UNCORRECTED), ""),
        (partial(_renewal, ("icon_global",), capacity_id=2), ""),
        (partial(_renewal, ("icon_global",), incident_revision_ids=[4, 5]), ""),
        # A withdrawn run excuses its own source and no other; a centre run is never withdrawn.
        (partial(_renewal, ("icon_global",), withdrawn=1), ""),
        (partial(_renewal, ("icon_global", "ensemble"), withdrawn=1), "knows_less"),
        (partial(_renewal, ("icon_global", "gfs_global"), withdrawn=1), "knows_less"),
    ],
)
def test_a_forecast_that_knows_less_does_not_replace_the_shown_one(
    renewal: Callable[[], Change], reason: str
) -> None:
    assert renewal().reason == reason


def test_a_withdrawn_run_that_is_issued_again_for_its_start_counts_as_newer() -> None:
    at = _START.isoformat()
    shown = Shown(REFERENCE, {"target_runs": {"icon_global": {"id": 1, "initialised_at": at}}})
    again = {"icon_global": Run(_START, 9)}

    def changed(withdrawn: set[int]) -> set[str]:
        return newer_for_day(TOMORROW, TOMORROW, shown, again, {}, withdrawn=withdrawn).sources

    assert changed({1}) == {"icon_global"}
    assert changed(set()) == set()


def test_a_source_that_is_lost_for_a_while_keeps_the_shown_forecast_until_its_return(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings, with_met_office_morning=False)
    before = _day_issues(plant, TOMORROW)[0].inputs["centre_runs"]["target"]
    CentreRun.objects.filter(pk=before["ensemble"]["id"]).delete()
    _dispatch_method(PROTECTION_END, monkeypatch)
    assert not _refresh_jobs(plant)

    _keep_at(morning_run(TOMORROW), at=UPLOAD_1000)
    _dispatch_method(UPLOAD_1000 + 2 * MINUTE, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert (job.status, job.last_error) == (SlotStatus.NO_NEW_RUN, "knows_less")
    assert len(_day_issues(plant, TOMORROW)) == 1
    _dispatch_method(UPLOAD_1000 + 4 * MINUTE, monkeypatch)
    assert _refresh_jobs(plant) == [job]

    (returned,) = _keep_at(ensemble_run(TOMORROW), at=BID_TIME)
    _dispatch_method(BID_TIME + 2 * MINUTE, monkeypatch)
    assert deliver_method_issue(_refresh_jobs(plant)[1].pk)
    _, restored = _day_issues(plant, TOMORROW)
    pins = restored.inputs["centre_runs"]["target"]
    assert pins["ensemble"]["id"] == returned.pk
    assert pins["met_office"]["starts_at"] == morning_run(TOMORROW).starts_at.isoformat()
    _dispatch_method(BID_TIME + 4 * MINUTE, monkeypatch)
    assert len(_refresh_jobs(plant)) == 2


@pytest.mark.parametrize("available", ["bid", "evening", "none"])
def test_next_morning_reaches_page_and_mail_even_when_weathernext_falls_back(
    available: str, monkeypatch: pytest.MonkeyPatch, settings: LazySettings, local_mail: None
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings)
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
    expected = bid_run(TOMORROW)
    if available == "none":
        CentreRun.objects.filter(source=expected.source).delete()
    elif available == "evening":
        pin = pre_bid_row.inputs["centre_runs"]["target"]["weathernext"]
        CentreRun.objects.filter(pk=pin["id"]).delete()
        expected = weathernext_runs(TOMORROW)[0]
    run_morning_schedule(plant, monkeypatch, reference=next_morning)
    shown = chosen_days(plant, TOMORROW, AFTER, now=next_morning + HOUR)[TOMORROW].issue
    assert shown is not None
    assert shown.reference_at == next_morning
    used = shown.inputs["centre_runs"]["target"]
    if available == "none":
        assert "weathernext" not in used
    else:
        assert used["weathernext"]["starts_at"] == expected.starts_at.isoformat()
    schedule = _regular_mail(owner, plant, monkeypatch, ForecastUpdates.DAY, next_morning)
    delivery = NotificationDelivery.objects.get(schedule=schedule, gate="")
    assert delivery.status == "sent"
    assert delivery.today_issue_id == shown.pk


def _keep_for_both_days(run: CentreRunKey, *, at: datetime, share: float) -> tuple[int, int]:
    """What a run of Met Office brings for the day before its own and for its own."""
    today = light_for_today(SITE, run, share)
    today.published_at = today.read_at = at
    today.save()
    (tomorrow,) = _keep_at(run, at=at, share=share)
    return today.pk, tomorrow.pk


def _light_of(issue: MethodIssue) -> int:
    pinned: int = issue.inputs["centre_runs"]["target"]["met_office"]["id"]
    return pinned


@pytest.mark.parametrize(
    ("moment", "day", "run"),
    [
        # In Istanbul 06:35, 09:05 and 12:45 of the day itself.
        ("01-01 03:35", date(2027, 1, 1), "12-31 18"),
        ("01-01 06:05", date(2027, 1, 1), "01-01 00"),
        ("01-01 09:45", date(2027, 1, 1), "01-01 00"),
        # 06:35, 09:05, 12:00, 14:30 and 15:00 of the day before.
        ("12-31 03:35", date(2027, 1, 1), "12-30 18"),
        ("12-31 06:05", date(2027, 1, 1), "12-31 00"),
        ("12-31 09:00", date(2027, 1, 1), "12-31 00"),
        ("12-31 11:30", date(2027, 1, 1), "12-31 00"),
        ("12-31 12:00", date(2027, 1, 1), "12-31 06"),
        ("01-01 03:35", date(2027, 1, 2), "12-31 18"),
        ("12-31 03:35", date(2026, 12, 31), "12-30 18"),
    ],
)
def test_the_newest_run_in_the_store_gives_the_light_across_the_change_of_year(
    moment: str, day: date, run: str
) -> None:
    for start in [datetime(2026, 12, 29, tzinfo=UTC) + hours * HOUR for hours in range(0, 97, 6)]:
        stored = CentreRunKey(Source.MET_OFFICE, start)
        if start.hour != 12:
            light_for_today(SITE, stored, 0.5).save()
        if start.hour in (0, 18):
            keep(SITE, stored)
    known_at = datetime.fromisoformat(f"{2027 if moment < '02' else 2026}-{moment}+00:00")
    today = known_at.astimezone(MARKET_ZONE).date()

    reading = read_source(
        Source.MET_OFFICE,
        SITE,
        date(2026, 12, 29),
        day,
        known_at=known_at,
        include_bid=True,
        include_today=day == today,
    )

    *past, newest = sorted(reading.runs, key=lambda kept: kept.day)
    assert (newest.day, f"{newest.starts_at:%m-%d %H}") == (day, run)
    # The days before keep the run of their own morning, which every fit has read.
    assert past
    assert all(kept.starts_at == morning_run(kept.day).starts_at for kept in past)


def test_a_met_office_run_renews_both_days_minutes_after_the_morning(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings, with_met_office_morning=False)
    run = morning_run(TOMORROW)
    kept = _keep_for_both_days(run, at=MET_OFFICE_READ, share=0.15)
    _dispatch_method(MET_OFFICE_READ + MINUTE, monkeypatch)
    assert _refresh_jobs(plant) == []
    _dispatch_method(MET_OFFICE_READ + 2 * MINUTE, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)

    for day, pk in zip((TODAY, TOMORROW), kept, strict=True):
        before, after = (issue.inputs for issue in _day_issues(plant, day))
        used, last = (inputs["centre_runs"]["target"] for inputs in (after, before))
        light = used["met_office"]
        assert (light["id"], light["starts_at"]) == (pk, run.starts_at.isoformat())
        # Nothing but the light of the day changes: neither its other sources nor its past.
        assert used | {"met_office": 0} == last | {"met_office": 0}
        assert after["target_runs"] == before["target_runs"]
        assert {*after["centre_runs"]["ids"]} ^ {*before["centre_runs"]["ids"]} == {
            pk,
            last["met_office"]["id"],
        }
    assert len(_day_issues(plant, AFTER)) == 1
    _dispatch_method(PROTECTION_END, monkeypatch)
    assert _refresh_jobs(plant) == [job]


def test_a_run_that_arrives_during_a_calculation_starts_the_next_round(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings, with_met_office_morning=False)
    _keep_at(bid_run(TOMORROW), at=UPLOAD_1000, share=0.15)
    started = UPLOAD_1000 + 2 * MINUTE
    _dispatch_method(started, monkeypatch)
    (job,) = _refresh_jobs(plant)
    compute = method_runtime._compute_refresh
    arrived: list[int] = []

    def meanwhile(*args: Any, **kwargs: Any) -> Any:
        if not arrived:
            arrived.extend(
                _keep_for_both_days(morning_run(TOMORROW), at=started + 30 * SECOND, share=0.15)
            )
        return compute(*args, **kwargs)

    monkeypatch.setattr(method_runtime, "_compute_refresh", meanwhile)
    assert deliver_method_issue(job.pk)
    assert _light_of(_day_issues(plant, TOMORROW)[-1]) not in arrived

    _dispatch_method(started + 3 * MINUTE, monkeypatch)
    _, following = _refresh_jobs(plant)
    assert deliver_method_issue(following.pk)
    assert [_light_of(_day_issues(plant, day)[-1]) for day in (TODAY, TOMORROW)] == arrived


@pytest.mark.parametrize("damaged", [False, True])
def test_a_day_goes_back_to_the_older_run_when_the_newest_is_taken_away(
    damaged: bool, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings, with_met_office_morning=False)
    older = _light_of(_day_issues(plant, TOMORROW)[0])
    newest = _keep_for_both_days(morning_run(TOMORROW), at=MET_OFFICE_READ, share=0.15)[1]
    _dispatch_method(MET_OFFICE_READ + 2 * MINUTE, monkeypatch)
    assert deliver_method_issue(_refresh_jobs(plant)[0].pk)
    assert _light_of(_day_issues(plant, TOMORROW)[-1]) == newest

    if damaged:
        CentreRun.objects.filter(pk=newest).update(content=b"damaged")
        empty_damaged_run(newest)
    else:
        CentreRun.objects.filter(pk=newest).delete()
    # The forecast that stands was made from the whole run, so its loss alone changes nothing.
    _dispatch_method(UPLOAD_1000, monkeypatch)
    assert len(_refresh_jobs(plant)) == 1

    _keep_at(bid_run(TOMORROW), at=BID_TIME, share=0.15)
    _dispatch_method(BID_TIME + 2 * MINUTE, monkeypatch)
    assert deliver_method_issue(_refresh_jobs(plant)[1].pk)
    assert _light_of(_day_issues(plant, TOMORROW)[-1]) == older

    if damaged:
        assert filled_again(stored_run(SITE, morning_run(TOMORROW), 0.15))
    else:
        (again,) = _keep_at(morning_run(TOMORROW), at=BID_TIME + 3 * MINUTE, share=0.15)
        newest = again.pk
    _dispatch_method(BID_TIME + 6 * MINUTE, monkeypatch)
    assert deliver_method_issue(_refresh_jobs(plant)[2].pk)
    assert _light_of(_day_issues(plant, TOMORROW)[-1]) == newest


def test_a_run_found_damaged_in_its_round_is_used_once_it_is_whole_again(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings, with_met_office_morning=False)
    (kept,) = _keep_at(morning_run(TOMORROW), at=MET_OFFICE_READ, share=0.15)
    CentreRun.objects.filter(pk=kept.pk).update(content=b"damaged")
    _dispatch_method(MET_OFFICE_READ + 2 * MINUTE, monkeypatch)
    (job,) = _refresh_jobs(plant)
    deliver_method_issue(job.pk)
    kept.refresh_from_db()
    assert not kept.content
    job.refresh_from_db()
    if job.status == SlotStatus.RETRY:
        monkeypatch.setattr(timezone, "now", lambda: job.available_at + SECOND)
        deliver_method_issue(job.pk)
    assert len(_day_issues(plant, TOMORROW)) == 1

    assert filled_again(stored_run(SITE, morning_run(TOMORROW), 0.15))
    _dispatch_method(UPLOAD_1000, monkeypatch)
    assert deliver_method_issue(_refresh_jobs(plant)[-1].pk)
    assert _light_of(_day_issues(plant, TOMORROW)[-1]) == kept.pk


def test_the_runs_of_a_night_make_one_round(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings)
    arrival = datetime.combine(TODAY, time(23, 30), UTC)
    hold_run(Member.AIFS025, datetime.combine(TODAY, time(18), UTC), arrival)
    for minutes in (2, 14):
        _dispatch_method(arrival + minutes * MINUTE, monkeypatch)
        assert _refresh_jobs(plant) == []
    light = light_for_today(SITE, evening_run(AFTER), 0.15)
    light.published_at = light.read_at = arrival + 16 * MINUTE
    light.save()
    _dispatch_method(arrival + 18 * MINUTE, monkeypatch)
    assert _refresh_jobs(plant) == []

    # Twenty minutes after the first at the latest.
    _dispatch_method(arrival + 21 * MINUTE, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    renewed = _day_issues(plant, TOMORROW)[-1].inputs
    assert renewed["centre_runs"]["target"]["met_office"]["id"] == light.pk
    assert renewed["target_runs"][Member.AIFS025.value]["initialised_at"].startswith(f"{TODAY}T18")


@pytest.mark.parametrize("in_trouble", [False, True])
def test_newer_weather_waits_until_the_morning_of_the_customers_is_through(
    in_trouble: bool, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    plant = clouded_plant(monkeypatch, settings, RECORD_DAYS)[1]
    first = TODAY - RECORD_DAYS * DAY
    member, _, _, _, slow = make_tracker_site(label="slow", first_day=first)
    seed_meter_days(slow, member, first, TODAY - DAY, share=share_of_light)
    keep(SITE, ensemble_run(TOMORROW), evening_run(TOMORROW), cloud_run(TOMORROW))
    run_morning_schedule(plant, monkeypatch)
    waiting = MethodSlotJob.objects.get(plant=slow, slot_at=REFERENCE)
    newest = _keep_for_both_days(morning_run(TOMORROW), at=MET_OFFICE_READ, share=0.15)[1]
    # Between two tries.
    last_look, catch_up = REFERENCE + 10 * MINUTE, REFERENCE + 45 * MINUTE
    waiting.status = SlotStatus.RETRY
    waiting.available_at = catch_up if in_trouble else last_look
    waiting.save()

    _dispatch_method(last_look - MINUTE / 60, monkeypatch)
    assert _refresh_jobs(plant) == []
    if in_trouble:
        _dispatch_method(REFERENCE + 40 * MINUTE, monkeypatch)
        assert _refresh_jobs(plant) == []
        # 09:20 in Istanbul: the others wait no longer for it.
        _dispatch_method(REFERENCE + 41 * MINUTE, monkeypatch)
        assert len(_refresh_jobs(plant)) == 1
        return
    monkeypatch.setattr(timezone, "now", lambda: last_look)
    assert deliver_method_issue(waiting.pk)
    _dispatch_method(last_look + MINUTE, monkeypatch)
    assert len(_refresh_jobs(plant)) == 1
    # The one that came late to its morning found the run there and needs no round.
    assert _light_of(_day_issues(slow, TOMORROW)[0]) == newest
    assert _refresh_jobs(slow) == []


def test_late_met_office_at_0905_refreshes_tomorrow_only_and_at_once(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings, with_met_office_morning=False)
    morning_row = _day_issues(plant, TOMORROW)[0]
    assert morning_row.inputs["centre_runs"]["target"]["met_office"]["starts_at"] == (
        evening_run(TOMORROW).starts_at.isoformat()
    )

    _keep_at(morning_run(TOMORROW), at=MET_OFFICE_LATE, share=0.15)
    assert _dispatch_method(MET_OFFICE_LATE + 2 * MINUTE, monkeypatch) >= 1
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


@pytest.mark.parametrize("standby", [False, True])
def test_late_older_run_does_not_open_refresh_and_a_lost_source_is_refused(
    standby: bool, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings)
    morning_row = _day_issues(plant, TOMORROW)[0]
    evening = evening_run(TOMORROW)
    CentreRun.objects.filter(source=evening.source, starts_at=evening.starts_at).delete()
    _keep_at(evening, at=UPLOAD_1000, share=0.1)
    _dispatch_method(UPLOAD_1000 + 2 * MINUTE, monkeypatch)
    assert _refresh_jobs(plant) == []

    # Losing both runs leaves no Met Office run beside the newer WeatherNext.
    CentreRun.objects.filter(day=TOMORROW, source=evening.source).delete()
    _keep_at(bid_run(TOMORROW), at=BID_TIME, share=0.15)
    after_gather = BID_TIME + timedelta(seconds=90)
    assert _dispatch_method(after_gather, monkeypatch) >= 1
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert (job.status, job.last_error) == (SlotStatus.NO_NEW_RUN, "knows_less")
    assert len(_day_issues(plant, TOMORROW)) == 1

    # Next scheduler tick never opens a second job for the same refused inputs.
    _dispatch_method(after_gather + 5 * MINUTE, monkeypatch)
    assert len(_refresh_jobs(plant)) == 1

    # A withdrawal excuses the run that was taken back, not the Met Office run that is gone.
    withdrawn = after_gather + 6 * MINUTE
    if standby:
        backup = hold_run(ICON, datetime.combine(TODAY - DAY, time(), UTC), withdrawn)
    HostedRunWithdrawal.objects.create(
        run=HostedRun.objects.get(pk=morning_row.inputs["target_runs"]["icon_global"]["id"]),
        withdrawn_at=withdrawn,
        reason="corrupt",
        actor=owner,
        replacement_state=WithdrawalReplacementState.REPAIR_QUEUED,
    )
    _dispatch_method(withdrawn + 2 * MINUTE, monkeypatch)
    _, retry = _refresh_jobs(plant)
    assert deliver_method_issue(retry.pk)
    retry.refresh_from_db()
    assert (retry.status, retry.last_error) == (SlotStatus.NO_NEW_RUN, "knows_less")

    _keep_at(morning_run(TOMORROW), at=withdrawn + 3 * MINUTE)
    _dispatch_method(withdrawn + 6 * MINUTE, monkeypatch)
    assert deliver_method_issue(_refresh_jobs(plant)[2].pk)
    _, refreshed = _day_issues(plant, TOMORROW)
    if standby:
        assert refreshed.inputs["target_runs"]["icon_global"]["id"] == backup
    else:
        assert "icon_global" not in refreshed.inputs["target_runs"]
    pins = refreshed.inputs["centre_runs"]["target"]
    assert pins["met_office"]["starts_at"] == morning_run(TOMORROW).starts_at.isoformat()
    assert pins["weathernext"]["starts_at"] == bid_run(TOMORROW).starts_at.isoformat()


def test_a_damaged_bid_run_opens_its_round_only_once_it_is_read_again(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings)
    (bid,) = _keep_at(bid_run(TOMORROW), at=BID_TIME, share=0.15)
    CentreRun.objects.filter(pk=bid.pk).update(content=b"damaged")
    empty_damaged_run(bid.pk)
    ready = BID_TIME + timedelta(seconds=90)

    _dispatch_method(ready, monkeypatch)

    assert _refresh_jobs(plant) == []
    assert not bid_round_settled(plant, TOMORROW, REFERENCE, ready)

    assert filled_again(stored_run(SITE, bid_run(TOMORROW), 0.15))
    _dispatch_method(ready + MINUTE, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    pins = _day_issues(plant, TOMORROW)[-1].inputs["centre_runs"]["target"]
    assert pins["weathernext"]["id"] == bid.pk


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

    # Identical production values leave the input digest unchanged.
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
    assert len(_refresh_jobs(plant)) == 1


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
    (kept,) = _keep_at(
        bid_run(TOMORROW), site=SITE, at=BID_TIME + timedelta(microseconds=770), share=0.15
    )
    after_gather = BID_TIME + 2 * MINUTE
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
    _dispatch_method(after_gather + 4 * MINUTE, monkeypatch)
    assert len(_refresh_jobs(plant_b)) == 1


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

    # At 10:02:00 (90s after second): one job opens.
    assert _dispatch_method(second_at + timedelta(seconds=90), monkeypatch) >= 1
    (job,) = _refresh_jobs(plant)
    assert job.slot_at == second_at + timedelta(seconds=90)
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


def test_plant_without_a_morning_has_its_first_round_beside_the_others(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, existing = _setup_morning(monkeypatch, settings)
    noon = datetime.combine(TODAY, time(9, 0), UTC)  # 12:00 Istanbul
    monkeypatch.setattr(timezone, "now", lambda: noon)
    first = TODAY - RECORD_DAYS * DAY
    member, _, _, _, noon_plant = make_tracker_site(label="noon", first_day=first)
    seed_meter_days(noon_plant, member, first, TODAY - DAY, share=share_of_light)

    _keep_at(bid_run(TOMORROW), at=noon + 30 * MINUTE, share=0.15)
    assert not bid_round_settled(noon_plant, TOMORROW, REFERENCE, noon)
    _dispatch_method(noon + 35 * MINUTE, monkeypatch)
    assert bid_round_settled(noon_plant, TOMORROW, REFERENCE, noon + 35 * MINUTE)
    assert len(_refresh_jobs(existing)) == 1
    (first_round,) = _refresh_jobs(noon_plant)
    assert deliver_method_issue(first_round.pk)
    assert len(_day_issues(noon_plant, TOMORROW)) == 1


def test_a_plant_approved_a_minute_before_has_the_newest_run_for_both_days(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _setup_morning(monkeypatch, settings, with_met_office_morning=False)
    kept = _keep_for_both_days(morning_run(TOMORROW), at=MET_OFFICE_READ, share=0.15)
    approved = MET_OFFICE_READ + 5 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: approved)
    first = TODAY - RECORD_DAYS * DAY
    member, _, _, _, plant = make_tracker_site(label="new", first_day=first)
    seed_meter_days(plant, member, first, TODAY - DAY, share=share_of_light)

    _dispatch_method(approved + MINUTE, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)

    issues = [_day_issues(plant, day) for day in (TODAY, TOMORROW)]
    assert [[_light_of(issue) for issue in rows] for rows in issues] == [[pk] for pk in kept]


def test_new_plants_hold_no_bid_round_up(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, running = _setup_morning(monkeypatch, settings)
    before_noon = datetime.combine(TODAY, time(8, 59), UTC)
    monkeypatch.setattr(timezone, "now", lambda: before_noon)
    first = TODAY - RECORD_DAYS * DAY
    new: dict[bool, list[Plant]] = {True: [], False: []}
    for number in range(20):
        ready = number % 2 == 0
        member, _, _, _, plant = make_tracker_site(label=f"new-{number}", first_day=first)
        since = first if ready else TODAY - 3 * DAY
        seed_meter_days(plant, member, since, TODAY - DAY, share=share_of_light)
        new[ready].append(plant)
    _dispatch_method(before_noon, monkeypatch)
    assert all(len(_refresh_jobs(plant)) == 1 for plant in new[True])
    assert not any(_refresh_jobs(plant) for plant in new[False])
    assert not bid_round_settled(new[False][0], TOMORROW, REFERENCE, before_noon)

    noon = before_noon + MINUTE
    _keep_at(bid_run(TOMORROW), at=noon, share=0.15)
    bid_time = noon + 2 * MINUTE
    _dispatch_method(bid_time, monkeypatch)
    bid = _refresh_jobs(running)[-1]
    turns = waiting_turns(bid_time)
    assert len(turns) == 11
    assert turns[0][2] == bid.pk
    assert turns[0][0] < turns[1][0]
    deliver_in_turn(0)
    bid.refresh_from_db()
    assert bid.status == SlotStatus.SUCCEEDED


def test_new_plants_wait_behind_a_running_one_while_a_gate_is_open(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, running = _setup_morning(monkeypatch, settings)

    def at(clock: time) -> datetime:
        return datetime.combine(TODAY, clock, MARKET_ZONE).astimezone(UTC)

    _keep_at(bid_run(TOMORROW), at=at(time(12)), share=0.15)
    _dispatch_method(at(time(12, 2)), monkeypatch)
    assert deliver_method_issue(_refresh_jobs(running)[0].pk)

    queued = at(time(14, 55))
    monkeypatch.setattr(timezone, "now", lambda: queued)
    first = TODAY - RECORD_DAYS * DAY
    new = []
    for number in range(5):
        member, _, _, _, plant = make_tracker_site(label=f"new-{number}", first_day=first)
        seed_meter_days(plant, member, first, TODAY - DAY, share=share_of_light)
        new.append(plant)
    _dispatch_method(queued, monkeypatch)
    waiting = {_refresh_jobs(plant)[0].pk for plant in new}
    dawn = CentreRunKey(Source.MET_OFFICE, datetime.combine(TODAY, time(6), UTC))
    light = light_for_today(SITE, dawn, 0.15)
    light.published_at = light.read_at = at(time(14, 58))
    light.save()
    _dispatch_method(at(time(15)), monkeypatch)
    renewal = _refresh_jobs(running)[1].pk

    for clock, last in ((time(15), True), (time(19, 59), True), (time(20), False)):
        ranks = {pk: rank for rank, _, pk in waiting_turns(at(clock))}
        assert ranks.keys() == waiting | {renewal}
        assert all((ranks[renewal] < ranks[pk]) is last for pk in waiting)
    monkeypatch.setattr(timezone, "now", lambda: at(time(15)))
    deliver_in_turn(0)
    assert MethodSlotJob.objects.get(pk=renewal).status == SlotStatus.SUCCEEDED

    # With its first forecast a plant is one of those that run.
    begun = new.pop()
    assert deliver_method_issue(_refresh_jobs(begun)[0].pk)
    _keep_at(cloud_run(AFTER), at=at(time(15, 5)), share=0.3)
    _dispatch_method(at(time(15, 7)), monkeypatch)
    ranks = {pk: rank for rank, _, pk in waiting_turns(at(time(15, 7)))}
    ahead = {ranks.pop(_refresh_jobs(plant)[-1].pk) for plant in (running, begun)}
    assert len(ahead) == 1
    assert max(ahead) < min(ranks.values())


def test_a_plant_whose_first_morning_failed_has_its_forecast_from_a_round(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings)
    # Simulate a first morning that failed: the plant never had a forecast.
    MethodIssue.objects.filter(plant=plant).delete()
    MethodSlotJob.objects.filter(plant=plant, slot_at=REFERENCE).update(
        status=SlotStatus.FAILED, last_error="attempts_exhausted", finished_at=PROTECTION_END
    )
    _dispatch_method(BID_TIME, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    (row,) = _day_issues(plant, TOMORROW)
    assert row.reference_at == job.slot_at


def test_failed_morning_opens_no_refresh(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings)
    # Simulate a morning that failed: the plant shows what the morning before gave it.
    shown = list(MethodIssue.objects.filter(plant=plant, reference_at=REFERENCE))
    MethodIssue.objects.filter(plant=plant, reference_at=REFERENCE).delete()
    for row in shown:
        row.pk = None
        row.reference_at = row.slot_at = REFERENCE - DAY
    MethodIssue.objects.bulk_create(shown)
    AuditEvent.objects.filter(region=plant.region).update(created_at=plant.region.approved_at)
    MethodSlotJob.objects.filter(plant=plant, slot_at=REFERENCE).update(
        status=SlotStatus.FAILED, last_error="attempts_exhausted", finished_at=PROTECTION_END
    )
    _keep_at(bid_run(TOMORROW), at=BID_TIME, share=0.15)
    _dispatch_method(BID_TIME + 2 * MINUTE, monkeypatch)
    assert _refresh_jobs(plant) == []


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

    assert _claim_state(min(outage_ids), ForecastUpdateLane.FORWARD)
    check_at += LEASE + SECOND
    monkeypatch.setattr(timezone, "now", lambda: check_at)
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

    deliver_in_turn(0)
    assert MethodIssueVersion.objects.filter(issue=morning_row).exists()


def _regular_mail(
    owner: User,
    plant: Plant,
    monkeypatch: pytest.MonkeyPatch,
    updates: ForecastUpdates,
    reference: datetime = REFERENCE,
) -> ReminderSchedule:
    monkeypatch.setattr(timezone, "now", lambda: reference)
    schedule = confirmed_save(
        owner,
        plant.region.tenant_id,
        plant.region_id,
        enabled=True,
        recipients=["trader@example.com"],
        hide_recipients=True,
        send_time=time(9, 0),
        language="en",
        updates=updates,
        now=reference,
    )
    nine_am = datetime.combine(reference.date(), time(6, 0), UTC)
    monkeypatch.setattr(timezone, "now", lambda: nine_am)
    enqueue_due(nine_am)
    regular = NotificationDelivery.objects.get(schedule=schedule, gate="")
    assert process_notification(regular.pk, nine_am)
    mail.outbox.clear()
    return schedule


@pytest.mark.parametrize("meter", [False, True])
def test_early_weather_or_meter_mails_at_1210(
    meter: bool, monkeypatch: pytest.MonkeyPatch, settings: LazySettings, local_mail: None
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings, with_met_office_morning=False)
    schedule = _regular_mail(owner, plant, monkeypatch, ForecastUpdates.PLAN)
    if meter:
        monkeypatch.setattr(timezone, "now", lambda: MET_OFFICE_LATE)
        start = local_day_bounds(TODAY - 31 * DAY, plant.region.timezone)[0]
        old = ProductionObservation.objects.filter(
            plant=plant, starts_at__gte=start, is_current=True
        )
        changes = list(old)
        old.update(is_current=False)
        for obs in changes:
            obs.supersedes_id = obs.pk
            obs.pk = None
            obs.energy_mwh /= 4
        ProductionObservation.objects.bulk_create(changes)
    else:
        _keep_at(morning_run(TOMORROW), at=MET_OFFICE_LATE, share=0.05)
    _dispatch_method(PROTECTION_END, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)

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


def test_all_day_mail_waits_for_bid(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, local_mail: None
) -> None:
    owner, plant = _setup_morning(
        monkeypatch, settings, with_met_office_morning=False, late_today=True
    )
    schedule = _regular_mail(owner, plant, monkeypatch, ForecastUpdates.DAY)
    # Even a material change on both days must leave the sale gate open.
    _keep_at(morning_run(TODAY), morning_run(TOMORROW), at=MET_OFFICE_LATE, share=0.05)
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


def test_api_reports_weather_arrival_and_refresh_state(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, caplog: pytest.LogCaptureFixture
) -> None:
    owner, plant = _setup_morning(
        monkeypatch, settings, with_met_office_morning=False, last_read=TODAY - 2 * DAY
    )
    client = Client()
    client.force_login(owner)
    url = (
        f"/api/tenants/{plant.region.tenant_id}/regions/{plant.region_id}"
        f"/plants/{plant.pk}/forecast/"
    )

    monkeypatch.setattr(timezone, "now", lambda: PROTECTION_END)
    before = client.get(url, {"date": TOMORROW.isoformat()}).json()
    assert before["issue"]["weather_arrived_at"] is not None
    assert before["refresh_state"] == "none"

    # Late Met Office opens a pending refresh: calculating for tomorrow, none for today.
    _keep_at(morning_run(TOMORROW), at=MET_OFFICE_LATE, share=0.15)
    _dispatch_method(PROTECTION_END, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert client.get(url, {"date": TOMORROW.isoformat()}).json()["refresh_state"] == "calculating"
    assert client.get(url, {"date": TODAY.isoformat()}).json()["refresh_state"] == "none"

    with locked(CentreRun._meta.db_table):
        assert client.get(url, {"date": TOMORROW.isoformat()}).json() == before

    # Once done, refresh_state returns to "none" and weather_arrived_at reflects the newer run.
    deliver_method_issue(job.pk)
    after = client.get(url, {"date": TOMORROW.isoformat()}).json()
    assert after["refresh_state"] == "none"
    assert datetime.fromisoformat(after["issue"]["weather_arrived_at"]) == MET_OFFICE_LATE

    _keep_at(bid_run(TOMORROW), at=BID_TIME, share=0.15)
    failed_ready = BID_TIME + timedelta(seconds=90)
    _dispatch_method(failed_ready, monkeypatch)
    failed_job = _refresh_jobs(plant)[-1]
    start, _ = local_day_bounds(TODAY, plant.region.timezone)
    incident = save_incident(
        WorkspaceMember(owner),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        kind="inverter",
        title="Capacity reduced",
        notes="",
        starts_at=start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=50.0,
    )
    revision = incident.revisions.get()
    original = revision.snapshot
    stored_again(revision, snapshot=original | {"notes": None})
    for attempt in range(1, 6):
        attempt_at = failed_job.available_at
        monkeypatch.setattr(timezone, "now", lambda at=attempt_at: at)
        assert deliver_method_issue(failed_job.pk)
        failed_job.refresh_from_db()
        assert failed_job.attempts == attempt
        assert failed_job.last_error == "method_error"
    assert failed_job.status == SlotStatus.FAILED
    assert "refresh_method_inputs_failed" in caplog.text
    stored_again(revision, snapshot=original)
    failed_payload = client.get(url, {"date": TOMORROW.isoformat()}).json()
    assert failed_payload["refresh_state"] == "failed"
    assert failed_payload["issue"] == after["issue"]

    seed_meter_days(plant, owner, TODAY - DAY, TODAY - DAY, share=share_of_light)
    gathering = client.get(url, {"date": TOMORROW.isoformat()}).json()
    assert gathering["refresh_state"] == "none"
    assert gathering["issue"] == after["issue"]


def _other_worker(at: datetime, plant: Plant) -> None:
    try:
        scheduler._schedule_refreshes(at)
        assert deliver_method_issue(_refresh_jobs(plant)[0].pk)
    finally:
        connections.close_all()


@pytest.mark.parametrize("meter", [True, False])
def test_late_commit_reaches_tomorrow(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, meter: bool
) -> None:
    owner, plant = _setup_morning(
        monkeypatch, settings, with_met_office_morning=False, last_read=TODAY - 2 * DAY
    )
    at = BID_TIME
    _keep_at(morning_run(TOMORROW), at=at)
    link = meter_source(plant, owner)
    monkeypatch.setattr(timezone, "now", lambda: at + 2 * MINUTE)
    with ThreadPoolExecutor(1) as pool, transaction.atomic():
        if meter:
            assert plant.current_configuration
            job = job_for(
                link, plant.current_configuration, "settlement_injection", TODAY - DAY, at
            )
            snap = snapshot_of(job, TODAY - DAY, at + MINUTE)
        else:
            _keep_at(bid_run(TOMORROW), at=at - SECOND)
        pool.submit(_other_worker, timezone.now(), plant).result(timeout=60)
    # The weather commit also crosses a backward clock step.
    next_tick = at + 4 * MINUTE if meter else at + 100 * SECOND
    _dispatch_method(next_tick, monkeypatch)
    assert len(_refresh_jobs(plant)) == 2
    assert deliver_method_issue(_refresh_jobs(plant)[-1].pk)
    row = _day_issues(plant, TOMORROW)[-1]
    if meter:
        assert snap.pk in row.inputs["meter_snapshot_ids"]
    else:
        assert (
            row.inputs["centre_runs"]["target"]["weathernext"]["starts_at"]
            == bid_run(TOMORROW).starts_at.isoformat()
        )


def test_meter_correction_after_outage(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, p = _setup_morning(monkeypatch, settings)
    monkeypatch.setattr(timezone, "now", lambda: UPLOAD_1000)
    start, end = local_day_bounds(TODAY, p.region.timezone)
    save_incident(
        WorkspaceMember(owner),
        p.region.tenant_id,
        p.region_id,
        p.pk,
        kind="inverter",
        title="Failure",
        notes="",
        starts_at=start,
        ends_at=end,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=95.0,
    )
    reconcile_forecast_updates(UPLOAD_1000)
    for state in ForecastUpdateState.objects.filter(plant=p, lane=ForecastUpdateLane.FORWARD):
        deliver_forecast_update(state.pk, lane=ForecastUpdateLane.FORWARD)
    before = _day_issues(p, TOMORROW)[-1]
    assert before.versions.exists()
    monkeypatch.setattr(timezone, "now", lambda: BID_TIME)
    obs = ProductionObservation.objects.filter(plant=p, is_current=True, energy_mwh__gt=20).latest(
        "starts_at"
    )
    ProductionObservation.objects.filter(pk=obs.pk).update(is_current=False)
    obs.supersedes_id = obs.pk
    obs.pk = None
    obs.energy_mwh /= 2
    obs.save()
    _dispatch_method(BID_TIME + 2 * MINUTE, monkeypatch)
    assert deliver_method_issue(_refresh_jobs(p)[0].pk)
    assert _day_issues(p, TOMORROW)[-1].inputs["meter_sha256"] != before.inputs["meter_sha256"]


def test_last_bid_start_skips_gather(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, p = _setup_morning(monkeypatch, settings)
    at = CLOSING_QUIET_START - 6 * MINUTE
    _keep_at(bid_run(TOMORROW), at=at - 10 * SECOND)
    _dispatch_method(at, monkeypatch)
    assert len(_refresh_jobs(p)) == 1


def test_missing_point_is_not_pinned_with_another_run(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, p = _setup_morning(monkeypatch, settings, with_met_office_morning=False)
    _keep_at(bid_run(TOMORROW), site=Site(40, 36, 1000), at=BID_TIME)
    _keep_at(morning_run(TOMORROW), at=BID_TIME)
    _dispatch_method(BID_TIME + 2 * MINUTE, monkeypatch)
    assert deliver_method_issue(_refresh_jobs(p)[0].pk)
    assert (
        _day_issues(p, TOMORROW)[-1].inputs["centre_runs"]["target"]["weathernext"]["starts_at"]
        == weathernext_runs(TOMORROW)[0].starts_at.isoformat()
    )


def test_late_centre_run_cannot_replace_the_morning_without_hosted_weather(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings)
    (morning,) = _day_issues(plant, TOMORROW)
    candidate_hours = {
        cycle
        for day in (TODAY, TOMORROW, AFTER)
        for member in Member
        for cycle in target_candidates(member, REFERENCE, day).ordered
    }
    HostedRunWithdrawal.objects.bulk_create(
        [
            HostedRunWithdrawal(
                run=run,
                actor=owner,
                withdrawn_at=UPLOAD_1000,
                reason="corrupt",
                replacement_state=WithdrawalReplacementState.REPAIR_QUEUED,
            )
            for run in HostedRun.objects.filter(kind="single_run", first_hour__in=candidate_hours)
        ]
    )
    _keep_at(bid_run(TOMORROW), at=BID_TIME)
    _dispatch_method(BID_TIME - SECOND, monkeypatch)
    assert not _refresh_jobs(plant)

    _dispatch_method(BID_TIME + 2 * MINUTE, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert (job.status, job.last_error) == (SlotStatus.NO_NEW_RUN, "too_few_members")
    assert _day_issues(plant, TOMORROW) == [morning]


def test_scan_isolates_damage_and_skips_solar_work(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, p = _setup_morning(monkeypatch, settings)

    daylight_starts.cache_clear()
    with patch(
        "pyracast.forecast_method.weather_selection.daylight_hours", side_effect=AssertionError
    ):
        with CaptureQueriesContext(connection) as queries:
            scheduler._schedule_refreshes(BID_TIME)
        assert len(queries) <= 9
    row = _day_issues(p, TOMORROW)[0]
    row.inputs["centre_runs"]["target"]["weathernext"]["starts_at"] = "broken"
    row.pk = None
    row.slot_at += SECOND
    row.save()
    _keep_at(bid_run(TOMORROW), cloud_run(AFTER), at=BID_TIME)
    with CaptureQueriesContext(connection) as opening:
        scheduler._schedule_refreshes(BID_TIME + 2 * MINUTE)
    assert len(opening) <= 14
    assert len(_refresh_jobs(p)) == 1


def test_overlapping_scans_open_one_refresh(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:

    _, p = _setup_morning(monkeypatch, settings, with_met_office_morning=False)
    _keep_at(morning_run(TOMORROW), at=UPLOAD_1000)
    scanned, release = Event(), Event()

    def pause(morning: datetime, now: datetime, **kwargs: object) -> object:
        result = due_refreshes(morning, now, **kwargs)  # type: ignore[arg-type]
        if now == BID_TIME:
            scanned.set()
            assert release.wait(15)
        return result

    def slow() -> None:
        try:
            scheduler._schedule_refreshes(BID_TIME)
        finally:
            connections.close_all()

    with patch.object(scheduler, "due_refreshes", side_effect=pause), ThreadPoolExecutor(1) as pool:
        future = pool.submit(slow)
        assert scanned.wait(15)
        _keep_at(bid_run(TOMORROW), at=BID_TIME)
        scheduler._schedule_refreshes(BID_TIME + 2 * MINUTE)
        release.set()
        future.result()
    assert len(_refresh_jobs(p)) == 1


def test_reclaimed_refresh_keeps_the_replacement_workers_result(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings)
    _keep_at(bid_run(TOMORROW), at=BID_TIME)
    _dispatch_method(BID_TIME + 2 * MINUTE, monkeypatch)
    (job,) = _refresh_jobs(plant)
    planned, resume = Event(), Event()

    def pause(morning: datetime, now: datetime, ids: list[int]) -> dict[int, RefreshPlan]:
        result = refresh_plans(morning, now, ids)
        if now == job.slot_at:
            planned.set()
            assert resume.wait(20)
        return result

    def slow() -> bool:
        try:
            return deliver_method_issue(job.pk)
        finally:
            connections.close_all()

    with (
        patch.object(method_runtime, "refresh_plans", side_effect=pause),
        ThreadPoolExecutor(1) as pool,
    ):
        future = pool.submit(slow)
        try:
            assert planned.wait(20)
            _keep_at(cloud_run(AFTER), at=job.slot_at + SECOND)
            reclaimed_at = job.slot_at + LEASE + SECOND
            monkeypatch.setattr(timezone, "now", lambda: reclaimed_at)
            assert deliver_method_issue(job.pk)
            job.refresh_from_db()
            assert job.status == SlotStatus.SUCCEEDED
            published = _day_issues(plant, TOMORROW), _day_issues(plant, AFTER)
            assert len(published[0]) == len(published[1]) == 2
            record = job.check_retry
            assert record is not None
            assert record["started_at"] == reclaimed_at.isoformat()
        finally:
            resume.set()
        assert future.result(timeout=20)
    job.refresh_from_db()
    assert job.check_retry == record
    assert (_day_issues(plant, TOMORROW), _day_issues(plant, AFTER)) == published


@pytest.mark.parametrize("change", ["newer", "damaged", "removed"])
def test_commit_rechecks_shown_weather(
    change: str, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:

    _, p = _setup_morning(monkeypatch, settings, with_met_office_morning=False)
    _keep_at(morning_run(TOMORROW), at=UPLOAD_1000)
    _dispatch_method(BID_TIME, monkeypatch)
    job = _refresh_jobs(p)[0]
    compute = method_runtime._compute_refresh

    def publish() -> None:
        try:
            row = deepcopy(_day_issues(p, TOMORROW)[-1])
            if change == "removed":
                row.delete()
                return
            run = _keep_at(bid_run(TOMORROW), at=BID_TIME)[0]
            row.inputs["centre_runs"]["target"]["weathernext"].update(
                id=run.pk, starts_at="damaged" if change == "damaged" else run.starts_at.isoformat()
            )
            row.pk = None
            row.reference_at = PROTECTION_END
            row.slot_at = row.issued_at = BID_TIME - SECOND
            row.save()
        finally:
            connections.close_all()

    def race(*args: object, **kwargs: object) -> object:
        result = compute(*args, **kwargs)  # type: ignore[arg-type]
        with ThreadPoolExecutor(1) as pool:
            pool.submit(publish).result(timeout=10)
        return result

    with patch.object(method_runtime, "_compute_refresh", side_effect=race):
        assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert job.status == SlotStatus.NO_NEW_RUN
    if change == "removed":
        assert job.last_error == "no_morning_forecast"
        assert not _day_issues(p, TOMORROW)
    else:
        assert job.last_error == ("no_new_run" if change == "damaged" else "older_weather")
        assert [row.reference_at for row in _day_issues(p, TOMORROW)] == [REFERENCE, PROTECTION_END]


def test_refresh_retries_when_meter_readings_commit_after_calculation(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    from tests.support.concurrency import committed_elsewhere

    owner, plant = _setup_morning(
        monkeypatch, settings, with_met_office_morning=False, last_read=TODAY - 2 * DAY
    )
    (morning,) = _day_issues(plant, TOMORROW)
    _keep_at(morning_run(TOMORROW), at=UPLOAD_1000)
    _dispatch_method(BID_TIME, monkeypatch)
    (job,) = _refresh_jobs(plant)
    compute = method_runtime._compute_refresh

    def late_reading(*args: object, **kwargs: object) -> method_runtime.RefreshResult:
        result = compute(*args, **kwargs)  # type: ignore[arg-type]
        with monkeypatch.context() as clock:
            clock.setattr(timezone, "now", lambda: BID_TIME - 2 * MINUTE)
            committed_elsewhere(
                lambda: seed_meter_days(
                    plant, owner, TODAY - DAY, TODAY - DAY, share=share_of_light
                )
            )
        return result

    with patch.object(method_runtime, "_compute_refresh", side_effect=late_reading):
        assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert (job.status, job.last_error) == (SlotStatus.RETRY, "method_error")
    assert _day_issues(plant, TOMORROW) == [morning]

    monkeypatch.setattr(timezone, "now", lambda: job.available_at)
    assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert job.status == SlotStatus.SUCCEEDED
    _, refreshed = _day_issues(plant, TOMORROW)
    assert refreshed.inputs["meter_sha256"] != morning.inputs["meter_sha256"]
    assert (
        refreshed.diagnostics["method"]["meter_days"]
        == morning.diagnostics["method"]["meter_days"] + 1
    )


def test_a_published_round_keeps_its_time_when_another_day_of_the_job_fails(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings)
    _keep_at(bid_run(TOMORROW), at=BID_TIME)
    _keep_at(cloud_run(AFTER), at=BID_TIME)
    _dispatch_method(BID_TIME + 2 * MINUTE, monkeypatch)
    (job,) = _refresh_jobs(plant)
    calculated, published = job.slot_at + SECOND, job.slot_at + MINUTE
    monkeypatch.setattr(timezone, "now", lambda: calculated)
    compute = method_runtime._compute_refresh

    def first_day_only(*args: object, **kwargs: object) -> method_runtime.RefreshResult:
        if _day_issues(plant, TOMORROW)[-1].reference_at == job.slot_at:
            raise method_runtime.ComputationError
        result = compute(*args, **kwargs)  # type: ignore[arg-type]
        monkeypatch.setattr(timezone, "now", lambda: published)
        return result

    with patch.object(method_runtime, "_compute_refresh", side_effect=first_day_only):
        assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert job.status == SlotStatus.RETRY
    newest = _day_issues(plant, TOMORROW)[-1]
    assert (newest.reference_at, newest.issued_at) == (job.slot_at, published)

    def standing(now: datetime) -> KgupDay:
        return kgup_forecast_days(plant, TOMORROW, TOMORROW, now)[TOMORROW]

    before = standing(published - datetime.resolution)
    assert before.selected
    assert before.selected.forecast_id != newest.pk
    after = standing(published)
    assert after.selected
    assert after.selected.forecast_id == newest.pk
    assert after.available_at == published


def test_damaged_point_stays_closed_after_meter_publication(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings, last_read=TODAY - 2 * DAY)
    monkeypatch.setattr(timezone, "now", lambda: BID_TIME)
    seed_meter_days(plant, owner, TODAY - DAY, TODAY - DAY, share=share_of_light)
    (point,) = _keep_at(bid_run(TOMORROW), at=BID_TIME)
    CentreRun.objects.filter(pk=point.pk).update(content=b"damaged")
    _dispatch_method(BID_TIME + 2 * MINUTE, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    before, after = _day_issues(plant, TOMORROW)
    assert after.inputs["meter_sha256"] != before.inputs["meter_sha256"]
    _dispatch_method(BID_TIME + 4 * MINUTE, monkeypatch)
    assert _refresh_jobs(plant) == [job]


@pytest.mark.parametrize("whole_day", [False, True])
def test_withdrawing_published_meter_readings_refreshes_once(
    whole_day: bool, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings, last_read=TODAY - 2 * DAY)
    assert plant.current_configuration
    monkeypatch.setattr(timezone, "now", lambda: UPLOAD_1000)
    job = job_for(
        meter_source(plant, owner),
        plant.current_configuration,
        "realtime_generation",
        TODAY - DAY,
        UPLOAD_1000,
    )
    bind_projection(job)
    assert run_admitted_epias_job(job.pk, fetch=day_data, now=UPLOAD_1000)
    _dispatch_method(UPLOAD_1000 + 3 * MINUTE, monkeypatch)
    assert deliver_method_issue(_refresh_jobs(plant)[0].pk)
    edition = MeterEdition.objects.get()
    before = _day_issues(plant, TOMORROW)[-1]
    notice = withdraw_meter_edition(
        User.objects.get(is_superuser=True).pk,
        edition_id=edition.pk,
        expected_content_sha256=edition.content_sha256,
        starts_at=edition.period_start if whole_day else edition.period_start + 12 * HOUR,
        ends_at=edition.period_end if whole_day else edition.period_start + 13 * HOUR,
        notice_reference="partial",
        notice_sha256="1" * 64,
        reason="invalid hour",
        now=BID_TIME,
    )
    _dispatch_method(BID_TIME if whole_day else BID_TIME + 2 * MINUTE, monkeypatch)
    _, refresh = _refresh_jobs(plant)
    assert deliver_method_issue(refresh.pk)
    after = _day_issues(plant, TOMORROW)[-1]
    assert after.inputs["meter_withdrawal_ids"] == [notice.pk]
    assert before.inputs["meter_sha256"] != after.inputs["meter_sha256"]
    assert ((TODAY - DAY).isoformat() not in after.inputs["meter_state"]) == whole_day
    _dispatch_method(BID_TIME + 5 * MINUTE, monkeypatch)
    assert len(_refresh_jobs(plant)) == 2


def test_ranking_open_refreshes_skips_meter_history_until_the_bid_run_arrives(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings, with_met_office_morning=False)
    _keep_at(morning_run(TOMORROW), at=UPLOAD_1000)
    _dispatch_method(BID_TIME, monkeypatch)
    (job,) = _refresh_jobs(plant)
    with CaptureQueriesContext(connection) as queries:
        turns = waiting_turns(BID_TIME)
    assert turns[0][2] == job.pk
    assert not any(ProductionObservation._meta.db_table in q["sql"] for q in queries)


def test_bid_turns_put_plants_filing_a_plan_first(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, other = _setup_morning(monkeypatch, settings)
    regime = PlantRegime.objects.create(
        plant=other, revision=1, actor=owner, origin="workspace", recorded_at=REFERENCE
    )
    PlantRegimeRow.objects.create(
        plant=other,
        regime=regime,
        first_day=TODAY,
        entry=1,
        licence_kind="unlicensed",
        grid_level="distribution",
        seller="incumbent_supplier",
    )
    first = TODAY - RECORD_DAYS * DAY
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    filer, _, _, _, plant = make_tracker_site(label="seller", first_day=first)
    seed_meter_days(plant, filer, first, TODAY - DAY, share=share_of_light)
    run_morning_schedule(plant, monkeypatch)
    _keep_at(bid_run(TOMORROW), at=BID_TIME)
    now = BID_TIME + 2 * MINUTE
    _dispatch_method(now, monkeypatch)
    a, b = _refresh_jobs(plant)[0], _refresh_jobs(other)[0]
    assert scheduler.pending_method_job_ids(now)[:2] == [a.pk, b.pk]
    turns = waiting_turns(now)
    assert turns[0][2] == a.pk
    assert turns[0][0] < turns[1][0]
    # After the sale the plan is the next thing to file, and after 15:30 nothing is.
    for clock, ahead in ((time(12, 45), True), (time(15, 29), True), (time(15, 30), False)):
        turns = waiting_turns(datetime.combine(TODAY, clock, MARKET_ZONE))
        ranks = {pk: rank for rank, _, pk in turns}
        assert (ranks[a.pk] < ranks[b.pk]) is ahead


def test_past_day_needs_no_refresh_reads() -> None:
    with CaptureQueriesContext(connection) as queries:
        assert day_refresh_state(Plant(pk=1), TODAY - DAY, REFERENCE, BID_TIME) == "none"
    assert not queries.captured_queries


def _lose_the_correction_of(day: date) -> list[CentreRun]:
    """What takes the ensemble and the Met Office from the day; returned to be kept again."""
    runs = CentreRun.objects.filter(
        day=day, source__in=[ensemble_run(day).source, morning_run(day).source]
    )
    lost = list(runs)
    runs.delete()
    return lost


def _take_a_little_out(
    owner: User, plant: Plant, monkeypatch: pytest.MonkeyPatch, *, available_dc_mw: float = 95.0
) -> None:
    start, _ = local_day_bounds(TODAY, plant.region.timezone)
    monkeypatch.setattr(timezone, "now", lambda: BID_TIME)
    save_incident(
        WorkspaceMember(owner),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        kind="inverter",
        title="One inverter",
        notes="",
        starts_at=start,
        ends_at=None,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=available_dc_mw,
    )
    reconcile_forecast_updates(BID_TIME)
    for state in ForecastUpdateState.objects.filter(plant=plant, lane=ForecastUpdateLane.FORWARD):
        deliver_forecast_update(state.pk, lane=ForecastUpdateLane.FORWARD)


def test_a_refresh_without_the_correction_is_not_shown_after_an_outage(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings)
    _take_a_little_out(owner, plant, monkeypatch)
    _lose_the_correction_of(TOMORROW)
    _keep_at(bid_run(TOMORROW), at=BID_TIME)
    _dispatch_method(BID_TIME + 2 * MINUTE, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert (job.status, job.last_error) == (SlotStatus.NO_NEW_RUN, "knows_less")
    (row,) = _day_issues(plant, TOMORROW)
    assert row.versions.get().inputs["calculation"]["corrected"]
    _dispatch_method(BID_TIME + 4 * MINUTE, monkeypatch)
    assert _refresh_jobs(plant) == [job]


def test_a_corrected_meter_history_is_shown_even_without_the_correction(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings)
    _lose_the_correction_of(TOMORROW)
    monkeypatch.setattr(timezone, "now", lambda: UPLOAD_1000)
    reading = ProductionObservation.objects.filter(
        plant=plant, is_current=True, energy_mwh__gt=20
    ).latest("starts_at")
    ProductionObservation.objects.filter(pk=reading.pk).update(is_current=False)
    reading.supersedes_id, reading.pk = reading.pk, None
    reading.energy_mwh /= 2
    reading.save()
    _dispatch_method(UPLOAD_1000 + 2 * MINUTE, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    before, after = _day_issues(plant, TOMORROW)
    assert before.inputs["calculation"]["corrected"]
    assert not after.inputs["calculation"]["corrected"]


def test_a_renewal_is_measured_against_the_version_that_the_plant_sees(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings)
    ensemble = ensemble_run(TOMORROW).source
    CentreRun.objects.filter(day=TOMORROW, source=ensemble).delete()
    _take_a_little_out(owner, plant, monkeypatch)
    (row,) = _day_issues(plant, TOMORROW)
    assert row.inputs["calculation"]["corrected"]
    assert not row.versions.get().inputs["calculation"]["corrected"]

    # Without the ensemble still: against the issue a loss, against the version a gain.
    _keep_at(bid_run(TOMORROW), at=BID_TIME)
    _dispatch_method(BID_TIME + 2 * MINUTE, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    _, renewed = _day_issues(plant, TOMORROW)
    assert renewed.inputs["calculation"]["corrected"]


def test_withheld_weather_is_not_a_missing_point(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings, last_read=TODAY - 50 * DAY)
    _keep_at(bid_run(TOMORROW), at=BID_TIME)
    _dispatch_method(BID_TIME + 2 * MINUTE, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert (job.status, job.last_error) == (SlotStatus.NO_NEW_RUN, "not_newer")


def _market_plant(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> tuple[User, Plant]:
    """Thirty days of record, of which the days of `GAPS` are not entered."""
    _setup_morning(monkeypatch, settings)
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    first = TODAY - 30 * DAY
    owner, _, _, _, plant = make_tracker_site(label="market", first_day=first)
    for age in range(1, 31):
        if age not in GAPS:
            seed_meter_days(
                plant, owner, TODAY - age * DAY, TODAY - age * DAY, share=share_of_light
            )
    return owner, plant


GAPS = (7, 8, 20)


def _market_reading(plant: Plant, source: EpiasConnection, day: date, at: datetime) -> None:
    assert plant.current_configuration
    job = job_for(source, plant.current_configuration, "realtime_generation", day, at)
    bind_projection(job)
    assert run_admitted_epias_job(job.pk, fetch=day_data, now=at)


def _meters_used(plant: Plant) -> set[str]:
    return {row.inputs["meter_sha256"] for row in _day_issues(plant, TOMORROW)}


def test_a_market_reading_older_than_a_week_waits_for_the_next_weather(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _market_plant(monkeypatch, settings)
    source = meter_source(plant, owner)
    run_morning_schedule(plant, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: UPLOAD_1000)
    _market_reading(plant, source, TODAY - 8 * DAY, UPLOAD_1000)
    _dispatch_method(UPLOAD_1000 + 3 * MINUTE, monkeypatch)
    assert not _refresh_jobs(plant)

    _keep_at(bid_run(TOMORROW), at=BID_TIME)
    _dispatch_method(BID_TIME + 2 * MINUTE, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    assert len(_meters_used(plant)) == 2


@pytest.mark.parametrize("offset", [None, 0, 1, 2])
def test_only_a_changed_clock_exclusion_can_renew_on_an_old_market_arrival(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, offset: int | None
) -> None:
    from tests.support.plant_operations import replace_capacity_rows
    from tests.support.provisional_measurements import acquisition

    owner, plant = _market_plant(monkeypatch, settings)
    (row,) = capacity_rows(capacity_of(plant))
    solar = replace(
        row,
        storage=replace(row.storage, present=False),
        other_generation=replace(row.other_generation, present=False),
    )
    replace_capacity_rows(plant, (solar,))
    source = meter_source(plant, owner)
    configuration = plant.current_configuration
    assert configuration is not None
    feed = configuration, source
    settled: list[str | None] = [*["0"] * 9, "2", "5", "8", "9", "8", "5", "2", *["0"] * 8]
    shift = offset or 0
    rt = settled[shift:] + ["0"] * shift
    old = TODAY - 8 * DAY
    if offset is not None:
        for age in range(11, 18):
            day = TODAY - age * DAY
            acquisition(feed, day=day, values=rt)
            if age != 11 or offset == 0:
                acquisition(feed, "settlement_injection", day=day, values=settled)
        if offset:
            acquisition(feed, day=old, values=rt)
    run_morning_schedule(plant, monkeypatch)
    (morning,) = _day_issues(plant, TOMORROW)
    assert "provisional_clock" not in morning.inputs

    monkeypatch.setattr(timezone, "now", lambda: UPLOAD_1000)
    if not offset:
        _market_reading(plant, source, old, UPLOAD_1000)
    else:
        acquisition(
            feed,
            "settlement_injection",
            day=TODAY - 11 * DAY,
            values=settled,
            available_at=UPLOAD_1000,
            collected_at=UPLOAD_1000,
        )
    _dispatch_method(UPLOAD_1000 + 3 * MINUTE, monkeypatch)
    jobs = _refresh_jobs(plant)
    if offset is None:
        assert not jobs
    else:
        (job,) = jobs
        assert deliver_method_issue(job.pk)
        job.refresh_from_db()
        if offset:
            assert job.status == SlotStatus.SUCCEEDED
            _, renewed = _day_issues(plant, TOMORROW)
            assert renewed.inputs["provisional_clock"]["since"] == old.isoformat()
            assert renewed.inputs["meter_sha256"] != morning.inputs["meter_sha256"]
        else:
            assert job.status == SlotStatus.NO_NEW_RUN
            assert _day_issues(plant, TOMORROW) == [morning]
    _dispatch_method(UPLOAD_1000 + 10 * MINUTE, monkeypatch)
    assert _refresh_jobs(plant) == jobs


def test_an_old_market_reading_is_in_the_next_morning(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _market_plant(monkeypatch, settings)
    source = meter_source(plant, owner)
    run_morning_schedule(plant, monkeypatch)
    before = _day_issues(plant, AFTER)[-1]
    monkeypatch.setattr(timezone, "now", lambda: UPLOAD_1000)
    _market_reading(plant, source, TODAY - 20 * DAY, UPLOAD_1000)

    run_morning_schedule(plant, monkeypatch, reference=REFERENCE + DAY)

    after = _day_issues(plant, AFTER)[-1]
    assert after.reference_at == REFERENCE + DAY
    assert (
        after.diagnostics["method"]["meter_days"] == before.diagnostics["method"]["meter_days"] + 1
    )


def test_a_market_reading_of_the_last_week_counts_at_once(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _market_plant(monkeypatch, settings)
    source = meter_source(plant, owner)
    run_morning_schedule(plant, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: UPLOAD_1000)
    _market_reading(plant, source, TODAY - 7 * DAY, UPLOAD_1000)
    _dispatch_method(UPLOAD_1000 + 3 * MINUTE, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    assert len(_meters_used(plant)) == 2


@pytest.mark.parametrize(("starts", "read"), [(30, True), (3, False)])
def test_a_reading_of_last_week_before_the_history_starts_is_left_out(
    starts: int, read: bool, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _market_plant(monkeypatch, settings)
    day = TODAY - 7 * DAY
    _market_reading(plant, meter_source(plant, owner), day, REFERENCE - HOUR)
    # A plant with a longer history widens the question that is asked for all of them.
    other = plant.pk + 1
    history = {plant.pk: TODAY - starts * DAY, other: TODAY - 30 * DAY}
    basis = dict.fromkeys(history, "net_export")
    state = meter_states(history, TODAY, REFERENCE, basis)[plant.pk]
    assert (day.isoformat() in state.values) == read


@pytest.mark.parametrize("act", ["entered", "corrected", "withdrawn", "meter", "capacity"])
def test_what_a_person_does_to_an_old_day_counts_at_once(
    act: str, monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _market_plant(monkeypatch, settings)
    source, old = meter_source(plant, owner), TODAY - 20 * DAY
    if act in ("withdrawn", "meter"):
        _market_reading(plant, source, old, REFERENCE - HOUR)
    run_morning_schedule(plant, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: UPLOAD_1000)
    if act == "entered":
        seed_meter_days(plant, owner, old, old, share=share_of_light)
    elif act == "corrected":
        noon = local_day_bounds(old - DAY, plant.region.timezone)[0] + 12 * HOUR
        reading = ProductionObservation.objects.get(plant=plant, starts_at=noon)
        ProductionObservation.objects.filter(pk=reading.pk).update(is_current=False)
        reading.supersedes_id, reading.pk = reading.pk, None
        reading.energy_mwh /= 2
        reading.save()
    elif act == "withdrawn":
        edition = MeterEdition.objects.get()
        withdraw_meter_edition(
            User.objects.filter(is_superuser=True).earliest("pk").pk,
            edition_id=edition.pk,
            expected_content_sha256=edition.content_sha256,
            starts_at=edition.period_start,
            ends_at=edition.period_end,
            notice_reference="whole",
            notice_sha256="1" * 64,
            reason="invalid day",
            now=UPLOAD_1000,
        )
    elif act == "meter":
        # No reading of the last week tells that the old meter's readings are no longer the plant's.
        EpiasConnection.objects.filter(pk=source.pk).update(enabled=False)
    else:
        capacity = capacity_of(plant)
        (row,) = capacity_rows(capacity)
        save_capacity(
            WorkspaceMember(owner),
            plant.region.tenant_id,
            plant.region_id,
            plant.pk,
            capacity.revision,
            Correct(replace(row, first_day=old)),
        )

    _dispatch_method(UPLOAD_1000 + 3 * MINUTE, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    assert len(_meters_used(plant)) == 2


def test_midnight_alone_makes_no_forecast_due(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _market_plant(monkeypatch, settings)
    # Entered days, and a market reading that leaves the week at midnight.
    _market_reading(plant, meter_source(plant, owner), TODAY - 7 * DAY, REFERENCE - HOUR)
    run_morning_schedule(plant, monkeypatch)
    midnight = local_day_bounds(TOMORROW, plant.region.timezone)[0]
    next_morning = REFERENCE + DAY
    for at in (midnight - MINUTE, midnight, midnight + HOUR, next_morning - MINUTE):
        _dispatch_method(at, monkeypatch)
        assert not due_refreshes(morning_of(at), at)
        assert not MethodSlotJob.objects.filter(plant=plant).exclude(slot_at=REFERENCE).exists()

    run_morning_schedule(plant, monkeypatch, reference=next_morning)
    states = [row.inputs["meter_state"] for row in _day_issues(plant, TOMORROW)]
    assert states[0].keys() != states[1].keys()
    for minutes in (41, 60, 200):
        _dispatch_method(next_morning + minutes * MINUTE, monkeypatch)
        assert not _refresh_jobs(plant, morning=next_morning)


def test_a_kept_state_of_an_earlier_form_costs_one_calculation_and_shows_nothing_new(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _market_plant(monkeypatch, settings)
    run_morning_schedule(plant, monkeypatch)
    for day in (TODAY, TOMORROW, AFTER):
        (row,) = _day_issues(plant, day)
        stored_again(row, inputs=row.inputs | {"meter_state": {"2026-01-01": 1}})
    _dispatch_method(UPLOAD_1000, monkeypatch)
    (job,) = _refresh_jobs(plant)
    deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert (job.status, job.last_error) == (SlotStatus.NO_NEW_RUN, "not_newer")
    _dispatch_method(UPLOAD_1000 + 5 * MINUTE, monkeypatch)
    assert _refresh_jobs(plant) == [job]
    # Without a new issue there is nothing an update mail could be about.
    assert [len(_day_issues(plant, day)) for day in (TODAY, TOMORROW, AFTER)] == [1, 1, 1]


def test_an_old_outage_changes_the_shown_forecast_without_a_refresh(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings)
    monkeypatch.setattr(timezone, "now", lambda: UPLOAD_1000)
    start, end = local_day_bounds(TODAY - 100 * DAY, plant.region.timezone)
    save_incident(
        WorkspaceMember(owner),
        plant.region.tenant_id,
        plant.region_id,
        plant.pk,
        kind="inverter",
        title="Failure",
        notes="",
        starts_at=start,
        ends_at=end,
        effect="reduced_capacity",
        stations_out=[],
        available_dc_mw=5.0,
    )
    reconcile_forecast_updates(UPLOAD_1000)
    for state in ForecastUpdateState.objects.filter(plant=plant, lane=ForecastUpdateLane.FORWARD):
        deliver_forecast_update(state.pk, lane=ForecastUpdateLane.FORWARD)
    assert _day_issues(plant, TOMORROW)[-1].versions.exists()


def test_meter_before_first_capacity_day_cannot_open_a_refresh(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _setup_morning(monkeypatch, settings)
    first = TODAY - RECORD_DAYS * DAY
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    owner, _, _, _, plant = make_tracker_site(
        label="later", first_day=first, history_from=first - DAY
    )
    seed_meter_days(plant, owner, first, TODAY - DAY, share=share_of_light)
    run_morning_schedule(plant, monkeypatch)
    assert _day_issues(plant, TOMORROW)
    monkeypatch.setattr(timezone, "now", lambda: UPLOAD_1000)
    seed_meter_days(plant, owner, first - DAY, first - DAY, share=share_of_light)
    _dispatch_method(UPLOAD_1000 + 2 * MINUTE, monkeypatch)
    assert not _refresh_jobs(plant)


def test_provider_meter_before_plant_history_cannot_open_a_refresh(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _setup_morning(monkeypatch, settings)
    first = TODAY - 30 * DAY
    monkeypatch.setattr(timezone, "now", lambda: REFERENCE - HOUR)
    owner, _, _, _, plant = make_tracker_site(
        label="shorter-record", first_day=first - DAY, history_from=first
    )
    seed_meter_days(plant, owner, first, TODAY - DAY, share=share_of_light)
    source = meter_source(plant, owner)
    run_morning_schedule(plant, monkeypatch)
    (morning,) = _day_issues(plant, TOMORROW)
    monkeypatch.setattr(timezone, "now", lambda: UPLOAD_1000)
    configuration = plant.current_configuration
    assert configuration is not None
    job = job_for(source, configuration, "realtime_generation", first - DAY, UPLOAD_1000)
    bind_projection(job)
    assert run_admitted_epias_job(job.pk, fetch=day_data, now=UPLOAD_1000)
    _dispatch_method(UPLOAD_1000 + 2 * MINUTE, monkeypatch)
    assert not _refresh_jobs(plant)
    assert _day_issues(plant, TOMORROW) == [morning]


def _dawn(at: datetime, share: float = 0.2) -> CentreRun:
    row = stored_run(SITE, bid_run(TOMORROW), share)
    row.starts_at = weathernext_runs(AFTER)[0].starts_at
    row.published_at = row.first_seen_at = row.read_at = at
    row.save()
    return row


def test_night_uses_the_evenings_training_and_only_renews_the_open_day(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings)
    evening = datetime.combine(TODAY, time(19), UTC)
    _keep_at(bid_run(TOMORROW), at=evening)
    _dispatch_method(evening + 2 * MINUTE, monkeypatch)
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    morning, before = _day_issues(plant, TOMORROW)
    night = datetime.combine(TOMORROW, time(1, 20), UTC)
    dawn = _dawn(night)
    _keep_at(cloud_run(AFTER), at=night)
    assert not _dispatch_method(night + 89 * SECOND, monkeypatch)
    start = night + 90 * SECOND
    # A replacement dispatcher has only the stored arrivals and issued forecasts.
    monkeypatch.setenv("PGDATABASE", connection.settings_dict["NAME"])
    with ProcessPoolExecutor(
        max_workers=1, mp_context=get_context("spawn"), initializer=django.setup
    ) as dispatcher:
        dispatcher.submit(scheduler._schedule_refreshes, start).result(timeout=30)
    assert MethodSlotJob.objects.filter(plant=plant, slot_at=start).count() == 1
    assert _dispatch_method(start, monkeypatch) == 1
    assert deliver_method_issue(_refresh_jobs(plant)[-1].pk)
    _, _, after = _day_issues(plant, TOMORROW)
    assert after.reference_at == after.slot_at == start
    client = Client()
    client.force_login(owner)
    shown = client.get(
        f"/api/tenants/{plant.region.tenant_id}/regions/{plant.region_id}/plants/{plant.pk}/forecast/",
        {"date": TOMORROW.isoformat()},
    ).json()
    assert datetime.fromisoformat(shown["issue"]["slot_at"]) == start
    assert datetime.fromisoformat(shown["issue"]["weather_arrived_at"]) == night
    assert shown["refresh_state"] == "none"
    assert after.inputs["centre_runs"]["target"]["weathernext"]["id"] == dawn.pk
    assert after.payloads
    assert shown["result"]["energy_mwh"] == after.payloads["60"]["energy_mwh"]
    assert before.payloads
    assert after.steps == before.steps
    for interval in ("60", "15"):
        earlier = deepcopy(before.payloads[interval])
        earlier["provenance"].update(slot_at=start.isoformat(), issued_at=start.isoformat())
        assert after.payloads[interval] == earlier
    assert recorded_inputs_match(after, recorded_call(after).prepare())
    window_end = recorded_meter_window_end(
        after.reference_at, after.inputs, (TOMORROW,), plant.region.timezone
    )
    assert window_end == recorded_call(after).window.end == recorded_call(before).window.end
    yesterday, midnight = local_day_bounds(TODAY, plant.region.timezone)
    stop = PlantIncident(
        plant=plant,
        declared_configuration=after.configuration,
        kind="inverter",
        title="Stopped yesterday",
        starts_at=yesterday + 10 * HOUR,
        ends_at=midnight - HOUR,
        effect=OutageEffect.PLANT_STOPPED,
        stations_out=[],
    )
    impact = incident_impact_for_write(plant, stop, start)
    assert not impact.updates(TOMORROW)
    stop.starts_at -= DAY
    stop.ends_at = midnight - DAY - HOUR
    assert incident_impact_for_write(plant, stop, start).updates(TOMORROW)
    old, new = (recorded_call(issue).prepare().inputs for issue in (before, after))
    assert old.history
    assert old.history == new.history
    assert old.meter
    assert old.meter == new.meter
    assert old.runs == new.runs
    assert len(_day_issues(plant, TODAY)) == len(_day_issues(plant, AFTER)) == 1
    assert not _dispatch_method(start + MINUTE, monkeypatch)
    assert chosen_days(plant, TOMORROW, AFTER, now=start)[TOMORROW].issue == after
    assert day_ahead_issues(plant.pk, {TOMORROW: start})[TOMORROW].pk == morning.pk
    morning.delete()
    assert list(scheduler.regions_missing_tomorrow(start)) == [plant.region_id]
    assert not day_ahead_issues(plant.pk, {TOMORROW: start})


def _duplicates[T: Model](row: T, count: int) -> list[T]:
    rows = [copy(row) for _ in range(count)]
    for duplicate in rows:
        duplicate.pk = None
    return rows


def _more_mornings(issue: MethodIssue, count: int) -> Plant:
    tenants = Tenant.objects.bulk_create(Tenant(name=f"Office {i}") for i in range(count))
    regions = _duplicates(issue.plant.region, count)
    for region, tenant in zip(regions, tenants, strict=True):
        region.tenant = tenant
    Region.objects.bulk_create(regions)
    plants = Plant.objects.bulk_create(Plant(region=r, name=r.name) for r in regions)
    assert issue.configuration
    configurations = _duplicates(issue.configuration, count)
    facts = _duplicates(issue.facts, count)
    capacities = _duplicates(issue.capacity, count)
    rows = _duplicates(issue.capacity.rows.earliest("entry"), count)
    issues = _duplicates(issue, count)
    for i, plant in enumerate(plants):
        configurations[i].plant = capacities[i].plant = facts[i].plant = plant
        configurations[i].region = regions[i]
    PlantConfiguration.objects.bulk_create(configurations)
    PlantMethodFacts.objects.bulk_create(facts)
    PlantCapacity.objects.bulk_create(capacities)
    for i, plant in enumerate(plants):
        plant.current_configuration = issues[i].configuration = configurations[i]
        rows[i].capacity = issues[i].capacity = capacities[i]
        issues[i].plant = plant
        issues[i].facts = facts[i]
    Plant.objects.bulk_update(plants, ["current_configuration"])
    with transaction.atomic():
        PlantCapacityRow.objects.bulk_create(rows)
        for array in issue.capacity.rows.earliest("entry").arrays.all():
            copies = _duplicates(array, count)
            for part, row in zip(copies, rows, strict=True):
                part.row = row
            PlantCapacityArray.objects.bulk_create(copies)
    # A plant further east has an earlier first hour of sun.
    earliest = datetime.fromisoformat(issue.inputs["daylight"][0]) - HOUR
    issues[-1].inputs = issue.inputs | {
        "daylight": [earliest.isoformat(), *issue.inputs["daylight"]]
    }
    MethodIssue.objects.bulk_create(issues)
    return plants[-1]


def test_night_scan_and_nearest_gate_cost_the_same_at_51_and_510_plants(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings)
    (morning,) = _day_issues(plant, TOMORROW)
    now = datetime.combine(TOMORROW, time(1, 25), UTC)
    _dawn(now - 2 * MINUTE)
    counts = []
    eastern = 0
    for more, total in ((50, 51), (459, 510)):
        first = _more_mornings(morning, more)
        with CaptureQueriesContext(connection) as scan:
            scheduler._schedule_refreshes(now)
        assert MethodSlotJob.objects.filter(slot_at=now).count() == total
        with CaptureQueriesContext(connection) as turn:
            queue = scheduler.pending_method_job_ids(now)
        assert MethodSlotJob.objects.get(pk=queue[0]).plant_id in (first.pk, eastern)
        eastern = first.pk
        counts.append((len(scan), len(turn)))
    assert counts[0] == counts[1]
    assert counts[0] == (14, 3)


def _claim_night(job_id: int, at: datetime) -> method_runtime.Lease:
    job = MethodSlotJob.objects.select_related("plant__region").get(pk=job_id)
    plant = job.plant
    scope = method_runtime.Scope(job_id, plant.pk, plant.region_id, plant.region.tenant_id)
    with patch.object(timezone, "now", return_value=at):
        lease = method_runtime._claim(scope)
    assert isinstance(lease, method_runtime.Lease)
    return lease


def _interrupted_worker(job_id: int, at: datetime) -> None:
    _claim_night(job_id, at)
    connections.close_all()


def test_a_restart_reclaims_the_evening_job_after_midnight_once(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings)
    midnight = local_day_bounds(TOMORROW, plant.region.timezone)[0]
    evening = midnight - MINUTE
    _keep_at(bid_run(TOMORROW), cloud_run(AFTER), at=evening - 2 * MINUTE)
    assert _dispatch_method(evening, monkeypatch) == 1
    (job,) = _refresh_jobs(plant)
    monkeypatch.setenv("PGDATABASE", connection.settings_dict["NAME"])
    with ProcessPoolExecutor(
        max_workers=1, mp_context=get_context("spawn"), initializer=django.setup
    ) as worker:
        worker.submit(_interrupted_worker, job.pk, evening).result(timeout=30)
    assert not _dispatch_method(evening + LEASE - SECOND, monkeypatch)
    assert not deliver_method_issue(job.pk)
    reclaimed = evening + LEASE
    assert _dispatch_method(reclaimed, monkeypatch) == 1
    assert deliver_method_issue(job.pk)
    assert not deliver_method_issue(job.pk)
    _, saved = _day_issues(plant, TOMORROW)
    assert saved.reference_at == evening
    assert saved.slot_at == reclaimed
    assert len(_day_issues(plant, AFTER)) == 1
    assert not _dispatch_method(reclaimed + MINUTE, monkeypatch)


def _hold_night_job(job_id: int, pipe: Connection) -> None:
    with transaction.atomic():
        MethodSlotJob.objects.select_for_update().get(pk=job_id)
        pipe.send(True)
        assert pipe.poll(60)
        pipe.recv()


@pytest.mark.usefixtures("application_role")
def test_the_night_yields_to_the_morning_and_the_nine_oclock_mail(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, local_mail: None
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings, with_met_office_morning=False)
    schedule = _regular_mail(owner, plant, monkeypatch, ForecastUpdates.DAY)
    morning = REFERENCE + DAY
    night = morning - 5 * HOUR
    _keep_at(morning_run(TOMORROW), at=night - 2 * MINUTE)
    assert _dispatch_method(night, monkeypatch) == 1
    assert deliver_method_issue(_refresh_jobs(plant)[0].pk)
    assert _day_issues(plant, TOMORROW)[-1].reference_at == night
    stop = morning - 15 * MINUTE
    _dawn(stop - 3 * MINUTE)
    assert _dispatch_method(stop - MINUTE, monkeypatch) == 1
    _, job = _refresh_jobs(plant)
    assert day_refresh_state(plant, TOMORROW, REFERENCE, stop - MINUTE) == "calculating"
    for at in (stop, stop + 5 * MINUTE, morning - SECOND):
        assert day_refresh_state(plant, TOMORROW, REFERENCE, at) == "none"
    assert not _dispatch_method(stop, monkeypatch)
    assert not deliver_method_issue(job.pk)
    for pk in enqueue_due(stop):
        assert not process_notification(pk, stop)
    assert NotificationDelivery.objects.filter(schedule=schedule).count() == 1
    assert not mail.outbox
    keep(
        SITE,
        ensemble_run(AFTER),
        evening_run(AFTER),
        morning_run(AFTER),
        cloud_run(AFTER),
        *weathernext_runs(AFTER),
    )
    run_morning_schedule(plant, monkeypatch, reference=morning)
    job.refresh_from_db()
    assert job.status == SlotStatus.STALE
    today = _day_issues(plant, TOMORROW)[-1]
    tomorrow = _day_issues(plant, AFTER)[-1]
    assert today.reference_at == tomorrow.reference_at == morning
    nine = morning + 20 * MINUTE
    monkeypatch.setattr(timezone, "now", lambda: nine)
    monkeypatch.setenv("PGDATABASE", connection.settings_dict["NAME"])
    context = get_context("spawn")
    parent, child = context.Pipe()
    with ProcessPoolExecutor(max_workers=1, mp_context=context, initializer=django.setup) as worker:
        holder = worker.submit(_hold_night_job, job.pk, child)
        assert parent.poll(30)
        assert parent.recv()
        try:
            with revoked(CentreRun._meta.db_table), locked(HostedRun._meta.db_table):
                enqueue_due(nine)
                delivery_id = NotificationDelivery.objects.get(
                    schedule=schedule, scheduled_for=nine
                ).pk
                assert process_notification(delivery_id, nine)
        finally:
            parent.send(True)
            holder.result(timeout=30)
    delivery = NotificationDelivery.objects.get(pk=delivery_id, schedule=schedule)
    assert delivery.status == "sent"
    assert delivery.today_issue_id == today.pk
    assert delivery.method_issue_id == tomorrow.pk
    assert len(mail.outbox) == 1


def _renew_across_outage(job_id: int, at: datetime, pipe: Connection) -> None:
    lease = _claim_night(job_id, at)
    pipe.send(True)
    assert pipe.poll(60)
    with patch.object(timezone, "now", return_value=pipe.recv()):
        method_runtime._deliver_refresh(lease, lambda: 0.0)


def test_an_outage_entered_at_three_reaches_a_running_night_renewal(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings, with_met_office_morning=False)
    three = datetime.combine(TOMORROW, time.min, UTC)
    _keep_at(morning_run(TOMORROW), at=three - 20 * MINUTE)
    assert _dispatch_method(three - MINUTE, monkeypatch) == 1
    (job,) = _refresh_jobs(plant)
    monkeypatch.setenv("PGDATABASE", connection.settings_dict["NAME"])
    context = get_context("spawn")
    parent, child = context.Pipe()
    with ProcessPoolExecutor(max_workers=1, mp_context=context, initializer=django.setup) as worker:
        renewal = worker.submit(_renew_across_outage, job.pk, three - MINUTE, child)
        assert parent.poll(30)
        assert parent.recv()
        monkeypatch.setattr(timezone, "now", lambda: three)
        try:
            save_incident(
                WorkspaceMember(owner),
                plant.region.tenant_id,
                plant.region_id,
                plant.pk,
                kind="inverter",
                title="Inverter fault",
                notes="",
                starts_at=three - 3 * HOUR,
                ends_at=None,
                effect="reduced_capacity",
                stations_out=[],
                available_dc_mw=50.0,
            )
            reconcile_forecast_updates(three)
        finally:
            parent.send(three + SECOND)
        renewal.result(timeout=60)
    _, renewed = _day_issues(plant, TOMORROW)
    plant.refresh_from_db()
    assert plant.forecast_updates_dirty_since
    now = three + MINUTE
    monkeypatch.setattr(timezone, "now", lambda: now)
    reconcile_forecast_updates(now)
    for state in ForecastUpdateState.objects.filter(plant=plant, lane=ForecastUpdateLane.FORWARD):
        deliver_forecast_update(state.pk, lane=ForecastUpdateLane.FORWARD)
    updated = renewed.versions.get()
    assert updated.incident_revision_ids == [plant.forecast_incident_revision_id]
    assert renewed.payloads
    assert updated.payloads["60"]["energy_mwh"] < renewed.payloads["60"]["energy_mwh"]


@pytest.mark.parametrize("overnight", [False, True])
def test_a_missing_direction_from_tomorrow_does_not_refuse_today(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, overnight: bool
) -> None:
    owner, plant = _setup_morning(monkeypatch, settings, late_today=True)
    now = datetime.combine(TOMORROW, time(1, 23), UTC) if overnight else BID_TIME
    day = TOMORROW if overnight else TODAY
    rows = capacity_rows(capacity_of(plant))
    fixed = assumed_array_for_mounting("fixed")
    planned = replace(rows[-1], first_day=day + DAY, entry=rows[-1].entry + 1, arrays=(fixed,))
    capacity = enrol_capacity(plant, owner, now - MINUTE, (*rows, planned))
    if overnight:
        _dawn(now - 2 * MINUTE)
    else:
        _keep_at(morning_run(TODAY), bid_run(TOMORROW), at=now - 2 * MINUTE)
    assert _dispatch_method(now, monkeypatch) == 1
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    assert len(_day_issues(plant, day + DAY)) == 1
    _, renewed = _day_issues(plant, day)
    assert renewed.capacity_id == capacity.pk


@pytest.mark.parametrize("damaged_tomorrow", [False, True])
def test_a_failed_day_keeps_the_other_days_forecast(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, damaged_tomorrow: bool
) -> None:
    _, plant = _setup_morning(monkeypatch, settings, late_today=True)
    _keep_at(morning_run(TODAY), bid_run(TOMORROW), at=BID_TIME)
    assert _dispatch_method(BID_TIME + 2 * MINUTE, monkeypatch) == 1
    (job,) = _refresh_jobs(plant)

    def fail_one(*args: object, **kwargs: object) -> object:
        if damaged_tomorrow and kwargs["target_days"] == (TOMORROW,):
            raise DamagedStoredDataError("capacity", plant.pk, "ValueError")
        if not damaged_tomorrow and kwargs["target_days"] == (TODAY,):
            raise method_runtime.ComputationError
        return prepare(*args, **kwargs)  # type: ignore[arg-type]

    with patch.object(method_runtime, "prepare", side_effect=fail_one):
        assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert job.status == SlotStatus.RETRY
    expected = [2, 1] if damaged_tomorrow else [1, 2]
    assert [len(_day_issues(plant, day)) for day in (TODAY, TOMORROW)] == expected
    monkeypatch.setattr(timezone, "now", lambda: job.available_at)
    assert deliver_method_issue(job.pk)
    assert [len(_day_issues(plant, day)) for day in (TODAY, TOMORROW)] == [2, 2]


def test_a_refresh_waiting_at_the_last_daylight_gate_cannot_replace_today(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings, late_today=True)
    (shown,) = _day_issues(plant, TODAY)
    last = datetime.fromisoformat(shown.inputs["daylight"][-1]) - 30 * MINUTE
    _keep_at(morning_run(TODAY), at=last - 3 * MINUTE)
    assert _dispatch_method(last - MINUTE, monkeypatch) == 1
    (job,) = _refresh_jobs(plant)
    assert not due_refreshes(REFERENCE, last)
    monkeypatch.setattr(timezone, "now", lambda: last)
    assert deliver_method_issue(job.pk)
    assert _day_issues(plant, TODAY) == [shown]


def test_a_scan_from_the_previous_morning_stops_before_reading_plants() -> None:
    with CaptureQueriesContext(connection) as queries:
        assert not refresh_plans(REFERENCE, REFERENCE + DAY)
    assert not queries.captured_queries


def test_a_known_night_gate_precedes_missing_and_damaged_daylight(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, caplog: pytest.LogCaptureFixture
) -> None:
    _, plant = _setup_morning(monkeypatch, settings)
    (morning,) = _day_issues(plant, TOMORROW)
    east = _more_mornings(morning, 2)
    now = datetime.combine(TOMORROW, time(1, 25), UTC)
    _dawn(now - 2 * MINUTE)
    scheduler._schedule_refreshes(now)
    damaged = (
        MethodIssue.objects.filter(target_date=TOMORROW)
        .exclude(plant_id__in=(plant.pk, east.pk))
        .get()
    )
    stored_again(morning, inputs={k: v for k, v in morning.inputs.items() if k != "daylight"})
    stored_again(damaged, inputs=damaged.inputs | {"daylight": ["bad hour"]})

    first, *others = scheduler.pending_method_job_ids(now)
    assert first == _refresh_jobs(east)[0].pk
    assert set(others) == {_refresh_jobs(plant)[0].pk, _refresh_jobs(damaged.plant)[0].pk}
    assert (
        f"forecast_read_fault plant {damaged.plant_id} day={TOMORROW} step=refresh" in caplog.text
    )
    assert "bad hour" not in caplog.text


def test_midnight_during_calculation_closes_the_second_day_before_publication(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings)
    midnight = local_day_bounds(TOMORROW, plant.region.timezone)[0]
    _keep_at(cloud_run(AFTER), at=midnight - 3 * MINUTE)
    assert _dispatch_method(midnight - MINUTE, monkeypatch) == 1
    (job,) = _refresh_jobs(plant)
    lease = _claim_night(job.pk, midnight - MINUTE)
    monkeypatch.setattr(timezone, "now", lambda: midnight)
    method_runtime._deliver_refresh(lease, lambda: 0.0)
    job.refresh_from_db()
    assert (job.status, job.last_error) == (SlotStatus.NO_NEW_RUN, "gate_closed")
    assert [row.reference_at for row in _day_issues(plant, AFTER)] == [REFERENCE]


@pytest.mark.parametrize("published", [False, True])
def test_an_expired_worker_cannot_finish_a_refresh_or_duplicate_a_committed_day(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, published: bool
) -> None:
    _, plant = _setup_morning(monkeypatch, settings)
    now = datetime.combine(TOMORROW, time(1, 25), UTC)
    _dawn(now - 2 * MINUTE)
    assert _dispatch_method(now, monkeypatch) == 1
    (job,) = _refresh_jobs(plant)
    boundary = "_publish" if published else "_compute_refresh"
    step = getattr(method_runtime, boundary)

    def expire(*args: object, **kwargs: object) -> object:
        result = step(*args, **kwargs)
        transaction.on_commit(lambda: monkeypatch.setattr(timezone, "now", lambda: now + LEASE))
        return result

    with patch.object(method_runtime, boundary, side_effect=expire):
        assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert job.status == SlotStatus.RUNNING
    assert len(_day_issues(plant, TOMORROW)) == (2 if published else 1)
    assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert job.status == (SlotStatus.NO_NEW_RUN if published else SlotStatus.SUCCEEDED)
    _, renewed = _day_issues(plant, TOMORROW)
    assert renewed.slot_at == (now if published else now + LEASE)


def test_damaged_refresh_plan_retries_without_exposing_stored_values(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings, caplog: pytest.LogCaptureFixture
) -> None:
    _, plant = _setup_morning(monkeypatch, settings)
    _keep_at(bid_run(TOMORROW), at=BID_TIME)
    assert _dispatch_method(BID_TIME + 2 * MINUTE, monkeypatch) == 1
    (job,) = _refresh_jobs(plant)
    with patch.object(method_runtime, "refresh_plans", side_effect=ValueError("private value")):
        assert deliver_method_issue(job.pk)
    job.refresh_from_db()
    assert (job.status, job.last_error) == (SlotStatus.RETRY, "method_error")
    assert any(
        isinstance(r.msg, dict)
        and r.msg.get("event") == "refresh_method_inputs_failed"
        and r.msg.get("plant_id") == plant.pk
        and r.msg.get("error_type") == "ValueError"
        for r in caplog.records
    )
    assert "private value" not in caplog.text
    assert len(_day_issues(plant, TOMORROW)) == 1
    monkeypatch.setattr(timezone, "now", lambda: job.available_at)
    assert deliver_method_issue(job.pk)
    assert len(_day_issues(plant, TOMORROW)) == 2


def test_a_meter_correction_still_reaches_today_after_the_last_plan_gate(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings, late_today=True)
    (shown,) = _day_issues(plant, TODAY)
    last = datetime.fromisoformat(shown.inputs["daylight"][-1]) - 30 * MINUTE
    _keep_at(morning_run(TODAY), at=last - 3 * MINUTE)
    stored_again(shown, inputs={k: v for k, v in shown.inputs.items() if k != "daylight"})
    with patch(
        "pyracast.method_forecasts.refresh_reads.daylight_starts", wraps=daylight_starts
    ) as sun:
        assert TODAY in refresh_plans(REFERENCE, last - MINUTE)[plant.pk].pending
        assert sun.call_args.args[0].altitude_m == shown.facts.altitude_m
    assert TODAY not in refresh_plans(REFERENCE, last)[plant.pk].pending
    monkeypatch.setattr(timezone, "now", lambda: last)
    reading = ProductionObservation.objects.filter(
        plant=plant, is_current=True, energy_mwh__gt=20, starts_at__lt=REFERENCE - 3 * DAY
    ).latest("starts_at")
    ProductionObservation.objects.filter(pk=reading.pk).update(is_current=False)
    reading.supersedes_id, reading.pk = reading.pk, None
    reading.energy_mwh /= 2
    reading.save()
    assert _dispatch_method(last + 2 * MINUTE, monkeypatch) == 1
    (job,) = _refresh_jobs(plant)
    assert deliver_method_issue(job.pk)
    before, after = _day_issues(plant, TODAY)
    assert before.inputs["meter_sha256"] != after.inputs["meter_sha256"]


def test_night_issue_pins_today_while_the_primary_is_still_downloading(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    _, plant = _setup_morning(monkeypatch, settings)
    night = datetime.combine(TOMORROW, time(1, 20), UTC)
    dawn = weathernext_runs(AFTER)[0]
    point = stored_run(SITE, bid_run(TOMORROW), 0.2)
    waiting, release = Event(), Event()
    reads: list[date | None] = []
    monkeypatch.setattr(timezone, "now", lambda: night)
    monkeypatch.setattr(collection, "_wanted", lambda *_: iter([dawn]))

    def read(*args: object, day: date | None = None, **kwargs: object) -> ReadRun:
        assert not connection.in_atomic_block
        reads.append(day)
        if day == TOMORROW:
            return ReadRun(night, night, 100, point.layout, bytes(point.content or b""))
        waiting.set()
        assert release.wait(30)
        raise OpenMeteoError(NOT_READY, retryable=True)

    def worker() -> None:
        try:
            deliver(dawn)
        finally:
            connections.close_all()

    monkeypatch.setattr(collection, "read_apart", read)
    actor = MagicMock()
    monkeypatch.setattr(collection, "_dispatch", dispatch_weather)
    assert collection.next_run(night) == dawn, collection._points(night)
    assert collection.dispatch_centre_run(actor, now=night) == 1
    actor.send.assert_called_once_with(dawn.job)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(worker)
        try:
            assert waiting.wait(10)
            row = CentreRun.objects.get(source=dawn.source, starts_at=dawn.starts_at, day=TOMORROW)
            assert not WeatherNextBox.objects.filter(pk=dawn.starts_at).exists()
            deliver(dawn)
            deliver(weathernext_runs(AFTER)[1])
            assert reads == [TOMORROW, None]
            assert not _dispatch_method(night + 89 * SECOND, monkeypatch)
            assert _dispatch_method(night + 90 * SECOND, monkeypatch) == 1
            assert deliver_method_issue(_refresh_jobs(plant)[-1].pk)
            after = _day_issues(plant, TOMORROW)[-1]
            assert after.inputs["centre_runs"]["target"]["weathernext"]["id"] == row.pk
            assert after.slot_at == night + 90 * SECOND
        finally:
            release.set()
            future.result(timeout=10)
    assert not CentreRun.objects.filter(starts_at=dawn.starts_at, day=AFTER).exists()

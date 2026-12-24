import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import StringIO
from typing import Any
from uuid import uuid4

import pytest
from django.conf import LazySettings
from django.core.management import call_command
from django.utils import timezone

from pyracast.background.deadlines import HEARTBEAT_LAG
from pyracast.background.retry_policy import METHOD_ISSUE as METHOD_RETRY
from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.models import HostedRunWithdrawal, WithdrawalReplacementState
from pyracast.method_forecasts import issue, morning_opportunities, runtime, scheduler
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.intraday_scores import ShadowPairEvidence, score_intraday_pairs
from pyracast.method_forecasts.models import MethodSlotJob, SlotPhase, SlotStatus
from pyracast.method_forecasts.runtime import (
    Scope,
    _claim_shadow,
    deliver_method_issue,
)
from pyracast.notifications.models import ReminderSchedule
from pyracast.openmeteo.client import OpenMeteoError
from pyracast.orchestration.delivery_health import Window, check, delivery_health, listed
from pyracast.plants.capacity import CapacityArray
from pyracast.plants.models import (
    ArrayPlacement,
    MeasurementBasis,
    MethodFactsOrigin,
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    MountKind,
    Plant,
    PlantConfiguration,
    PlantMethodFacts,
    ThermalClass,
)
from pyracast.regions.models import Region, RegionStatus
from tests.support.customer_ranks import mail_to
from tests.support.domain import System
from tests.support.method_email import issue as seed_issue
from tests.support.method_issues import (
    FACTS,
    accept_any_record,
    enrol_capacity,
    enroll,
    fake_version,
    neutral_plant,
    recorded_access,
    weather_transport,
)
from tests.support.morning import DAY, HOUR, MINUTE, hold_run, weather

pytestmark = pytest.mark.django_db(transaction=True)

SHADOW_DAY = date(2026, 12, 20)
MORNING_REF = datetime(2026, 12, 20, 5, 40, tzinfo=UTC)
SHADOW_SLOT = datetime(2026, 12, 20, 10, 15, tzinfo=UTC)
RUN_00Z = datetime(2026, 12, 20, 0, 0, tzinfo=UTC)
RUN_18Z = datetime(2026, 12, 19, 18, 0, tzinfo=UTC)
TODAY = SHADOW_DAY
TOMORROW = SHADOW_DAY + DAY
DAY_AFTER = SHADOW_DAY + 2 * DAY
PAST_GRACE = datetime(2026, 12, 20, 11, 20, tzinfo=UTC)
POST_MIDNIGHT_CHECK = datetime(2026, 12, 20, 21, 5, tzinfo=UTC)
FIRST_MAIL = MORNING_REF + 7 * DAY


def _seed_history_and_morning(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> tuple[System, Plant, PlantMethodFacts]:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=MORNING_REF - 4 * DAY)
    mail_to(plant, effective_from=FIRST_MAIL)
    recorded_access(monkeypatch, settings)
    accept_any_record(monkeypatch)
    fake_version(monkeypatch)
    weather_transport(monkeypatch, weather)
    for member in Member:
        for offset in (1, 2, 3):
            slot = MORNING_REF - offset * DAY
            hold_run(member, gate_run(member, slot), slot)
    hold_run(Member.ICON_GLOBAL, RUN_00Z, MORNING_REF)
    hold_run(Member.GFS, RUN_00Z, MORNING_REF)
    hold_run(Member.AIFS025, RUN_18Z, MORNING_REF)
    hold_run(Member.IFS025, RUN_18Z, MORNING_REF)
    for day in (TODAY, TOMORROW, DAY_AFTER):
        row = seed_issue(facts, day, MORNING_REF, 10.0)
        row.inputs = {
            **row.inputs,
            "target_runs": {
                Member.ICON_GLOBAL.value: {"initialised_at": RUN_00Z.isoformat()},
                Member.GFS.value: {"initialised_at": RUN_00Z.isoformat()},
                Member.AIFS025.value: {"initialised_at": RUN_18Z.isoformat()},
                Member.IFS025.value: {"initialised_at": RUN_18Z.isoformat()},
            },
        }
        MethodIssue.objects.filter(pk=row.pk).delete()
        MethodIssue.objects.create(
            plant=row.plant,
            capacity=row.capacity,
            facts=row.facts,
            configuration=row.configuration,
            version=row.version,
            slot_at=row.slot_at,
            reference_at=row.reference_at,
            target_date=row.target_date,
            cutoff_at=row.cutoff_at,
            issued_at=row.issued_at,
            mode=row.mode,
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
            payloads=row.payloads,
            outage_scenarios=row.outage_scenarios,
            steps=row.steps,
            inputs=row.inputs,
            diagnostics=row.diagnostics,
        )
    return system, plant, facts


def _make_shadow_job(
    plant: Plant, *, slot_at: datetime = SHADOW_SLOT, **kwargs: Any
) -> MethodSlotJob:
    defaults: dict[str, Any] = {"phase": SlotPhase.SHADOW, "available_at": slot_at}
    defaults.update(kwargs)
    return MethodSlotJob.objects.create(plant=plant, slot_at=slot_at, **defaults)


def test_intraday_accuracy_empty_span_and_day_after_horizon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch, at=MORNING_REF - 4 * DAY)
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 23, 9, 0, tzinfo=UTC))

    out = StringIO()
    call_command(
        "intraday_accuracy",
        "--username",
        system.admin.username,
        "--plant-id",
        str(plant.pk),
        "--from",
        "2026-12-20",
        "--to",
        "2026-12-20",
        "--json",
        stdout=out,
    )
    payload = json.loads(out.getvalue())
    assert payload["shadow_issues_in_span"] == 0
    assert payload["paired_issues"] == 0

    day_after_hour = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)
    report = score_intraday_pairs(
        plant_id=plant.pk,
        first_day=DAY_AFTER,
        last_day=DAY_AFTER,
        measurement_basis=MeasurementBasis.NET_EXPORT.value,
        read_at=datetime(2026, 12, 23, 9, 0, tzinfo=UTC),
        evidence=(
            ShadowPairEvidence(
                target_date=DAY_AFTER,
                slot_at=SHADOW_SLOT,
                reference_at=SHADOW_SLOT,
                shadow_issued_at=SHADOW_SLOT + MINUTE,
                morning_issue_id=1,
                shadow_issue_id=2,
                changed_meter_evidence=False,
                scored_hours=(day_after_hour,),
                outage_hours={"settlement": frozenset(), "provisional": frozenset()},
                morning_forecast={day_after_hour: 6.0},
                shadow_forecast={day_after_hour: 5.0},
                provisional={day_after_hour: 5.0},
                settlement={day_after_hour: 5.0},
            ),
        ),
        lead_minutes=60,
        tolerance_percent=None,
        shadow_issues_in_span=1,
        excluded_without_morning_baseline=0,
    )
    assert report.variants["settlement_all_hours"].by_horizon[0].horizon == "day_after"


def test_only_a_plant_with_a_mail_gets_the_hidden_forecast_and_is_missed_without_it(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    system, mailed, _facts = _seed_history_and_morning(monkeypatch, settings)
    other_system, other = neutral_plant(monkeypatch, label="other")
    facts = enroll(other_system, other, monkeypatch, at=MORNING_REF - 4 * DAY)
    seed_issue(facts, TOMORROW, MORNING_REF, 10.0)
    monkeypatch.setattr(timezone, "now", lambda: SHADOW_SLOT)
    delayed = check("delayed_shadow_updates")

    assert list(listed(delayed, Window(PAST_GRACE, HEARTBEAT_LAG))) == [system.region]
    scheduler._schedule_shadow(SHADOW_SLOT)

    hidden = MethodSlotJob.objects.filter(phase=SlotPhase.SHADOW)
    assert list(hidden.values_list("plant_id", flat=True)) == [mailed.pk]
    assert scheduler.pending_shadow_job_ids(SHADOW_SLOT) == [hidden.get().pk]

    ReminderSchedule.objects.update(enabled=False)
    assert scheduler.pending_shadow_job_ids(SHADOW_SLOT) == []


def test_schedule_shadow_skips_unapproved_plant(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch, at=MORNING_REF - 4 * DAY)
    mail_to(plant, effective_from=FIRST_MAIL)
    Region.objects.filter(pk=system.region.pk).update(status=RegionStatus.PENDING)
    monkeypatch.setattr(timezone, "now", lambda: SHADOW_SLOT)

    scheduler._schedule_shadow(SHADOW_SLOT)

    assert not MethodSlotJob.objects.filter(plant=plant, phase=SlotPhase.SHADOW).exists()


def test_shadow_claim_guards_and_exhaustion(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    system, plant, _facts = _seed_history_and_morning(monkeypatch, settings)
    now = SHADOW_SLOT
    monkeypatch.setattr(timezone, "now", lambda: now)

    # 1. Job not claimable inside _claim_shadow (available_at in future).
    future_job = _make_shadow_job(plant, available_at=SHADOW_SLOT + HOUR)
    scope = Scope(future_job.pk, plant.pk, system.region.pk, system.tenant.pk)
    assert _claim_shadow(scope) is None
    future_job.delete()

    # 2. Suspended region (start is None) stays pending without marking stale.
    suspended_job = _make_shadow_job(plant)
    Region.objects.filter(pk=system.region.pk).update(status=RegionStatus.SUSPENDED)
    deliver_method_issue(suspended_job.pk)
    suspended_job.refresh_from_db()
    assert suspended_job.status == SlotStatus.PENDING
    Region.objects.filter(pk=system.region.pk).update(status=RegionStatus.APPROVED)
    suspended_job.delete()

    # 3. Non-shadow timestamp marks stale / schedule_changed.
    bad_slot = _make_shadow_job(
        plant, slot_at=SHADOW_SLOT + timedelta(minutes=45), available_at=now
    )
    deliver_method_issue(bad_slot.pk)
    bad_slot.refresh_from_db()
    assert (bad_slot.status, bad_slot.last_error) == (SlotStatus.STALE, "schedule_changed")
    bad_slot.delete()

    # 4. Past local midnight at claim time marks stale / superseded.
    late_job = _make_shadow_job(plant)
    now = datetime(2026, 12, 20, 21, 1, tzinfo=UTC)
    deliver_method_issue(late_job.pk)
    late_job.refresh_from_db()
    assert (late_job.status, late_job.last_error) == (SlotStatus.STALE, "superseded")
    assert delivery_health(POST_MIDNIGHT_CHECK).counts["delayed_shadow_updates"] == 1
    late_job.delete()
    now = SHADOW_SLOT

    # 5. Approved after shadow slot (start > slot_at) marks stale / region_changed.
    early_job = _make_shadow_job(plant)
    orig_approved = system.region.approved_at
    Region.objects.filter(pk=system.region.pk).update(approved_at=SHADOW_SLOT + HOUR)
    deliver_method_issue(early_job.pk)
    early_job.refresh_from_db()
    assert (early_job.status, early_job.last_error) == (SlotStatus.STALE, "region_changed")
    Region.objects.filter(pk=system.region.pk).update(approved_at=orig_approved)
    assert delivery_health(PAST_GRACE).counts["delayed_shadow_updates"] == 0
    early_job.delete()

    # 6. Configuration region_revision mismatch (both revision and approved_revision bumped).
    cfg_job = _make_shadow_job(plant)
    Region.objects.filter(pk=system.region.pk).update(revision=2, approved_revision=2)
    deliver_method_issue(cfg_job.pk)
    cfg_job.refresh_from_db()
    assert (cfg_job.status, cfg_job.last_error) == (SlotStatus.STALE, "region_changed")
    Region.objects.filter(pk=system.region.pk).update(revision=1, approved_revision=1)
    cfg_job.delete()

    # 7. Subordination inside _claim_shadow (update_windows and internal yielding to ordinary).
    sub_job = _make_shadow_job(plant)
    with monkeypatch.context() as ctx:
        ctx.setattr(runtime, "update_windows", lambda at, horizon: ((at, at + horizon),))
        deliver_method_issue(sub_job.pk)
    sub_job.refresh_from_db()
    assert (sub_job.status, sub_job.attempts) == (SlotStatus.PENDING, 0)

    internal_sys, internal_plant = neutral_plant(monkeypatch, label="int-yield")
    internal_sys.tenant.is_internal = True
    internal_sys.tenant.save(update_fields=("is_internal",))
    enroll(internal_sys, internal_plant, monkeypatch, at=MORNING_REF - 4 * DAY)
    monkeypatch.setattr(timezone, "now", lambda: now)
    int_job = _make_shadow_job(internal_plant)
    deliver_method_issue(int_job.pk)
    int_job.refresh_from_db()
    assert (int_job.status, int_job.attempts) == (SlotStatus.PENDING, 0)
    int_job.delete()
    sub_job.delete()

    # 8. Facts missing: (a) system source_run withdrawn -> waiting_for_weather,
    # (b) moved location -> region_changed, (c) recorded after slot -> returns None.
    sys_run_id = hold_run(Member.ICON_GLOBAL, RUN_18Z, MORNING_REF - 5 * DAY)
    sys_sys, sys_plant = neutral_plant(monkeypatch, label="facts-wait")
    monkeypatch.setattr(timezone, "now", lambda: now)
    PlantMethodFacts.objects.create(
        plant=sys_plant,
        revision=1,
        altitude_m=100.0,
        latitude=sys_sys.region.latitude,
        longitude=sys_sys.region.longitude,
        history_from=SHADOW_DAY - timedelta(days=90),
        recorded_at=MORNING_REF - 4 * DAY,
        origin=MethodFactsOrigin.SYSTEM,
        source_run_id=sys_run_id,
    )
    HostedRunWithdrawal.objects.create(
        run_id=sys_run_id,
        withdrawn_at=MORNING_REF,
        actor=sys_sys.admin,
        reason="bad altitude run",
        replacement_state=WithdrawalReplacementState.NO_FEED,
    )
    wait_job = _make_shadow_job(sys_plant)
    deliver_method_issue(wait_job.pk)
    wait_job.refresh_from_db()
    assert (wait_job.status, wait_job.last_error) == (SlotStatus.STALE, "waiting_for_weather")

    moved_sys, moved_plant = neutral_plant(monkeypatch, label="facts-moved")
    monkeypatch.setattr(timezone, "now", lambda: now)
    PlantMethodFacts.objects.create(
        plant=moved_plant,
        revision=1,
        altitude_m=100.0,
        latitude=moved_sys.region.latitude + 1.0,
        longitude=moved_sys.region.longitude,
        history_from=SHADOW_DAY - timedelta(days=90),
        recorded_at=MORNING_REF - 4 * DAY,
        actor=moved_sys.admin,
        reason="old site",
    )
    moved_job = _make_shadow_job(moved_plant)
    deliver_method_issue(moved_job.pk)
    moved_job.refresh_from_db()
    assert (moved_job.status, moved_job.last_error) == (SlotStatus.STALE, "region_changed")

    _no_facts_sys, no_facts_plant = neutral_plant(monkeypatch, label="facts-none")
    monkeypatch.setattr(timezone, "now", lambda: now)
    no_facts_job = _make_shadow_job(no_facts_plant)
    deliver_method_issue(no_facts_job.pk)
    no_facts_job.refresh_from_db()
    assert no_facts_job.status == SlotStatus.PENDING

    # 9. Reclaim prunes withdrawn IDs inside saved job.check_retry in place.
    aifs_id = hold_run(Member.AIFS025, RUN_00Z, SHADOW_SLOT - 5 * MINUTE)
    ifs_id = hold_run(Member.IFS025, RUN_00Z, SHADOW_SLOT - 5 * MINUTE)
    HostedRunWithdrawal.objects.create(
        run_id=ifs_id,
        withdrawn_at=SHADOW_SLOT + MINUTE,
        actor=system.admin,
        reason="pruned before reclaim",
        replacement_state=WithdrawalReplacementState.NO_FEED,
    )
    now = SHADOW_SLOT + 2 * MINUTE
    retry_job = _make_shadow_job(
        plant,
        status=SlotStatus.RETRY,
        available_at=now,
        check_retry={
            "check_at": SHADOW_SLOT.isoformat(),
            "started_at": SHADOW_SLOT.isoformat(),
            "snapshot_at": SHADOW_SLOT.isoformat(),
            "weather_ids": [aifs_id, ifs_id],
            "runs": [],
            "outcomes": {},
        },
    )
    deliver_method_issue(retry_job.pk)
    retry_job.refresh_from_db()
    assert retry_job.status == SlotStatus.SUCCEEDED
    for row in MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.SHADOW):
        assert ifs_id not in row.inputs["weather_ids"]
    MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.SHADOW).delete()
    retry_job.delete()
    now = SHADOW_SLOT

    # 10. Exhausted attempts at claim time: (a) with unwritten days, (b) with all days written.
    exh_job = _make_shadow_job(plant, attempts=METHOD_RETRY.max_attempts)
    deliver_method_issue(exh_job.pk)
    exh_job.refresh_from_db()
    assert (exh_job.status, exh_job.last_error) == (SlotStatus.FAILED, "attempts_exhausted")
    assert delivery_health(PAST_GRACE).counts["delayed_shadow_updates"] == 1
    assert (
        MethodIssue.objects.filter(
            plant=plant,
            origin=MethodIssueOrigin.SHADOW,
            status=MethodIssueStatus.ATTEMPTS_EXHAUSTED,
        ).count()
        == 3
    )
    exh_job.delete()

    exh_done_job = _make_shadow_job(plant, attempts=METHOD_RETRY.max_attempts)
    deliver_method_issue(exh_done_job.pk)
    exh_done_job.refresh_from_db()
    assert (exh_done_job.status, exh_done_job.last_error) == (
        SlotStatus.FAILED,
        "attempts_exhausted",
    )
    MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.SHADOW).delete()
    exh_done_job.delete()

    # 11. Capacity missing as of slot_at -> FAILED / facts_incomplete.
    cap_job = _make_shadow_job(plant)
    with monkeypatch.context() as ctx:
        ctx.setattr(runtime, "latest_capacity", lambda *_args, **_kwargs: None)
        deliver_method_issue(cap_job.pk)
    cap_job.refresh_from_db()
    assert (cap_job.status, cap_job.last_error) == (
        SlotStatus.FAILED,
        MethodIssueStatus.FACTS_INCOMPLETE,
    )
    assert delivery_health(PAST_GRACE).counts["delayed_shadow_updates"] == 0


def test_shadow_delivery_faults_history_refusal_partial_days_and_withdrawals(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    system, plant, facts = _seed_history_and_morning(monkeypatch, settings)
    now = SHADOW_SLOT
    monkeypatch.setattr(timezone, "now", lambda: now)
    aifs_id = hold_run(Member.AIFS025, RUN_00Z, SHADOW_SLOT - 5 * MINUTE)

    # 1. OpenMeteoError from configured_access -> retry, or FAILED when attempts exhausted.
    err_job = _make_shadow_job(plant)
    with monkeypatch.context() as ctx:
        ctx.setattr(
            morning_opportunities,
            "configured_access",
            lambda: (_ for _ in ()).throw(OpenMeteoError("access_missing", retryable=True)),
        )
        deliver_method_issue(err_job.pk)
    err_job.refresh_from_db()
    assert (err_job.status, err_job.last_error) == (SlotStatus.RETRY, "access_missing")
    assert delivery_health(PAST_GRACE).counts["delayed_shadow_updates"] == 1
    err_job.delete()

    err_exh_job = _make_shadow_job(plant, attempts=METHOD_RETRY.max_attempts - 1)
    with monkeypatch.context() as ctx:
        ctx.setattr(
            morning_opportunities,
            "configured_access",
            lambda: (_ for _ in ()).throw(OpenMeteoError("access_missing", retryable=True)),
        )
        deliver_method_issue(err_exh_job.pk)
    err_exh_job.refresh_from_db()
    assert (err_exh_job.status, err_exh_job.last_error) == (SlotStatus.FAILED, "access_missing")
    assert delivery_health(PAST_GRACE).counts["delayed_shadow_updates"] == 1
    err_exh_job.delete()

    # 2. Refusal (no configuration as of slot_at) -> FAILED / no_configuration with shadow rows.
    PlantConfiguration.objects.filter(plant=plant).update(created_at=SHADOW_SLOT + HOUR)
    ref_job = _make_shadow_job(plant)
    deliver_method_issue(ref_job.pk)
    ref_job.refresh_from_db()
    assert (ref_job.status, ref_job.last_error, ref_job.attempts) == (
        SlotStatus.FAILED,
        MethodIssueStatus.NO_CONFIGURATION,
        0,
    )
    assert (
        MethodIssue.objects.filter(
            plant=plant,
            origin=MethodIssueOrigin.SHADOW,
            status=MethodIssueStatus.NO_CONFIGURATION,
        ).count()
        == 3
    )
    PlantConfiguration.objects.filter(plant=plant).update(created_at=MORNING_REF - 5 * DAY)
    assert delivery_health(PAST_GRACE).counts["delayed_shadow_updates"] == 0
    MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.SHADOW).delete()
    ref_job.delete()

    # 2b. Layout refusal -> FAILED / unsupported_mounting clears delayed_shadow_updates even when
    # current capacity is restored to computable afterwards.
    dual = CapacityArray(
        dc_share=Decimal("1.000000"),
        placement=ArrayPlacement.GROUND,
        mount=MountKind.DUAL_AXIS,
        gamma_pdc=-0.0035,
        thermal_class=ThermalClass.FREESTANDING,
    )
    enrol_capacity(
        plant,
        system.admin,
        SHADOW_SLOT - MINUTE,
        tuple(replace(row, arrays=(dual,)) for row in FACTS),
    )
    layout_job = _make_shadow_job(plant)
    deliver_method_issue(layout_job.pk)
    layout_job.refresh_from_db()
    assert (layout_job.status, layout_job.last_error, layout_job.attempts) == (
        SlotStatus.FAILED,
        MethodIssueStatus.UNSUPPORTED_MOUNTING,
        0,
    )
    assert (
        MethodIssue.objects.filter(
            plant=plant,
            origin=MethodIssueOrigin.SHADOW,
            status=MethodIssueStatus.UNSUPPORTED_MOUNTING,
        ).count()
        == 3
    )
    assert delivery_health(PAST_GRACE).counts["delayed_shadow_updates"] == 0
    enrol_capacity(plant, system.admin, SHADOW_SLOT, FACTS)
    assert delivery_health(PAST_GRACE).counts["delayed_shadow_updates"] == 0
    MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.SHADOW).delete()
    layout_job.delete()

    # 3. All 3 days already committed -> reclaim finishes SUCCEEDED immediately.
    for day in (TODAY, TOMORROW, DAY_AFTER):
        seed_issue(facts, day, SHADOW_SLOT, 20.0, origin=MethodIssueOrigin.SHADOW)
    done_job = _make_shadow_job(plant)
    deliver_method_issue(done_job.pk)
    done_job.refresh_from_db()
    assert done_job.status == SlotStatus.SUCCEEDED
    done_job.delete()

    # 4. Partial prior commit (ahead done), remaining today has no newer run -> SUCCEEDED.
    MethodIssue.objects.filter(
        plant=plant, origin=MethodIssueOrigin.SHADOW, target_date=TODAY
    ).delete()
    HostedRunWithdrawal.objects.create(
        run_id=aifs_id,
        withdrawn_at=SHADOW_SLOT - MINUTE,
        actor=system.admin,
        reason="withdrawn",
        replacement_state=WithdrawalReplacementState.NO_FEED,
    )
    partial_done = _make_shadow_job(plant)
    deliver_method_issue(partial_done.pk)
    partial_done.refresh_from_db()
    assert partial_done.status == SlotStatus.SUCCEEDED
    MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.SHADOW).delete()
    partial_done.delete()

    # 5. Late-morning 18Z arrival when morning lacked IFS + missing member completely -> no_new_run.
    MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.LIVE).delete()
    for day in (TODAY, TOMORROW, DAY_AFTER):
        row = seed_issue(facts, day, MORNING_REF, 10.0)
        MethodIssue.objects.filter(pk=row.pk).delete()
        MethodIssue.objects.create(
            plant=row.plant,
            capacity=row.capacity,
            facts=row.facts,
            configuration=row.configuration,
            version=row.version,
            slot_at=row.slot_at,
            reference_at=row.reference_at,
            target_date=row.target_date,
            cutoff_at=row.cutoff_at,
            issued_at=row.issued_at,
            mode=row.mode,
            origin=MethodIssueOrigin.LIVE,
            status=MethodIssueStatus.ISSUED,
            payloads=row.payloads,
            outage_scenarios=row.outage_scenarios,
            steps=row.steps,
            inputs={**row.inputs, "target_runs": {}},
            diagnostics=row.diagnostics,
        )
    # Remove all GFS runs so index.complete returns None for GFS (exercises selected is None).
    from pyracast.hosted_weather.models import HostedRun

    for pk in HostedRun.objects.filter(model=Member.GFS.value).values_list("pk", flat=True):
        HostedRunWithdrawal.objects.get_or_create(
            run_id=pk,
            defaults={
                "withdrawn_at": SHADOW_SLOT - MINUTE,
                "actor": system.admin,
                "reason": "drop gfs",
                "replacement_state": WithdrawalReplacementState.NO_FEED,
            },
        )
    no_new_job = _make_shadow_job(plant)
    deliver_method_issue(no_new_job.pk)
    no_new_job.refresh_from_db()
    assert (no_new_job.status, no_new_job.last_error) == (SlotStatus.NO_NEW_RUN, "")
    no_new_job.delete()

    # Re-seed 00 UTC AIFS for remaining tests.
    aifs_v2 = hold_run(Member.AIFS025, RUN_00Z, SHADOW_SLOT - 5 * MINUTE, version=2)

    # 6. History refusal -> writes shadow history refusal rows and ends SUCCEEDED.
    hist_job = _make_shadow_job(plant)
    with monkeypatch.context() as ctx:
        ctx.undo()
        monkeypatch.setattr(timezone, "now", lambda: now)
        from pyracast.method_forecasts.assemble import HistoryThresholds

        monkeypatch.setattr(issue, "HISTORY_THRESHOLDS", HistoryThresholds(2, 1, 10, 10, 2))
        deliver_method_issue(hist_job.pk)
    accept_any_record(monkeypatch)
    hist_job.refresh_from_db()
    assert hist_job.status == SlotStatus.SUCCEEDED
    assert (
        MethodIssue.objects.filter(
            plant=plant,
            origin=MethodIssueOrigin.SHADOW,
            status=MethodIssueStatus.SHORT_METER_HISTORY,
        ).count()
        == 3
    )
    MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.SHADOW).delete()
    hist_job.delete()

    # 7. Only ahead days have morning baseline (today_days == ()) -> commits ahead directly.
    MethodIssue.objects.filter(
        plant=plant, origin=MethodIssueOrigin.LIVE, target_date=TODAY
    ).delete()
    ahead_only_job = _make_shadow_job(plant)
    deliver_method_issue(ahead_only_job.pk)
    ahead_only_job.refresh_from_db()
    assert ahead_only_job.status == SlotStatus.SUCCEEDED
    assert set(
        MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.SHADOW).values_list(
            "target_date", flat=True
        )
    ) == {TOMORROW, DAY_AFTER}
    MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.SHADOW).delete()
    ahead_only_job.delete()

    # 8. ValueError, ComputeBudgetError, exhausted ComputationError, and lease loss on fail.
    val_job = _make_shadow_job(plant)
    with monkeypatch.context() as ctx:
        ctx.setattr(
            runtime,
            "prepare",
            lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("bad input")),
        )
        deliver_method_issue(val_job.pk)
    val_job.refresh_from_db()
    assert (val_job.status, val_job.last_error) == (SlotStatus.RETRY, "method_error")
    assert delivery_health(PAST_GRACE).counts["delayed_shadow_updates"] == 1
    val_job.delete()

    budget_job = _make_shadow_job(plant)
    ticks = iter([0.0, 9999.0])
    deliver_method_issue(budget_job.pk, monotonic=lambda: next(ticks))
    budget_job.refresh_from_db()
    assert (budget_job.status, budget_job.last_error) == (SlotStatus.RETRY, "compute_budget")
    assert delivery_health(PAST_GRACE).counts["delayed_shadow_updates"] == 1
    budget_job.delete()

    exh_fail_job = _make_shadow_job(plant, attempts=METHOD_RETRY.max_attempts - 1)
    fake_version(monkeypatch, before_return=lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    deliver_method_issue(exh_fail_job.pk)
    exh_fail_job.refresh_from_db()
    assert (exh_fail_job.status, exh_fail_job.last_error) == (SlotStatus.FAILED, "method_error")
    assert delivery_health(PAST_GRACE).counts["delayed_shadow_updates"] == 1
    MethodIssue.objects.filter(plant=plant, origin=MethodIssueOrigin.SHADOW).delete()
    exh_fail_job.delete()

    lost_fail_job = _make_shadow_job(plant)

    def steal_lease_and_fail() -> None:
        MethodSlotJob.objects.filter(pk=lost_fail_job.pk).update(lease_token=uuid4())
        raise RuntimeError("boom")

    fake_version(monkeypatch, before_return=steal_lease_and_fail)
    deliver_method_issue(lost_fail_job.pk)
    lost_fail_job.refresh_from_db()
    assert lost_fail_job.status == SlotStatus.RUNNING
    lost_fail_job.delete()
    fake_version(monkeypatch)

    # 9. WeatherChangedError branches: (a) lease lost, (b) double withdrawal -> retry,
    # (c) site facts source withdrawn -> waiting_for_weather.
    wc_lost_job = _make_shadow_job(plant)
    aifs_v3 = hold_run(Member.AIFS025, RUN_00Z, SHADOW_SLOT - 5 * MINUTE, version=3)

    def withdraw_and_steal() -> None:
        HostedRunWithdrawal.objects.get_or_create(
            run_id=aifs_v3,
            defaults={
                "withdrawn_at": SHADOW_SLOT + MINUTE,
                "actor": system.admin,
                "reason": "race",
                "replacement_state": WithdrawalReplacementState.NO_FEED,
            },
        )
        MethodSlotJob.objects.filter(pk=wc_lost_job.pk).update(lease_token=uuid4())

    now = SHADOW_SLOT + MINUTE
    fake_version(monkeypatch, before_return=withdraw_and_steal)
    # Wait: lease.current checks owns() BEFORE raising WeatherChangedError, so simulate lease loss
    # specifically after WeatherChangedError is caught via _deliver_shadow_attempt raising directly.
    with monkeypatch.context() as ctx:
        ctx.setattr(
            runtime,
            "_deliver_shadow_attempt",
            lambda lease, *_: (
                MethodSlotJob.objects.filter(pk=wc_lost_job.pk).update(lease_token=uuid4()),
                (_ for _ in ()).throw(runtime.WeatherChangedError(lease.facts)),
            ),
        )
        deliver_method_issue(wc_lost_job.pk)
    wc_lost_job.refresh_from_db()
    assert wc_lost_job.status == SlotStatus.RUNNING
    wc_lost_job.delete()

    # (b) Second WeatherChangedError in same delivery -> RETRY / weather_withdrawn.
    wc_twice_job = _make_shadow_job(plant)
    with monkeypatch.context() as ctx:
        ctx.setattr(
            runtime,
            "_deliver_shadow_attempt",
            lambda lease, *_: (_ for _ in ()).throw(runtime.WeatherChangedError(lease.facts)),
        )
        deliver_method_issue(wc_twice_job.pk)
    wc_twice_job.refresh_from_db()
    assert (wc_twice_job.status, wc_twice_job.last_error) == (
        SlotStatus.RETRY,
        "weather_withdrawn",
    )
    assert delivery_health(PAST_GRACE).counts["delayed_shadow_updates"] == 1
    wc_twice_job.delete()

    # (c) WeatherChangedError with facts=None -> STALE / waiting_for_weather.
    wc_none_job = _make_shadow_job(plant)
    with monkeypatch.context() as ctx:
        ctx.setattr(
            runtime,
            "_deliver_shadow_attempt",
            lambda *_: (_ for _ in ()).throw(runtime.WeatherChangedError(None)),
        )
        deliver_method_issue(wc_none_job.pk)
    wc_none_job.refresh_from_db()
    assert (wc_none_job.status, wc_none_job.last_error) == (
        SlotStatus.STALE,
        "waiting_for_weather",
    )
    assert delivery_health(PAST_GRACE).counts["delayed_shadow_updates"] == 0
    assert aifs_v2 > 0

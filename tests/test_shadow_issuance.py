from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from threading import Barrier, Event
from uuid import uuid4

import httpx
import pytest
from django.conf import LazySettings
from django.db import connections
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Platform
from pyracast.forecast_method.contract import Member
from pyracast.forecasts.models import CollectionJob
from pyracast.hosted_weather.models import (
    HostedRun,
    HostedRunWithdrawal,
    MorningOpportunity,
    WeatherPurchaseAttempt,
    WithdrawalReplacementState,
)
from pyracast.method_forecasts.gate import gate_run, target_candidates
from pyracast.method_forecasts.models import MethodCheck, MethodSlotJob, SlotPhase, SlotStatus
from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
from pyracast.method_forecasts.runtime import deliver_method_issue
from pyracast.orchestration.delivery_health import delivery_health
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import METHOD_ISSUE, MORNING_WEATHER, register_actors
from pyracast.orchestration.weather_withdrawal import preview_run_withdrawal, withdraw_hosted_run
from pyracast.plants.capacity import StorageSpec, capacity_rows
from pyracast.plants.models import (
    MethodIssue,
    MethodIssueOrigin,
    MethodIssueStatus,
    Plant,
    PlantMethodFacts,
    WithdrawalIssueImpact,
)
from pyracast.regions.models import RegionStatus
from tests.support.domain import System
from tests.support.method_email import issue as seed_issue
from tests.support.method_issues import (
    accept_any_record,
    capacity_of,
    enrol_capacity,
    enroll,
    fake_version,
    neutral_plant,
    recorded_access,
    weather_transport,
)
from tests.support.morning import DAY, MINUTE, hold_run, weather

pytestmark = pytest.mark.django_db(transaction=True)

SHADOW_DAY = date(2026, 12, 20)
MORNING_REF = datetime(2026, 12, 20, 5, 40, tzinfo=UTC)
SHADOW_SLOT = datetime(2026, 12, 20, 10, 15, tzinfo=UTC)
TODAY = SHADOW_DAY
TOMORROW = SHADOW_DAY + DAY
DAY_AFTER = SHADOW_DAY + 2 * DAY
DAYS = (TODAY, TOMORROW, DAY_AFTER)
RUN_00Z = datetime(2026, 12, 20, 0, 0, tzinfo=UTC)
RUN_18Z = datetime(2026, 12, 19, 18, 0, tzinfo=UTC)
PAST_GRACE = datetime(2026, 12, 20, 11, 20, tzinfo=UTC)
POST_MIDNIGHT_CHECK = datetime(2026, 12, 20, 21, 5, tzinfo=UTC)


@dataclass
class ShadowScenario:
    system: System
    plant: Plant
    facts: PlantMethodFacts
    monkeypatch: pytest.MonkeyPatch
    now: datetime = MORNING_REF
    received: list[httpx.Request] = field(default_factory=list, repr=False)

    def set_clock(self, moment: datetime) -> None:
        self.now = moment

    def hold_previous(self) -> None:
        for member in Member:
            for offset in (1, 2, 3):
                slot = MORNING_REF - offset * DAY
                hold_run(member, gate_run(member, slot), slot)

    def cycle(self, at: datetime, *, deliver: bool = True) -> dict[str, list[int]]:
        self.now = at
        broker = StubBroker()
        actors = register_actors(broker)
        for _, operation in phases(actors, at):
            assert not operation().error
        messages = {
            name: [Message.decode(queue.get_nowait()) for _ in range(queue.qsize())]
            for name, queue in broker.queues.items()
        }
        if deliver:
            deliveries: dict[str, Callable[[int], object]] = {
                METHOD_ISSUE.actor: deliver_method_issue,
                MORNING_WEATHER.actor: deliver_morning_opportunity,
            }
            for message in messages[METHOD_ISSUE.queue]:
                deliveries[message.actor_name](message.args[0])
        broker.close()
        return {name: [m.args[0] for m in queue] for name, queue in messages.items()}

    def run_morning(self) -> dict[date, MethodIssue]:
        self.hold_previous()
        self.received = weather_transport(self.monkeypatch, weather)
        self.cycle(MORNING_REF)
        CollectionJob.objects.filter(binding=self.system.binding).update(status="succeeded")
        morning_job = MethodSlotJob.objects.get(plant=self.plant, slot_at=MORNING_REF)
        assert morning_job.status == SlotStatus.SUCCEEDED
        live = {
            row.target_date: row
            for row in MethodIssue.objects.filter(
                plant=self.plant,
                origin=MethodIssueOrigin.LIVE,
                reference_at=MORNING_REF,
                status=MethodIssueStatus.ISSUED,
            )
        }
        assert set(live) == set(DAYS)
        return live

    def forbid_http(self) -> list[httpx.Request]:
        def refuse(request: httpx.Request) -> httpx.Response:
            raise AssertionError(f"Shadow path sent unexpected provider request: {request.url}")

        self.received = weather_transport(self.monkeypatch, refuse)
        return self.received


def _build_scenario(monkeypatch: pytest.MonkeyPatch, settings: LazySettings) -> ShadowScenario:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch, at=MORNING_REF - 4 * DAY)
    CollectionJob.objects.filter(binding=system.binding).update(status="succeeded")
    recorded_access(monkeypatch, settings)
    scenario = ShadowScenario(system, plant, facts, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: scenario.now)
    accept_any_record(monkeypatch)
    fake_version(monkeypatch)
    return scenario


def _seed_00z_ecmwf(
    fetched_at: datetime,
    *,
    members: tuple[Member, ...] = (Member.AIFS025, Member.IFS025),
    version: int = 1,
) -> dict[Member, int]:
    return {member: hold_run(member, RUN_00Z, fetched_at, version=version) for member in members}


def _dispatch_method_only(at: datetime) -> list[int]:
    broker = StubBroker()
    actors = register_actors(broker)
    try:
        outcome = dict(phases(actors, at))["method"]()
        assert not outcome.error
        queue = broker.queues[METHOD_ISSUE.queue]
        messages = [Message.decode(queue.get_nowait()) for _ in range(queue.qsize())]
        return [m.args[0] for m in messages if m.actor_name == METHOD_ISSUE.actor]
    finally:
        broker.close()


def test_shadow_slot_issues_once_across_concurrency_and_duplicate_delivery(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    scenario = _build_scenario(monkeypatch, settings)
    morning_by_day = scenario.run_morning()
    _seed_00z_ecmwf(SHADOW_SLOT - 5 * MINUTE)
    scenario.forbid_http()
    scenario.set_clock(SHADOW_SLOT)

    barrier = Barrier(2)

    def run_dispatch() -> None:
        try:
            barrier.wait(timeout=5)
            _dispatch_method_only(SHADOW_SLOT)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        for future in (pool.submit(run_dispatch), pool.submit(run_dispatch)):
            future.result(timeout=10)

    shadow_jobs = list(
        MethodSlotJob.objects.filter(
            plant=scenario.plant, phase=SlotPhase.SHADOW, slot_at=SHADOW_SLOT
        )
    )
    assert len(shadow_jobs) == 1
    shadow_job = shadow_jobs[0]
    assert delivery_health(PAST_GRACE).counts["delayed_shadow_updates"] == 1

    computing, release_compute = Event(), Event()
    held_once = False

    def hold_first_compute() -> None:
        nonlocal held_once
        if not held_once:
            held_once = True
            computing.set()
            assert release_compute.wait(timeout=5)

    fake_version(monkeypatch, before_return=hold_first_compute)

    def run_worker() -> None:
        try:
            deliver_method_issue(shadow_job.pk)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(run_worker)
        try:
            assert computing.wait(timeout=5)
            deliver_method_issue(shadow_job.pk)
            assert not MethodIssue.objects.filter(
                plant=scenario.plant, origin=MethodIssueOrigin.SHADOW
            ).exists()
        finally:
            release_compute.set()
        first.result(timeout=10)

    # Duplicate delivery after completion must be a no-op.
    deliver_method_issue(shadow_job.pk)

    shadow_job.refresh_from_db()
    assert shadow_job.status == SlotStatus.SUCCEEDED
    assert shadow_job.attempts == 0
    assert not MethodCheck.objects.filter(job=shadow_job).exists()
    assert scenario.received == []
    assert delivery_health(PAST_GRACE).counts["delayed_shadow_updates"] == 0

    shadow_rows = {
        row.target_date: row
        for row in MethodIssue.objects.filter(plant=scenario.plant, origin=MethodIssueOrigin.SHADOW)
    }
    assert set(shadow_rows) == set(DAYS)
    for day, row in shadow_rows.items():
        assert row.reference_at == SHADOW_SLOT
        assert row.slot_at == SHADOW_SLOT
        assert row.status == MethodIssueStatus.ISSUED
        assert row.diagnostics["previous_issue_id"] == morning_by_day[day].pk
        target_runs = row.inputs["target_runs"]
        assert {member.value for member in Member} == set(target_runs)
        for member in Member:
            assert target_runs[member.value]["initialised_at"] == RUN_00Z.isoformat()


def test_shadow_reclaim_after_partial_crash_reuses_frozen_snapshot_without_duplicating_ahead(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    scenario = _build_scenario(monkeypatch, settings)
    scenario.run_morning()
    _seed_00z_ecmwf(SHADOW_SLOT - 5 * MINUTE)
    scenario.forbid_http()
    scenario.set_clock(SHADOW_SLOT)

    _dispatch_method_only(SHADOW_SLOT)
    shadow_job = MethodSlotJob.objects.get(
        plant=scenario.plant, phase=SlotPhase.SHADOW, slot_at=SHADOW_SLOT
    )

    def simulate_crash_before_today_commit() -> None:
        if MethodIssue.objects.filter(
            plant=scenario.plant, origin=MethodIssueOrigin.SHADOW, target_date=TOMORROW
        ).exists():
            MethodSlotJob.objects.filter(pk=shadow_job.pk).update(
                lease_token=uuid4(),
                lease_expires_at=SHADOW_SLOT + 10 * MINUTE,
            )

    fake_version(monkeypatch, before_return=simulate_crash_before_today_commit)
    deliver_method_issue(shadow_job.pk)

    ahead_ids = {
        row.target_date: row.pk
        for row in MethodIssue.objects.filter(plant=scenario.plant, origin=MethodIssueOrigin.SHADOW)
    }
    assert set(ahead_ids) == {TOMORROW, DAY_AFTER}
    shadow_job.refresh_from_db()
    assert shadow_job.status == SlotStatus.RUNNING
    assert shadow_job.check_retry is not None
    assert delivery_health(PAST_GRACE).counts["delayed_shadow_updates"] == 1

    late_run_id = hold_run(Member.AIFS025, RUN_00Z, SHADOW_SLOT + 5 * MINUTE, version=2)
    scenario.set_clock(SHADOW_SLOT + 15 * MINUTE)
    fake_version(monkeypatch)
    deliver_method_issue(shadow_job.pk)

    shadow_job.refresh_from_db()
    assert shadow_job.status == SlotStatus.SUCCEEDED
    assert shadow_job.check_retry is None
    assert delivery_health(PAST_GRACE).counts["delayed_shadow_updates"] == 0
    after_ids = {
        row.target_date: row.pk
        for row in MethodIssue.objects.filter(plant=scenario.plant, origin=MethodIssueOrigin.SHADOW)
    }
    assert set(after_ids) == set(DAYS)
    assert after_ids[TOMORROW] == ahead_ids[TOMORROW]
    assert after_ids[DAY_AFTER] == ahead_ids[DAY_AFTER]
    today_issue = MethodIssue.objects.get(pk=after_ids[TODAY])
    assert late_run_id not in today_issue.inputs["weather_ids"]


def test_shadow_downtime_recovery_uses_slot_cutoff_and_excludes_later_runs(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    scenario = _build_scenario(monkeypatch, settings)
    scenario.run_morning()
    hold_run(Member.AIFS025, RUN_00Z, SHADOW_SLOT - 5 * MINUTE)
    late_ifs_id = hold_run(Member.IFS025, RUN_00Z, datetime(2026, 12, 20, 12, 0, tzinfo=UTC))
    scenario.forbid_http()

    recovery_at = datetime(2026, 12, 20, 14, 0, tzinfo=UTC)
    scenario.set_clock(recovery_at)
    ids = _dispatch_method_only(recovery_at)
    assert len(ids) == 1
    deliver_method_issue(ids[0])

    shadow_job = MethodSlotJob.objects.get(pk=ids[0])
    assert shadow_job.phase == SlotPhase.SHADOW
    assert shadow_job.slot_at == SHADOW_SLOT
    assert shadow_job.status == SlotStatus.SUCCEEDED
    rows = list(MethodIssue.objects.filter(plant=scenario.plant, origin=MethodIssueOrigin.SHADOW))
    assert len(rows) == 3
    for row in rows:
        assert row.inputs["as_of"] == SHADOW_SLOT.isoformat()
        assert late_ifs_id not in row.inputs["weather_ids"]
        assert row.inputs["target_runs"][Member.AIFS025.value]["initialised_at"] == (
            RUN_00Z.isoformat()
        )
        assert row.inputs["target_runs"][Member.IFS025.value]["initialised_at"] == (
            RUN_18Z.isoformat()
        )


def test_shadow_paths_send_zero_provider_http_requests_and_create_no_purchase_records(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    scenario = _build_scenario(monkeypatch, settings)
    scenario.run_morning()
    opps_before = MorningOpportunity.objects.count()
    purchases_before = WeatherPurchaseAttempt.objects.count()
    received = scenario.forbid_http()

    # 1. No-new-run path.
    scenario.set_clock(SHADOW_SLOT)
    ids = _dispatch_method_only(SHADOW_SLOT)
    assert len(ids) == 1
    deliver_method_issue(ids[0])
    assert MethodSlotJob.objects.get(pk=ids[0]).status == SlotStatus.NO_NEW_RUN

    # 2. Retry then succeed path on partial arrival.
    MethodSlotJob.objects.filter(pk=ids[0]).delete()
    hold_run(Member.AIFS025, RUN_00Z, SHADOW_SLOT - 5 * MINUTE)
    ids = _dispatch_method_only(SHADOW_SLOT)
    fake_version(
        monkeypatch, before_return=lambda: (_ for _ in ()).throw(RuntimeError("method boom"))
    )
    deliver_method_issue(ids[0])
    retried = MethodSlotJob.objects.get(pk=ids[0])
    assert retried.status == SlotStatus.RETRY

    scenario.set_clock(retried.available_at)
    fake_version(monkeypatch)
    deliver_method_issue(ids[0])
    assert MethodSlotJob.objects.get(pk=ids[0]).status == SlotStatus.SUCCEEDED

    # 3. Normal issuance path with both 00 UTC ECMWF runs present.
    MethodIssue.objects.filter(plant=scenario.plant, origin=MethodIssueOrigin.SHADOW).delete()
    MethodSlotJob.objects.filter(pk=ids[0]).delete()
    hold_run(Member.IFS025, RUN_00Z, SHADOW_SLOT - 5 * MINUTE)
    scenario.set_clock(SHADOW_SLOT)
    ids = _dispatch_method_only(SHADOW_SLOT)
    deliver_method_issue(ids[0])
    assert MethodSlotJob.objects.get(pk=ids[0]).status == SlotStatus.SUCCEEDED

    # 4. Missing baseline path.
    MethodIssue.objects.filter(plant=scenario.plant).delete()
    MethodSlotJob.objects.filter(pk=ids[0]).delete()
    ids = _dispatch_method_only(SHADOW_SLOT)
    deliver_method_issue(ids[0])
    missing = MethodSlotJob.objects.get(pk=ids[0])
    assert (missing.status, missing.last_error) == (SlotStatus.NO_NEW_RUN, "no_baseline")

    assert received == []
    assert MorningOpportunity.objects.count() == opps_before
    assert WeatherPurchaseAttempt.objects.count() == purchases_before


def test_shadow_no_new_run_same_run_revision_missing_baseline_and_partial_day_after_fallback(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    # Gate contract on day_after at 10:15 UTC keeps yesterday 18 UTC fallback for AIFS/IFS & ICON.
    assert gate_run(Member.IFS025, SHADOW_SLOT) == RUN_00Z
    assert gate_run(Member.AIFS025, SHADOW_SLOT) == RUN_00Z
    assert target_candidates(Member.IFS025, SHADOW_SLOT, DAY_AFTER).ordered == (RUN_00Z, RUN_18Z)
    assert target_candidates(Member.AIFS025, SHADOW_SLOT, DAY_AFTER).ordered == (RUN_00Z, RUN_18Z)
    assert target_candidates(Member.ICON_GLOBAL, SHADOW_SLOT, DAY_AFTER).ordered == (
        RUN_00Z,
        RUN_18Z,
    )
    assert target_candidates(Member.GFS, SHADOW_SLOT, DAY_AFTER).ordered == (RUN_00Z,)

    scenario = _build_scenario(monkeypatch, settings)
    scenario.run_morning()
    scenario.forbid_http()
    scenario.set_clock(SHADOW_SLOT)

    # (a) Neither 00 UTC AIFS nor 00 UTC IFS arrived -> no_new_run, 0 issues, 0 alarms.
    ids = _dispatch_method_only(SHADOW_SLOT)
    assert delivery_health(PAST_GRACE).counts["delayed_shadow_updates"] == 1
    deliver_method_issue(ids[0])
    job = MethodSlotJob.objects.get(pk=ids[0])
    assert (job.status, job.last_error, job.attempts) == (SlotStatus.NO_NEW_RUN, "", 0)
    assert not MethodIssue.objects.filter(
        plant=scenario.plant, origin=MethodIssueOrigin.SHADOW
    ).exists()
    health = delivery_health(PAST_GRACE)
    assert health.counts["delayed_shadow_updates"] == 0
    assert "delayed_shadow_updates" not in health.alarms

    # (b) Same-run version bump (v2 of yesterday 18 UTC AIFS) is not newer -> still no_new_run.
    job.delete()
    hold_run(Member.AIFS025, RUN_18Z, SHADOW_SLOT - 5 * MINUTE, version=2)
    ids = _dispatch_method_only(SHADOW_SLOT)
    deliver_method_issue(ids[0])
    job = MethodSlotJob.objects.get(pk=ids[0])
    assert (job.status, job.last_error) == (SlotStatus.NO_NEW_RUN, "")

    # (d) Partial 00 UTC arrival (AIFS only): issues all 3 days with 18 UTC IFS fallback.
    job.delete()
    hold_run(Member.AIFS025, RUN_00Z, SHADOW_SLOT - 5 * MINUTE)
    ids = _dispatch_method_only(SHADOW_SLOT)
    deliver_method_issue(ids[0])
    job = MethodSlotJob.objects.get(pk=ids[0])
    assert job.status == SlotStatus.SUCCEEDED
    by_day = {
        row.target_date: row
        for row in MethodIssue.objects.filter(plant=scenario.plant, origin=MethodIssueOrigin.SHADOW)
    }
    assert set(by_day) == set(DAYS)
    for day in DAYS:
        runs = by_day[day].inputs["target_runs"]
        assert runs[Member.AIFS025.value]["initialised_at"] == RUN_00Z.isoformat(), day
        assert runs[Member.IFS025.value]["initialised_at"] == RUN_18Z.isoformat(), day

    # (c) Missing baseline (yesterday's live paid issue keeps the plant watched, but today has no
    # morning ISSUED row) -> no_new_run / no_baseline clears delayed_shadow_updates.
    MethodIssue.objects.filter(plant=scenario.plant).delete()
    seed_issue(scenario.facts, TODAY, MORNING_REF - DAY, 10.0)
    job.delete()
    ids = _dispatch_method_only(SHADOW_SLOT)
    assert delivery_health(PAST_GRACE).counts["delayed_shadow_updates"] == 1
    deliver_method_issue(ids[0])
    job = MethodSlotJob.objects.get(pk=ids[0])
    assert (job.status, job.last_error) == (SlotStatus.NO_NEW_RUN, "no_baseline")
    assert not MethodIssue.objects.filter(
        plant=scenario.plant, origin=MethodIssueOrigin.SHADOW
    ).exists()
    assert delivery_health(PAST_GRACE).counts["delayed_shadow_updates"] == 0


def test_shadow_withdrawal_race_midnight_expiry_and_region_change(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    scenario = _build_scenario(monkeypatch, settings)
    scenario.run_morning()
    seeded = _seed_00z_ecmwf(SHADOW_SLOT - 5 * MINUTE)
    scenario.forbid_http()
    scenario.set_clock(SHADOW_SLOT)

    # (a) Withdrawal during compute prunes withdrawn run without admitting post-10:15 replacement.
    ids = _dispatch_method_only(SHADOW_SLOT)
    assert len(ids) == 1
    withdrawn_once = False
    post_slot_ifs_id: int | None = None

    def withdraw_ifs_mid_compute() -> None:
        nonlocal withdrawn_once, post_slot_ifs_id
        if not withdrawn_once:
            withdrawn_once = True
            at = SHADOW_SLOT + MINUTE
            scenario.set_clock(at)
            HostedRunWithdrawal.objects.create(
                run_id=seeded[Member.IFS025],
                withdrawn_at=at,
                actor=scenario.system.admin,
                reason="Corrupted grid",
                replacement_state=WithdrawalReplacementState.NO_FEED,
            )
            post_slot_ifs_id = hold_run(Member.IFS025, RUN_00Z, at, version=2)

    fake_version(monkeypatch, before_return=withdraw_ifs_mid_compute)
    deliver_method_issue(ids[0])

    job = MethodSlotJob.objects.get(pk=ids[0])
    assert job.status == SlotStatus.SUCCEEDED
    shadow_rows = list(
        MethodIssue.objects.filter(plant=scenario.plant, origin=MethodIssueOrigin.SHADOW)
    )
    assert len(shadow_rows) == 3
    for row in shadow_rows:
        assert seeded[Member.IFS025] not in row.inputs["weather_ids"]
        assert post_slot_ifs_id not in row.inputs["weather_ids"]
        assert row.inputs["target_runs"][Member.AIFS025.value]["initialised_at"] == (
            RUN_00Z.isoformat()
        )
        assert row.inputs["target_runs"][Member.IFS025.value]["initialised_at"] == (
            RUN_18Z.isoformat()
        )

    # (b) Withdrawing a run used by committed shadow issues leaves shadow rows intact, creates
    # zero WithdrawalIssueImpact rows for shadow and does not alter preview tokens/impacts.
    aifs_run_id = seeded[Member.AIFS025]
    withdraw_at = SHADOW_SLOT + 10 * MINUTE
    scenario.set_clock(withdraw_at)
    access = Platform(scenario.system.admin)
    preview_with_shadow = preview_run_withdrawal(access, aifs_run_id, now=withdraw_at)
    assert not any(
        impact.issue_origin == MethodIssueOrigin.SHADOW for impact in preview_with_shadow.impacts
    )
    withdraw_hosted_run(
        access,
        aifs_run_id,
        reason="Delayed quality issue",
        preview_token=preview_with_shadow.token,
        now=withdraw_at,
    )
    assert (
        MethodIssue.objects.filter(plant=scenario.plant, origin=MethodIssueOrigin.SHADOW).count()
        == 3
    )
    assert not WithdrawalIssueImpact.objects.filter(
        withdrawal_id=aifs_run_id, issue_origin=MethodIssueOrigin.SHADOW
    ).exists()

    # (c) Midnight expiry: open job swept stale/superseded at 21:00 UTC, and in-flight worker at
    # 21:00:01 commits nothing.
    MethodIssue.objects.filter(plant=scenario.plant, origin=MethodIssueOrigin.SHADOW).delete()
    job.delete()
    scenario.set_clock(SHADOW_SLOT)
    _dispatch_method_only(SHADOW_SLOT)
    midnight_job = MethodSlotJob.objects.get(
        plant=scenario.plant, phase=SlotPhase.SHADOW, slot_at=SHADOW_SLOT
    )
    midnight = datetime(2026, 12, 20, 21, 0, tzinfo=UTC)
    scenario.set_clock(midnight)
    _dispatch_method_only(midnight)
    midnight_job.refresh_from_db()
    assert (midnight_job.status, midnight_job.last_error) == (SlotStatus.STALE, "superseded")
    assert delivery_health(POST_MIDNIGHT_CHECK).counts["delayed_shadow_updates"] == 1

    midnight_job.delete()
    hold_run(Member.AIFS025, RUN_00Z, SHADOW_SLOT - 5 * MINUTE, version=3)
    almost_midnight = datetime(2026, 12, 20, 20, 59, tzinfo=UTC)
    scenario.set_clock(almost_midnight)
    ids = _dispatch_method_only(almost_midnight)
    fake_version(
        monkeypatch,
        before_return=lambda: scenario.set_clock(datetime(2026, 12, 20, 21, 0, 1, tzinfo=UTC)),
    )
    deliver_method_issue(ids[0])
    inflight_job = MethodSlotJob.objects.get(pk=ids[0])
    assert (inflight_job.status, inflight_job.last_error) == (SlotStatus.STALE, "superseded")
    assert not MethodIssue.objects.filter(
        plant=scenario.plant, origin=MethodIssueOrigin.SHADOW
    ).exists()
    assert delivery_health(POST_MIDNIGHT_CHECK).counts["delayed_shadow_updates"] == 1

    # (d) Region revision bump or pending status marks the shadow job stale/region_changed.
    inflight_job.delete()
    scenario.set_clock(SHADOW_SLOT)
    ids = _dispatch_method_only(SHADOW_SLOT)
    scenario.system.region.revision += 1
    scenario.system.region.save(update_fields=("revision",))
    fake_version(monkeypatch)
    deliver_method_issue(ids[0])
    rev_job = MethodSlotJob.objects.get(pk=ids[0])
    assert (rev_job.status, rev_job.last_error) == (SlotStatus.STALE, "region_changed")
    assert not MethodIssue.objects.filter(
        plant=scenario.plant, origin=MethodIssueOrigin.SHADOW
    ).exists()

    rev_job.delete()
    scenario.system.region.revision -= 1
    scenario.system.region.save(update_fields=("revision",))
    ids = _dispatch_method_only(SHADOW_SLOT)
    scenario.system.region.status = RegionStatus.PENDING
    scenario.system.region.save(update_fields=("status",))
    deliver_method_issue(ids[0])
    changed_job = MethodSlotJob.objects.get(pk=ids[0])
    assert (changed_job.status, changed_job.last_error) == (SlotStatus.STALE, "region_changed")
    assert not MethodIssue.objects.filter(
        plant=scenario.plant, origin=MethodIssueOrigin.SHADOW
    ).exists()


def test_shadow_downtime_withdrawal_of_only_newer_run_ends_no_new_run(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    scenario = _build_scenario(monkeypatch, settings)
    scenario.run_morning()
    aifs_id = hold_run(Member.AIFS025, RUN_00Z, SHADOW_SLOT - 5 * MINUTE)
    HostedRunWithdrawal.objects.create(
        run_id=aifs_id,
        withdrawn_at=SHADOW_SLOT + MINUTE,
        actor=scenario.system.admin,
        reason="Withdrawn before recovery",
        replacement_state=WithdrawalReplacementState.NO_FEED,
    )
    hold_run(Member.AIFS025, RUN_00Z, SHADOW_SLOT + 5 * MINUTE, version=2)
    scenario.forbid_http()

    recovery_at = datetime(2026, 12, 20, 14, 0, tzinfo=UTC)
    scenario.set_clock(recovery_at)
    ids = _dispatch_method_only(recovery_at)
    assert len(ids) == 1
    deliver_method_issue(ids[0])

    job = MethodSlotJob.objects.get(pk=ids[0])
    assert (job.status, job.last_error) == (SlotStatus.NO_NEW_RUN, "")
    assert not MethodIssue.objects.filter(
        plant=scenario.plant, origin=MethodIssueOrigin.SHADOW
    ).exists()
    assert HostedRun.objects.filter(pk=aifs_id).exists()


def test_an_internal_update_skips_only_the_day_that_cannot_be_computed(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    scenario = _build_scenario(monkeypatch, settings)
    scenario.run_morning()
    rows = capacity_rows(capacity_of(scenario.plant))
    battery = replace(rows[-1], entry=3, first_day=DAY_AFTER, storage=StorageSpec(present=True))
    enrol_capacity(scenario.plant, scenario.system.admin, MORNING_REF, (*rows, battery))
    scenario.forbid_http()
    scenario.set_clock(SHADOW_SLOT)
    _seed_00z_ecmwf(SHADOW_SLOT - 5 * MINUTE)
    (job_id,) = _dispatch_method_only(SHADOW_SLOT)
    deliver_method_issue(job_id)

    assert MethodSlotJob.objects.get(pk=job_id).status == SlotStatus.SUCCEEDED
    internal = MethodIssue.objects.filter(origin=MethodIssueOrigin.SHADOW)
    assert {row.target_date: row.status for row in internal} == dict.fromkeys(
        (TODAY, TOMORROW), "issued"
    )

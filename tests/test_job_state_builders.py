from datetime import datetime, timedelta

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from pyracast.epias import EpiasError
from pyracast.metering.collection_controls import set_collection_active
from pyracast.metering.collection_models import (
    CallKind,
    Coverage,
    MeterCollection,
    MeterPeriod,
    MeterRequirement,
    MeterTransmission,
    Outcome,
    RequirementState,
)
from pyracast.metering.market_admission import reserve
from pyracast.metering.market_priority import DISCOVERY, METER, PLAN
from pyracast.metering.models import (
    EpiasJobError,
    EpiasJobStatus,
    EpiasSourceKind,
    MarketAccount,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_schedule_discovery import enqueue_discovery
from pyracast.metering.official_schedule_scheduler import DAY, queue_official_schedule_backfill
from pyracast.metering.official_schedules import revoke_official_schedule
from pyracast.plants.models import Plant
from tests.support.domain import NOW, System
from tests.support.job_states import (
    _next_market_dispatch,
    await_official_schedule_publication,
    complete_meter_requirement,
    complete_meter_requirements,
    fail_meter_requirement,
    fail_meter_requirements,
    succeed_official_schedule_job,
    succeed_schedule_discovery_job,
    supersede_official_schedule_job,
)
from tests.support.metering import connect
from tests.support.official_schedule_jobs import TODAY, JobProvider, manual_mapping
from tests.support.official_schedule_jobs import setup as setup

pytestmark = pytest.mark.django_db(transaction=True)

HOUR = timedelta(hours=1)


def _meter_req(
    *,
    eic: str = "40X000000000001R",
    plant_id: int = 7,
    day_offset: int = 1,
    now: datetime = NOW,
    available_at: datetime | None = None,
    retry_until: datetime | None = None,
    background: bool = False,
    reason: str = "nightly",
    check_key: str | None = None,
) -> MeterRequirement:
    day = TODAY - timedelta(days=day_offset)
    feed, _ = MeterCollection.objects.get_or_create(
        eic=eic,
        provider_plant_id=plant_id,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        defaults={"opened_at": now},
    )
    period, _ = MeterPeriod.objects.get_or_create(
        collection=feed,
        period_start=day,
        period_end=day,
    )
    return MeterRequirement.objects.create(
        period=period,
        scheduled_for=now,
        available_at=available_at or now,
        retry_until=retry_until,
        background=background,
        reason=reason,
        check_key=check_key or f"{reason}:{day}:{period.meterrequirement_set.count()}",
    )


def _probe_reserve(
    now: datetime,
    *,
    background_meter_id: int | None = None,
    extra_live_due: object = None,
) -> tuple[str, int] | None:
    with transaction.atomic():
        chosen = reserve(
            now,
            background_meter_id=background_meter_id,
            extra_live_due=extra_live_due if callable(extra_live_due) else None,
        )
        transaction.set_rollback(True)
    return chosen


def test_meter_requirement_builders_prove_state_transmissions_and_batch_draining() -> None:
    first = _meter_req(day_offset=2)
    second = _meter_req(day_offset=3)

    done = complete_meter_requirement(
        first,
        now=NOW,
        competing=[(METER, second.pk)],
        expect_next=(METER, second.pk),
    )
    assert done.status == RequirementState.COMPLETE
    assert done.lease_token is None
    assert done.lease_expires_at is None
    assert done.receipt_id is not None
    assert done.period.coverage_state == Coverage.COMPLETE

    failed = fail_meter_requirement(
        second,
        now=NOW,
        mode="sent_failure",
        competing=(),
        expect_next=None,
    )
    assert failed.status == RequirementState.FAILED
    assert failed.lease_token is None
    assert failed.lease_expires_at is None
    assert MeterTransmission.objects.filter(
        requirement=failed, generation=failed.generation, status="settled"
    ).exists()

    expired = _meter_req(day_offset=4, retry_until=NOW)
    expired = fail_meter_requirement(
        expired,
        now=NOW,
        mode="unsent_expiry",
        competing=(),
        expect_next=None,
    )
    assert expired.status == RequirementState.FAILED
    assert expired.last_error == "retry_window_expired"
    assert not (
        MeterTransmission.objects.filter(
            requirement=expired, call_kind=CallKind.PAGE, armed_at__isnull=False
        )
        .exclude(outcome_code__in=(Outcome.RATE_LIMITED, Outcome.MISSING, Outcome.REJECTED))
        .exists()
    )

    batch_fg = _meter_req(day_offset=5, background=False)
    batch_bg = _meter_req(day_offset=6, background=True)
    completed_batch = complete_meter_requirements(
        [batch_bg, batch_fg],
        now=NOW,
        competing=(),
        expect_next=None,
        extra_live_due=lambda *_: False,
    )
    assert [row.status for row in completed_batch] == [
        RequirementState.COMPLETE,
        RequirementState.COMPLETE,
    ]

    fail_a = _meter_req(day_offset=7, background=False)
    fail_b = _meter_req(day_offset=8, background=True)
    failed_batch = fail_meter_requirements(
        [fail_b, fail_a],
        now=NOW,
        mode="sent_failure",
        competing=(),
        expect_next=None,
        extra_live_due=lambda *_: False,
    )
    assert [row.status for row in failed_batch] == [
        RequirementState.FAILED,
        RequirementState.FAILED,
    ]

    exp_a = _meter_req(day_offset=9, retry_until=NOW)
    exp_b = _meter_req(day_offset=10, retry_until=NOW)
    expired_batch = fail_meter_requirements(
        [exp_a, exp_b],
        now=NOW,
        mode="unsent_expiry",
        competing=(),
        expect_next=None,
    )
    assert [row.last_error for row in expired_batch] == [
        "retry_window_expired",
        "retry_window_expired",
    ]


def test_official_schedule_and_discovery_builders_prove_happy_paths(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _provider = setup
    mapping = manual_mapping(system, plant)
    day_ok = TODAY - DAY
    day_sup = TODAY - 2 * DAY
    day_unpub = TODAY - 5 * DAY
    day_partial = TODAY - 6 * DAY

    ok_job = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=day_ok, available_at=NOW
    )
    ok_job = succeed_official_schedule_job(ok_job, now=NOW, competing=(), expect_next=None)
    assert (ok_job.status, ok_job.lease_token, ok_job.lease_expires_at, ok_job.last_error) == (
        EpiasJobStatus.SUCCEEDED,
        None,
        None,
        "",
    )

    unpub = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=day_unpub, available_at=NOW - 2 * HOUR
    )
    unpub = await_official_schedule_publication(
        unpub, now=NOW, partial=False, competing=(), expect_next=None
    )
    assert (unpub.status, unpub.last_error, unpub.lease_token, unpub.attempts) == (
        EpiasJobStatus.AWAITING_PUBLICATION,
        EpiasJobError.UNPUBLISHED_DATA,
        None,
        3,
    )

    part = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=day_partial, available_at=NOW - 2 * HOUR
    )
    part = await_official_schedule_publication(
        part, now=NOW, partial=True, competing=(), expect_next=None
    )
    assert (part.status, part.last_error, part.lease_token) == (
        EpiasJobStatus.AWAITING_PUBLICATION,
        EpiasJobError.PARTIAL_DATA,
        None,
    )

    daily_deadline = NOW - 2 * HOUR
    daily_await = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY - 4 * DAY,
        available_at=daily_deadline - 2 * HOUR,
        retry_until=daily_deadline,
    )
    daily_await = await_official_schedule_publication(
        daily_await, now=NOW, partial=False, competing=(), expect_next=None
    )
    assert daily_await.status == EpiasJobStatus.AWAITING_PUBLICATION
    assert daily_await.last_error == EpiasJobError.UNPUBLISHED_DATA
    assert daily_await.attempts <= 6

    sup_job = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=day_sup, available_at=NOW
    )
    revoke_official_schedule(mapping.pk, actor=system.admin)
    sup_job = supersede_official_schedule_job(sup_job, now=NOW, competing=(), expect_next=None)
    assert (sup_job.status, sup_job.lease_token, sup_job.lease_expires_at) == (
        EpiasJobStatus.SUPERSEDED,
        None,
        None,
    )

    connect(plant, system.admin)
    enqueue_discovery(NOW)
    discovery = ScheduleDiscoveryJob.objects.get()
    discovery = succeed_schedule_discovery_job(discovery, now=NOW, competing=(), expect_next=None)
    assert (
        discovery.status,
        discovery.lease_token,
        discovery.lease_expires_at,
        discovery.last_error,
    ) == (EpiasJobStatus.SUCCEEDED, None, None, "")
    assert OfficialScheduleMapping.objects.filter(plant=plant, revoked_at__isnull=True).exists()


def test_competing_and_dispatch_context_proofs_match_reserve_across_account_states() -> None:
    req = _meter_req(day_offset=1)
    bg = _meter_req(day_offset=2, background=True)

    # Background-only work: invisible without background_meter_id, visible with it when allowed.
    complete_meter_requirement(req, now=NOW, competing=(), expect_next=None)
    assert _next_market_dispatch(NOW) == _probe_reserve(NOW)
    assert _next_market_dispatch(
        NOW, background_meter_id=bg.pk, extra_live_due=lambda *_: False
    ) == (
        METER,
        bg.pk,
    )
    assert _next_market_dispatch(
        NOW, background_meter_id=bg.pk, extra_live_due=lambda *_: False
    ) == _probe_reserve(NOW, background_meter_id=bg.pk, extra_live_due=lambda *_: False)

    # When extra_live_due blocks history, background_meter_id is not eligible.
    req2 = _meter_req(day_offset=3)
    complete_meter_requirement(
        req2,
        now=NOW,
        competing=(),
        expect_next=None,
        background_meter_id=bg.pk,
        extra_live_due=lambda *_: True,
    )
    assert _next_market_dispatch(
        NOW, background_meter_id=bg.pk, extra_live_due=lambda *_: True
    ) == _probe_reserve(NOW, background_meter_id=bg.pk, extra_live_due=lambda *_: True)

    # With background_meter_id and history allowed, competing and expect_next require bg.
    req3 = _meter_req(day_offset=4)
    complete_meter_requirement(
        req3,
        now=NOW,
        competing=[(METER, bg.pk)],
        expect_next=(METER, bg.pk),
        background_meter_id=bg.pk,
        extra_live_due=lambda *_: False,
    )

    # Unexpected eligible competitor fails naming state.
    req4 = _meter_req(day_offset=5)
    competitor = _meter_req(day_offset=6)
    with pytest.raises(AssertionError, match=RequirementState.COMPLETE):
        complete_meter_requirement(req4, now=NOW, competing=(), expect_next=None)
    req4.refresh_from_db()
    assert req4.status == RequirementState.COMPLETE

    # Requested non-eligible competitor fails naming state.
    future_req = _meter_req(day_offset=7, available_at=NOW + HOUR)
    with pytest.raises(AssertionError, match=RequirementState.FAILED):
        fail_meter_requirement(
            competitor,
            now=NOW,
            competing=[(METER, future_req.pk)],
            expect_next=None,
        )
    competitor.refresh_from_db()
    assert competitor.status == RequirementState.FAILED

    # Held reservation: expect_next=None passes, expect_next=(METER, next_fg.pk) fails.
    next_fg = _meter_req(day_offset=8)
    MarketAccount.objects.update_or_create(
        pk=1, defaults={"kind": PLAN, "work_id": 999, "reserved_until": NOW + HOUR}
    )
    assert _next_market_dispatch(NOW) is None
    assert _probe_reserve(NOW) is None
    req_for_res = _meter_req(day_offset=9, retry_until=NOW)
    fail_meter_requirement(
        req_for_res,
        now=NOW,
        mode="unsent_expiry",
        competing=[(METER, next_fg.pk)],
        expect_next=None,
    )
    req_for_res2 = _meter_req(day_offset=10, retry_until=NOW)
    with pytest.raises(AssertionError, match=RequirementState.FAILED):
        fail_meter_requirement(
            req_for_res2,
            now=NOW,
            mode="unsent_expiry",
            competing=[(METER, next_fg.pk)],
            expect_next=(METER, next_fg.pk),
        )

    # Provider pause: expect_next=None passes, expect_next=(METER, next_fg.pk) fails.
    MarketAccount.objects.filter(pk=1).update(reserved_until=None, provider_pause_until=NOW + HOUR)
    assert _next_market_dispatch(NOW) is None
    assert _probe_reserve(NOW) is None
    req_for_pause = _meter_req(day_offset=11, retry_until=NOW)
    fail_meter_requirement(
        req_for_pause,
        now=NOW,
        mode="unsent_expiry",
        competing=[(METER, next_fg.pk)],
        expect_next=None,
    )
    req_for_pause2 = _meter_req(day_offset=12, retry_until=NOW)
    with pytest.raises(AssertionError, match=RequirementState.FAILED):
        fail_meter_requirement(
            req_for_pause2,
            now=NOW,
            mode="unsent_expiry",
            competing=[(METER, next_fg.pk)],
            expect_next=(METER, next_fg.pk),
        )


def test_transition_refusal_leaves_row_untouched_while_postcondition_failure_keeps_commit(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _provider = setup

    # Future available_at refuses without mutating the row.
    future_meter = _meter_req(day_offset=1, available_at=NOW + HOUR)
    with pytest.raises(AssertionError, match=RequirementState.COMPLETE):
        complete_meter_requirement(future_meter, now=NOW, competing=(), expect_next=None)
    future_meter.refresh_from_db()
    assert (future_meter.status, future_meter.attempts, future_meter.lease_token) == (
        RequirementState.PENDING,
        0,
        None,
    )

    # Stopped feed refuses without mutating the row.
    stopped_feed = MeterCollection.objects.create(
        eic="40X000000000002R",
        provider_plant_id=9,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        opened_at=NOW,
    )
    set_collection_active(
        system.admin.pk,
        stopped_feed.pk,
        active=False,
        expected_version=stopped_feed.state_version,
        reason="Verify stopped feed refusal",
    )
    stopped_req = _meter_req(eic="40X000000000002R", plant_id=9, day_offset=2)
    with pytest.raises(AssertionError, match=RequirementState.COMPLETE):
        complete_meter_requirement(stopped_req, now=NOW, competing=(), expect_next=None)
    stopped_req.refresh_from_db()
    assert (stopped_req.status, stopped_req.attempts, stopped_req.lease_token) == (
        RequirementState.PENDING,
        0,
        None,
    )

    # unsent_expiry rejects error argument and refuses when retry_until > now.
    open_retry = _meter_req(day_offset=3, retry_until=NOW + HOUR)
    with pytest.raises(ValueError, match="error"):
        fail_meter_requirement(
            open_retry,
            now=NOW,
            mode="unsent_expiry",
            error=EpiasError("epias_request_failed", retryable=False),
            competing=(),
            expect_next=None,
        )
    with pytest.raises(AssertionError, match=RequirementState.FAILED):
        fail_meter_requirement(
            open_retry,
            now=NOW,
            mode="unsent_expiry",
            competing=(),
            expect_next=None,
        )
    open_retry.refresh_from_db()
    assert (open_retry.status, open_retry.attempts, open_retry.lease_token) == (
        RequirementState.PENDING,
        0,
        None,
    )

    # Batch helper refuses immediately when non-target higher-priority work leads.
    target_bg = _meter_req(day_offset=4, background=True)
    with pytest.raises(AssertionError, match=RequirementState.COMPLETE):
        complete_meter_requirements([target_bg], now=NOW, competing=(), expect_next=None)
    target_bg.refresh_from_db()
    assert (target_bg.status, target_bg.attempts, target_bg.lease_token) == (
        RequirementState.PENDING,
        0,
        None,
    )
    open_retry.delete()
    target_bg.delete()

    # OfficialScheduleJob refusals: future date, active mapping, and open retry_until.
    mapping = manual_mapping(system, plant)
    future_plan = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=TODAY + DAY, available_at=NOW
    )
    with pytest.raises(AssertionError, match=EpiasJobStatus.SUCCEEDED):
        succeed_official_schedule_job(future_plan, now=NOW, competing=(), expect_next=None)
    future_plan.refresh_from_db()
    assert (future_plan.status, future_plan.attempts, future_plan.lease_token) == (
        EpiasJobStatus.PENDING,
        0,
        None,
    )
    future_plan.delete()

    active_plan = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=TODAY - DAY, available_at=NOW
    )
    with pytest.raises(AssertionError, match=EpiasJobStatus.SUPERSEDED):
        supersede_official_schedule_job(active_plan, now=NOW, competing=(), expect_next=None)
    active_plan.refresh_from_db()
    assert (active_plan.status, active_plan.attempts, active_plan.lease_token) == (
        EpiasJobStatus.PENDING,
        0,
        None,
    )

    open_daily = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY,
        available_at=NOW,
        retry_until=NOW + HOUR,
    )
    with pytest.raises(AssertionError, match=EpiasJobStatus.AWAITING_PUBLICATION):
        await_official_schedule_publication(open_daily, now=NOW, competing=(), expect_next=None)
    open_daily.refresh_from_db()
    assert (open_daily.status, open_daily.attempts, open_daily.lease_token) == (
        EpiasJobStatus.PENDING,
        0,
        None,
    )
    open_daily.delete()

    # Committed postcondition mismatch: row commits to target state and raises naming state.
    with pytest.raises(AssertionError, match=EpiasJobStatus.SUCCEEDED):
        succeed_official_schedule_job(
            active_plan,
            now=NOW,
            competing=(),
            expect_next=(DISCOVERY, 999),
        )
    active_plan.refresh_from_db()
    assert active_plan.status == EpiasJobStatus.SUCCEEDED


def test_single_row_builder_query_budgets_stay_bounded(
    setup: tuple[System, Plant, JobProvider],
) -> None:
    system, plant, _provider = setup

    req_complete = _meter_req(day_offset=1)
    with CaptureQueriesContext(connection) as q_complete:
        complete_meter_requirement(req_complete, now=NOW, competing=(), expect_next=None)
    assert len(q_complete) <= 130

    req_fail = _meter_req(day_offset=2)
    with CaptureQueriesContext(connection) as q_fail:
        fail_meter_requirement(
            req_fail, now=NOW, mode="sent_failure", competing=(), expect_next=None
        )
    assert len(q_fail) <= 115

    req_expire = _meter_req(day_offset=3, retry_until=NOW)
    with CaptureQueriesContext(connection) as q_expire:
        fail_meter_requirement(
            req_expire, now=NOW, mode="unsent_expiry", competing=(), expect_next=None
        )
    assert len(q_expire) <= 50

    mapping = manual_mapping(system, plant)
    queue_official_schedule_backfill(
        system.admin, plant.pk, TODAY - 5 * DAY, TODAY - 5 * DAY, now=NOW - 2 * HOUR
    )
    await_job = OfficialScheduleJob.objects.get(mapping=mapping, target_date=TODAY - 5 * DAY)
    with CaptureQueriesContext(connection) as q_await:
        await_official_schedule_publication(await_job, now=NOW, competing=(), expect_next=None)
    assert len(q_await) <= 320

    ok_job = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=TODAY - DAY, available_at=NOW
    )
    with CaptureQueriesContext(connection) as q_ok:
        succeed_official_schedule_job(ok_job, now=NOW, competing=(), expect_next=None)
    assert len(q_ok) <= 180

    sup_job = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=TODAY - 2 * DAY, available_at=NOW
    )
    revoke_official_schedule(mapping.pk, actor=system.admin)
    with CaptureQueriesContext(connection) as q_sup:
        supersede_official_schedule_job(sup_job, now=NOW, competing=(), expect_next=None)
    assert len(q_sup) <= 90

    connect(plant, system.admin)
    enqueue_discovery(NOW)
    discovery = ScheduleDiscoveryJob.objects.get()
    with CaptureQueriesContext(connection) as q_disc:
        succeed_schedule_discovery_job(discovery, now=NOW, competing=(), expect_next=None)
    assert len(q_disc) <= 240

from collections import Counter
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from django.apps import apps
from django.core.management import call_command
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.models import Tenant
from pyracast.epias import (
    BASE_URL,
    TIMEZONE,
    EpiasDay,
    EpiasError,
    EpiasPlant,
    EpiasReading,
)
from pyracast.metering import official_schedules, period_store
from pyracast.metering.collection_controls import set_collection_active
from pyracast.metering.collection_models import (
    CallKind,
    Coverage,
    Fault,
    MeterCollection,
    MeterIncident,
    MeterPeriod,
    MeterRequirement,
    MeterSubscription,
    MeterTransmission,
    Outcome,
    RequirementState,
)
from pyracast.metering.directory_models import (
    DirectoryHead,
    DirectoryRefresh,
    DirectoryRefreshStatus,
    DirectoryScope,
)
from pyracast.metering.market_admission import reserve
from pyracast.metering.market_directory import _publish as publish_directory
from pyracast.metering.market_directory import _validated as validate_directory
from pyracast.metering.market_priority import (
    DIRECTORY,
    DISCOVERY,
    METER,
    PLAN,
    PUBLICATION,
    leading,
)
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnectionRevision,
    EpiasJobError,
    EpiasJobStatus,
    EpiasSourceKind,
    MarketAccount,
    MeterEdition,
    MeterPublication,
    MeterReceipt,
    MeterRequest,
    MeterSend,
    OfficialRequest,
    OfficialResource,
    OfficialScheduleJob,
    OfficialScheduleMapping,
    ScheduleDiscoveryJob,
)
from pyracast.metering.official_publication_models import OfficialProduct, OfficialPurpose
from pyracast.metering.official_schedule_discovery import enqueue_discovery
from pyracast.metering.official_schedule_scheduler import DAY, queue_official_schedule_backfill
from pyracast.metering.official_schedules import revoke_official_schedule
from pyracast.metering.period_store import PlatformMeterStore
from pyracast.metering.periods import withdraw_meter_edition
from pyracast.plants.models import Plant
from tests.support.domain import NOW, System
from tests.support.job_states import (
    MarketWork,
    _eligible_market_work,
    _next_market_dispatch,
    await_official_schedule_publication,
    complete_meter_requirement,
    complete_meter_requirements,
    fail_meter_requirement,
    fail_meter_requirements,
    seed_completed_meter_history,
    succeed_official_schedule_job,
    succeed_schedule_discovery_job,
    supersede_official_schedule_job,
)
from tests.support.meter_acquisition import Fetcher
from tests.support.metering import connect
from tests.support.official_schedule_jobs import TODAY, JobProvider, manual_mapping
from tests.support.official_schedule_jobs import setup as setup
from tests.support.plant_operations import make_plant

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
    fetch_calls: Counter[str] = Counter()

    def counting_fetch(_plant: EpiasPlant, _day: date) -> EpiasDay:
        fetch_calls["fetch"] += 1
        raise AssertionError("Refused meter builder must never call fetch")

    # Future available_at refuses without mutating the row or calling the provider.
    future_meter = _meter_req(day_offset=1, available_at=NOW + HOUR)
    before = MeterRequirement.objects.filter(pk=future_meter.pk).values().get()
    with pytest.raises(AssertionError, match=RequirementState.COMPLETE):
        complete_meter_requirement(
            future_meter, now=NOW, fetch=counting_fetch, competing=(), expect_next=None
        )
    assert MeterRequirement.objects.filter(pk=future_meter.pk).values().get() == before
    assert fetch_calls["fetch"] == 0

    # Stopped feed refuses without mutating the row or calling the provider.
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
    before = MeterRequirement.objects.filter(pk=stopped_req.pk).values().get()
    with pytest.raises(AssertionError, match=RequirementState.COMPLETE):
        complete_meter_requirement(
            stopped_req, now=NOW, fetch=counting_fetch, competing=(), expect_next=None
        )
    assert MeterRequirement.objects.filter(pk=stopped_req.pk).values().get() == before
    assert fetch_calls["fetch"] == 0

    # unsent_expiry rejects error argument and refuses when retry_until > now.
    open_retry = _meter_req(day_offset=3, retry_until=NOW + HOUR)
    before = MeterRequirement.objects.filter(pk=open_retry.pk).values().get()
    with pytest.raises(ValueError, match="error"):
        fail_meter_requirement(
            open_retry,
            now=NOW,
            mode="unsent_expiry",
            error=EpiasError("epias_request_failed", retryable=False),
            competing=(),
            expect_next=None,
        )
    assert MeterRequirement.objects.filter(pk=open_retry.pk).values().get() == before
    with pytest.raises(AssertionError, match=RequirementState.FAILED):
        fail_meter_requirement(
            open_retry,
            now=NOW,
            mode="unsent_expiry",
            competing=(),
            expect_next=None,
        )
    assert MeterRequirement.objects.filter(pk=open_retry.pk).values().get() == before

    # Batch helper refuses immediately when non-target higher-priority work leads.
    target_bg = _meter_req(day_offset=4, background=True)
    before = MeterRequirement.objects.filter(pk=target_bg.pk).values().get()
    with pytest.raises(AssertionError, match=RequirementState.COMPLETE):
        complete_meter_requirements(
            [target_bg], now=NOW, fetch=counting_fetch, competing=(), expect_next=None
        )
    assert MeterRequirement.objects.filter(pk=target_bg.pk).values().get() == before
    assert fetch_calls["fetch"] == 0
    open_retry.delete()
    target_bg.delete()

    # OfficialScheduleJob refusals: future date, active mapping, and open retry_until.
    mapping = manual_mapping(system, plant)
    counting_provider = JobProvider()
    future_plan = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=TODAY + DAY, available_at=NOW
    )
    before_plan = OfficialScheduleJob.objects.filter(pk=future_plan.pk).values().get()
    with pytest.raises(AssertionError, match=EpiasJobStatus.SUCCEEDED):
        succeed_official_schedule_job(
            future_plan, now=NOW, provider=counting_provider, competing=(), expect_next=None
        )
    assert OfficialScheduleJob.objects.filter(pk=future_plan.pk).values().get() == before_plan
    assert counting_provider.calls == []
    future_plan.delete()

    active_plan = OfficialScheduleJob.objects.create(
        mapping=mapping, target_date=TODAY - DAY, available_at=NOW
    )
    before_plan = OfficialScheduleJob.objects.filter(pk=active_plan.pk).values().get()
    with pytest.raises(AssertionError, match=EpiasJobStatus.SUPERSEDED):
        supersede_official_schedule_job(active_plan, now=NOW, competing=(), expect_next=None)
    assert OfficialScheduleJob.objects.filter(pk=active_plan.pk).values().get() == before_plan

    open_daily = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=TODAY,
        available_at=NOW,
        retry_until=NOW + HOUR,
    )
    before_plan = OfficialScheduleJob.objects.filter(pk=open_daily.pk).values().get()
    with pytest.raises(AssertionError, match=EpiasJobStatus.AWAITING_PUBLICATION):
        await_official_schedule_publication(
            open_daily, now=NOW, provider=counting_provider, competing=(), expect_next=None
        )
    assert OfficialScheduleJob.objects.filter(pk=open_daily.pk).values().get() == before_plan
    assert counting_provider.calls == []
    open_daily.delete()

    # ScheduleDiscoveryJob refusal: future available_at leaves row untouched and makes zero calls.
    link = connect(plant, system.admin)
    revision = EpiasConnectionRevision.objects.get(connection=link)
    future_discovery = ScheduleDiscoveryJob.objects.create(
        connection_revision=revision, available_at=NOW + HOUR
    )
    before_disc = ScheduleDiscoveryJob.objects.filter(pk=future_discovery.pk).values().get()
    with pytest.raises(AssertionError, match=EpiasJobStatus.SUCCEEDED):
        succeed_schedule_discovery_job(
            future_discovery, now=NOW, provider=counting_provider, competing=(), expect_next=None
        )
    assert ScheduleDiscoveryJob.objects.filter(pk=future_discovery.pk).values().get() == before_disc
    assert counting_provider.calls == []
    future_discovery.delete()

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


_EXPECTED_FOOTPRINT_TABLES: frozenset[str] = frozenset(
    {
        MarketAccount._meta.db_table,
        MeterCollection._meta.db_table,
        MeterPeriod._meta.db_table,
        MeterRequirement._meta.db_table,
        MeterRequest._meta.db_table,
        MeterSend._meta.db_table,
        MeterEdition._meta.db_table,
        MeterReceipt._meta.db_table,
        MeterPublication._meta.db_table,
        MeterTransmission._meta.db_table,
        MeterIncident._meta.db_table,
        EpiasCollectionJob._meta.db_table,
    }
)


def _all_managed_models() -> list[type[Any]]:
    return [
        model
        for model in apps.get_models(include_auto_created=True)
        if model._meta.managed and not model._meta.proxy
    ]


def _snapshot_database() -> dict[str, list[dict[str, Any]]]:
    snap: dict[str, list[dict[str, Any]]] = {}
    for model in _all_managed_models():
        pk_name = model._meta.pk.attname
        snap[model._meta.db_table] = list(model.objects.order_by(pk_name).values())
    return snap


def _fk_targets_by_table() -> dict[str, dict[str, str]]:
    mapping: dict[str, dict[str, str]] = {}
    for model in _all_managed_models():
        fk_map: dict[str, str] = {}
        for field in model._meta.concrete_fields:
            if field.is_relation and field.related_model is not None:
                fk_map[field.attname] = field.related_model._meta.db_table
        mapping[model._meta.db_table] = fk_map
    return mapping


def _pk_name_by_table() -> dict[str, str]:
    return {model._meta.db_table: model._meta.pk.attname for model in _all_managed_models()}


def _normalize_footprint(
    before: Mapping[str, list[dict[str, Any]]],
    after: Mapping[str, list[dict[str, Any]]],
) -> tuple[set[str], dict[str, list[dict[str, Any]]]]:
    touched = {table for table in after if before.get(table) != after[table]}
    pk_names = _pk_name_by_table()
    fk_targets = _fk_targets_by_table()
    id_map: dict[tuple[str, Any], tuple[str, str, int]] = {}
    for table, rows in before.items():
        pk_col = pk_names[table]
        for idx, row in enumerate(rows):
            id_map[(table, row[pk_col])] = ("existing", table, idx)
    for table, rows in after.items():
        pk_col = pk_names[table]
        before_pks = {row[pk_col] for row in before.get(table, ())}
        new_idx = 0
        for row in rows:
            pk_val = row[pk_col]
            if pk_val not in before_pks:
                id_map[(table, pk_val)] = ("new", table, new_idx)
                new_idx += 1

    normalized: dict[str, list[dict[str, Any]]] = {}
    for table in sorted(touched):
        pk_col = pk_names[table]
        fk_map = fk_targets[table]
        before_by_pk = {row[pk_col]: row for row in before.get(table, ())}
        norm_rows: list[dict[str, Any]] = []
        for row in after[table]:
            pk_val = row[pk_col]
            if before_by_pk.get(pk_val) == row:
                continue
            is_new = pk_val not in before_by_pk
            norm: dict[str, Any] = {}
            for key, value in row.items():
                if key == pk_col:
                    norm[key] = id_map[(table, value)]
                elif key in fk_map and value is not None:
                    target_table = fk_map[key]
                    norm[key] = id_map.get((target_table, value), value)
                elif key in ("request_uuid", "token") and isinstance(value, UUID):
                    norm[key] = "<uuid>"
                elif key == "created_at" and is_new and isinstance(value, datetime):
                    norm[key] = "<created_at>"
                else:
                    norm[key] = value
            norm_rows.append(norm)
        normalized[table] = norm_rows
    return touched, normalized


def _day_answer(
    *,
    feed: MeterCollection,
    period: MeterPeriod,
    value: Decimal,
    collected_at: datetime,
) -> EpiasDay:
    settlement = feed.source_kind == EpiasSourceKind.SETTLEMENT_INJECTION
    plant = EpiasPlant(feed.provider_plant_id, feed.eic, "", "")
    days = (period.period_end - period.period_start).days + 1
    readings = tuple(
        EpiasReading(
            datetime.combine(
                period.period_start + timedelta(days=offset), time.min, tzinfo=TIMEZONE
            )
            + timedelta(hours=hour),
            f"{hour:02}:00",
            value,
            None,
        )
        for offset in range(days)
        for hour in range(24)
    )
    endpoint = "injection-quantity" if settlement else "realtime-generation"
    return EpiasDay(
        plant,
        period.period_start,
        readings,
        collected_at,
        f'{{"items": [{{"total": "{value}", "sun": null}}]}}',
        f"{BASE_URL}/{endpoint}",
        "settlement_injection" if settlement else "realtime_generation",
        period.period_end if settlement else None,
    )


def _stage_footprint_case(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> tuple[MeterRequirement, Fetcher | None]:
    call_command("flush", verbosity=0, interactive=False)
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    eic = "40X000000000001R"
    plant_id = 7
    if case == "foreground-settlement":
        feed = MeterCollection.objects.create(
            eic=eic,
            provider_plant_id=plant_id,
            source_kind=EpiasSourceKind.SETTLEMENT_INJECTION,
            opened_at=NOW - 5 * DAY,
        )
        first = date(2026, 10, 1)
        last = date(2026, 10, 31)
        period = MeterPeriod.objects.create(collection=feed, period_start=first, period_end=last)
        req = MeterRequirement.objects.create(
            period=period,
            check_key="initial:2026-10",
            reason="initial",
            background=False,
            scheduled_for=NOW,
            available_at=NOW,
        )
        return req, None

    if case == "foreground-realtime":
        system, plant = make_plant(monkeypatch, label="footprint-fg")
        link = connect(plant, system.admin)
        EpiasCollectionJob.objects.all().delete()
        MeterRequirement.objects.all().delete()
        MeterPeriod.objects.all().delete()
        feed = MeterCollection.objects.get(source_kind=EpiasSourceKind.REALTIME_GENERATION)
        head, _ = DirectoryHead.objects.get_or_create(scope=DirectoryScope.REALTIME)
        publish_directory(
            head,
            validate_directory(
                (EpiasPlant(feed.provider_plant_id, feed.eic, "Solar", "S"),),
                NOW - HOUR,
            ),
        )
        day = TODAY - 2 * DAY
        period = MeterPeriod.objects.create(collection=feed, period_start=day, period_end=day)
        req = MeterRequirement.objects.create(
            period=period,
            check_key=f"nightly:{day}",
            reason="nightly",
            background=False,
            scheduled_for=NOW,
            available_at=NOW,
        )
        assert MeterSubscription.objects.filter(
            connection=link, collection=feed, active=True
        ).exists()
        return req, None

    feed = MeterCollection.objects.create(
        eic=eic,
        provider_plant_id=plant_id,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        opened_at=NOW - 5 * DAY,
    )
    day = TODAY - 2 * DAY
    period = MeterPeriod.objects.create(collection=feed, period_start=day, period_end=day)

    if case == "background-realtime":
        req = MeterRequirement.objects.create(
            period=period,
            check_key=f"initial:{day}",
            reason="initial",
            background=True,
            scheduled_for=NOW,
            available_at=NOW,
        )
        return req, None

    if case == "earlier-receipt-same-edition":
        first_req = MeterRequirement.objects.create(
            period=period,
            check_key=f"initial:{day}",
            reason="initial",
            background=False,
            scheduled_for=NOW - DAY,
            available_at=NOW - DAY,
        )
        complete_meter_requirement(
            first_req,
            now=NOW - DAY,
            competing=(),
            expect_next=None,
            extra_live_due=lambda *_: False,
        )
        second_req = MeterRequirement.objects.create(
            period=period,
            check_key=f"nightly:{day}",
            reason="nightly",
            background=False,
            scheduled_for=NOW,
            available_at=NOW,
        )
        return second_req, None

    if case == "second-generation":
        first_req = MeterRequirement.objects.create(
            period=period,
            check_key=f"initial:{day}",
            reason="initial",
            background=False,
            scheduled_for=NOW - DAY,
            available_at=NOW - DAY,
        )
        fail_meter_requirement(
            first_req,
            now=NOW - DAY,
            mode="sent_failure",
            competing=(),
            expect_next=None,
            extra_live_due=lambda *_: False,
        )
        causal_tx = MeterTransmission.objects.get(requirement=first_req)
        MeterIncident.objects.create(
            collection=feed,
            period=period,
            required_edition=feed.public_scope_key,
            fault_kind=Fault.CHANGED,
            causal_transmission=causal_tx,
            opened_at=NOW - DAY,
        )
        second_req = MeterRequirement.objects.create(
            period=period,
            check_key=f"repair:{day}",
            reason="repair",
            background=False,
            scheduled_for=NOW,
            available_at=NOW,
        )
        return second_req, None

    if case == "withdrawn-edition-before-it":
        system, _ = make_plant(monkeypatch, label="footprint-withdrawn")
        first_req = MeterRequirement.objects.create(
            period=period,
            check_key=f"initial:{day}",
            reason="initial",
            background=False,
            scheduled_for=NOW - 2 * DAY,
            available_at=NOW - 2 * DAY,
        )
        done = complete_meter_requirement(
            first_req,
            now=NOW - 2 * DAY,
            fetch=lambda _p, _d: _day_answer(
                feed=feed, period=period, value=Decimal("2.5"), collected_at=NOW - 2 * DAY
            ),
            competing=(),
            expect_next=None,
            extra_live_due=lambda *_: False,
        )
        assert done.receipt is not None
        assert done.receipt.edition is not None
        ed = done.receipt.edition
        withdraw_meter_edition(
            system.admin.pk,
            edition_id=ed.pk,
            expected_content_sha256=ed.content_sha256,
            starts_at=ed.period_start,
            ends_at=ed.period_end,
            notice_reference="footprint-withdrawal",
            notice_sha256="9" * 64,
            reason="Replaced before re-collection",
            now=NOW - DAY,
        )
        second_req = MeterRequirement.objects.create(
            period=period,
            check_key=f"withdrawal:{day}",
            reason="withdrawal_recheck",
            background=False,
            scheduled_for=NOW,
            available_at=NOW,
        )
        return (
            second_req,
            lambda _p, _d: _day_answer(
                feed=feed, period=period, value=Decimal("4.0"), collected_at=NOW
            ),
        )

    raise AssertionError(f"Unknown case {case!r}")


@pytest.mark.parametrize(
    "case",
    [
        "foreground-realtime",
        "background-realtime",
        "foreground-settlement",
        "earlier-receipt-same-edition",
        "second-generation",
        "withdrawn-edition-before-it",
    ],
)
def test_seed_completed_meter_history_matches_real_completion_footprint(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    req_real, fetch_real = _stage_footprint_case(monkeypatch, case)
    before_real = _snapshot_database()
    complete_meter_requirement(
        req_real,
        now=NOW,
        fetch=fetch_real,
        competing=(),
        expect_next=None,
        extra_live_due=lambda *_: False,
    )
    after_real = _snapshot_database()
    real_touched, real_rows = _normalize_footprint(before_real, after_real)

    unlisted = sorted(real_touched - _EXPECTED_FOOTPRINT_TABLES)
    assert real_touched <= _EXPECTED_FOOTPRINT_TABLES, (
        f"Real completion touched unlisted tables: {unlisted!r}"
    )

    req_bulk, fetch_bulk = _stage_footprint_case(monkeypatch, case)
    before_bulk = _snapshot_database()
    seed_completed_meter_history([req_bulk], now=NOW, fetch=fetch_bulk)
    after_bulk = _snapshot_database()
    bulk_touched, bulk_rows = _normalize_footprint(before_bulk, after_bulk)

    assert bulk_touched == real_touched
    assert bulk_rows == real_rows


def _leading_eligible_set(
    now: datetime,
    *,
    background_meter_id: int | None = None,
    allow_history: bool = True,
) -> set[MarketWork]:
    skipped: dict[str, list[int]] = {}
    seen: set[MarketWork] = set()

    def extra_live(*_args: object) -> bool:
        return not allow_history

    while (
        winner := leading(
            now,
            background_meter_id=background_meter_id,
            extra_live_due=extra_live,
            skipped=skipped,
        )
    ) is not None:
        item = (winner.kind, winner.work_id)
        assert item not in seen
        seen.add(item)
        skipped.setdefault(winner.kind, []).append(winner.work_id)
    return seen


@pytest.mark.parametrize(
    ("allow_history", "include_bg"),
    [
        (True, False),
        (True, True),
        (False, False),
        (False, True),
    ],
)
def test_eligible_market_work_matches_leading_across_dispatch_contexts(
    monkeypatch: pytest.MonkeyPatch,
    allow_history: bool,
    include_bg: bool,
) -> None:
    monkeypatch.setattr(official_schedules, "get_epias_client", JobProvider)
    monkeypatch.setattr(period_store, "store", PlatformMeterStore())
    ext_sys, ext_plant = make_plant(monkeypatch, label="eligible-ext")
    int_sys, int_plant = make_plant(monkeypatch, label="eligible-int")
    Tenant.objects.filter(pk=int_sys.tenant.pk).update(is_internal=True)

    fg_meter = _meter_req(day_offset=1, background=False)
    bg_meter = _meter_req(day_offset=2, background=True)
    _meter_req(day_offset=3, background=True)
    _meter_req(day_offset=4, available_at=NOW + HOUR)

    ext_mapping = manual_mapping(ext_sys, ext_plant)
    int_mapping = manual_mapping(int_sys, int_plant)
    ext_plan = OfficialScheduleJob.objects.create(
        mapping=ext_mapping, target_date=TODAY - DAY, available_at=NOW
    )
    int_plan = OfficialScheduleJob.objects.create(
        mapping=int_mapping, target_date=TODAY - DAY, available_at=NOW
    )
    # Held active lease must be excluded by both leading() and _eligible_market_work().
    OfficialScheduleJob.objects.create(
        mapping=ext_mapping,
        target_date=TODAY - 2 * DAY,
        available_at=NOW,
        status=EpiasJobStatus.RUNNING,
        lease_token=uuid4(),
        lease_expires_at=NOW + HOUR,
    )
    # Future delivery day must be excluded by delivery_days_open().
    OfficialScheduleJob.objects.create(
        mapping=ext_mapping, target_date=TODAY + DAY, available_at=NOW
    )

    ext_link = connect(ext_plant, ext_sys.admin)
    int_link = connect(int_plant, int_sys.admin)
    ext_rev = EpiasConnectionRevision.objects.get(connection=ext_link)
    int_rev = EpiasConnectionRevision.objects.get(connection=int_link)
    ext_disc = ScheduleDiscoveryJob.objects.create(connection_revision=ext_rev, available_at=NOW)
    int_disc = ScheduleDiscoveryJob.objects.create(connection_revision=int_rev, available_at=NOW)

    resource, _ = OfficialResource.objects.get_or_create(
        uevcb_eic="40W000000000841Z", defaults={"opened_at": NOW}
    )
    daily_pub = OfficialRequest.objects.create(
        resource=resource,
        product=OfficialProduct.PLAN,
        target_date=TODAY,
        scope_key="plan:daily",
        purpose=OfficialPurpose.DAILY,
        available_at=NOW,
        retry_until=NOW + HOUR,
    )
    cat_pub = OfficialRequest.objects.create(
        product=OfficialProduct.PLANT_LIST,
        target_date=TODAY,
        scope_key="cat:plants",
        purpose=OfficialPurpose.CATALOGUE,
        available_at=NOW,
    )
    recheck_pub = OfficialRequest.objects.create(
        product=OfficialProduct.ORGANIZATION_LIST,
        target_date=TODAY,
        scope_key="recheck:orgs",
        purpose=OfficialPurpose.RECHECK,
        available_at=NOW,
    )
    hist_pub = OfficialRequest.objects.create(
        resource=resource,
        product=OfficialProduct.PLAN,
        target_date=TODAY - 5 * DAY,
        scope_key="plan:history",
        purpose=OfficialPurpose.HISTORY,
        available_at=NOW,
    )

    dir_due = DirectoryRefresh.objects.create(
        scope=DirectoryScope.REALTIME, requested_at=NOW, available_at=NOW
    )
    DirectoryRefresh.objects.create(
        scope=DirectoryScope.SETTLEMENT,
        requested_at=NOW,
        available_at=NOW,
        status=DirectoryRefreshStatus.RUNNING,
        lease_token=uuid4(),
        lease_expires_at=NOW + HOUR,
    )

    bg_id = bg_meter.pk if include_bg else None

    def extra_live(*_args: object) -> bool:
        return not allow_history

    observed = _eligible_market_work(NOW, background_meter_id=bg_id, extra_live_due=extra_live)
    expected = _leading_eligible_set(NOW, background_meter_id=bg_id, allow_history=allow_history)
    assert observed == expected

    # Sanity-check that the staged rows exercise every distinct gating branch.
    assert (METER, fg_meter.pk) in observed
    assert ((METER, bg_meter.pk) in observed) is (allow_history and include_bg)
    # Past plans wait for the past readings that are due.
    assert ((PLAN, ext_plan.pk) in observed) is not allow_history
    assert (PLAN, int_plan.pk) not in observed
    assert (DISCOVERY, ext_disc.pk) in observed
    assert ((DISCOVERY, int_disc.pk) in observed) is allow_history
    assert (PUBLICATION, daily_pub.pk) in observed
    assert (PUBLICATION, cat_pub.pk) in observed
    assert (PUBLICATION, recheck_pub.pk) in observed
    assert ((PUBLICATION, hist_pub.pk) in observed) is allow_history
    assert ((DIRECTORY, dir_due.pk) in observed) is allow_history

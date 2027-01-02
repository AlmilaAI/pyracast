from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from django.db import OperationalError, transaction
from django.db import connection as database
from django.test import override_settings
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.models import OutboundMail, OutboundMailKind, OutboundMailStatus, Tenant
from pyracast.background.deadlines import LEASE
from pyracast.background.failures import BACK_OFF, Deferrals, ItemsFailedError
from pyracast.epias import TIMEZONE
from pyracast.forecast_method.contract import Member
from pyracast.hosted_weather.contracts import feed_contract_sha256
from pyracast.hosted_weather.models import (
    MorningOpportunity,
    MorningOpportunityStatus,
    WeatherHistorySettings,
    WeatherService,
)
from pyracast.metering import period_store
from pyracast.metering.collection_models import CheckReason
from pyracast.metering.jobs import (
    ProjectionPriority,
    pending_epias_ids,
)
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasJobError,
    EpiasJobStatus,
    EpiasSnapshot,
    EpiasSourceKind,
    MarketAccount,
    MeterCollection,
    MeterEdition,
    MeterPeriod,
    MeterPublication,
    MeterReceipt,
    MeterReceiptOutcome,
    MeterRequest,
    MeterRequirement,
    MeterSubscription,
    MeterWithdrawal,
    OfficialRequest,
    OfficialScheduleJob,
    ScheduleDiscoveryJob,
)
from pyracast.method_forecasts import (
    background_admission,
    operator,
    retrospective_reconcile,
    retrospective_throttle,
    weather_history_reconcile,
)
from pyracast.method_forecasts.background_admission import (
    Resource,
    background_projections_allowed,
    free_places,
)
from pyracast.method_forecasts.gate import gate_run
from pyracast.method_forecasts.models import (
    MethodCheck,
    MethodSlotJob,
    RetrospectiveRequest,
    RetrospectiveUnit,
    SlotStatus,
    UnitStatus,
)
from pyracast.method_forecasts.morning_schedule import morning_opportunity_open
from pyracast.method_forecasts.retrospective_throttle import (
    LIVE_WORK_LOOKAHEAD,
    live_work_open,
)
from pyracast.method_forecasts.weather_extension_discovery import discover_weather_extensions
from pyracast.method_forecasts.weather_feeds import ensure_weather_feed
from pyracast.notifications import update_schedule
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.scheduler import enqueue_due
from pyracast.openmeteo.access import Mode
from pyracast.orchestration import delivery_health as health_module
from pyracast.orchestration import reconcile
from pyracast.orchestration.delivery_health import (
    CHECKS,
    TABLES,
    Window,
    listed,
)
from pyracast.orchestration.dispatcher import phases, record_dispatch_phase
from pyracast.orchestration.kinds import METERING, RETROSPECTIVE_UNIT, register_actors
from pyracast.outreach.models import MailRefusal, RefusalSource
from pyracast.plants.models import (
    MeasurementBasis,
    MethodFactsOrigin,
    MethodIssueOrigin,
    Plant,
    PlantConfiguration,
    PlantMethodFacts,
    ProductionImportFormat,
    ProductionImportJob,
    ProductionImportJobStatus,
)
from pyracast.regions.models import Region
from tests.support.budgets import captured_statements
from tests.support.country_weather import keep_the_whole_copy
from tests.support.delivery_health import dispatched, health_count
from tests.support.domain import System, make_system
from tests.support.forecast_replay import without_reconcile_time_budget
from tests.support.hosted_weather import seed_hosted_run
from tests.support.immutable_rows import replace_rows
from tests.support.job_states import seed_completed_meter_history
from tests.support.meter_periods import second_plant, seed_activation
from tests.support.method_issues import capacity_of, enroll, neutral_plant
from tests.support.notifications import store
from tests.support.official_schedule import automatic_mapping
from tests.support.plant_operations import make_plant
from tests.support.retrospective import held_issue

QUIET_AT = datetime(2026, 11, 10, 10, 0, tzinfo=UTC)
BUSY_AT = datetime(2026, 11, 10, 5, 45, tzinfo=UTC)
SHADOW_AT = datetime(2026, 12, 20, 10, 20, tzinfo=UTC)
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)


@pytest.fixture(autouse=True)
def silent_weather_centres() -> None:
    """The question for their next run counts here."""


@pytest.fixture(autouse=True)
def _hold_reconcile_time_budget() -> Iterator[None]:
    with without_reconcile_time_budget():
        yield


def _seed_idle_plant(at: datetime, monkeypatch: pytest.MonkeyPatch) -> System:
    monkeypatch.setattr(timezone, "now", lambda: at)
    system = make_system(approved=True)
    dispatched(at)
    schedule = ReminderSchedule.objects.create(
        region=system.region,
        enabled=True,
        effective_from=at + DAY,
    )
    store(schedule, ["recipient@example.test"])
    broker = StubBroker()
    actors = register_actors(broker)
    for _, operation in phases(actors, at):
        operation()
    broker.close()
    NotificationDelivery.objects.update(status="sent", lease_token=None, lease_expires_at=None)
    return system


def _seed_edition_with_receipt(
    collection: MeterCollection,
    target_day: date,
    *,
    acquired_at: datetime,
    publish: bool = True,
    total_mwh: str = "2.5",
) -> tuple[MeterPeriod, MeterRequest, MeterReceipt, MeterEdition]:
    period, _ = MeterPeriod.objects.get_or_create(
        collection=collection,
        period_start=target_day,
        period_end=target_day,
    )
    start_local = datetime.combine(target_day, time.min, TIMEZONE)
    end_local = datetime.combine(target_day + DAY, time.min, TIMEZONE)
    readings = [
        {
            "hour": f"{h:02}:00",
            "period_start": (start_local + timedelta(hours=h)).isoformat(),
            "period_end": (start_local + timedelta(hours=h + 1)).isoformat(),
            "total_mwh": total_mwh,
            "sun_mwh": None,
            "total_present": True,
            "sun_present": False,
            "echoed_identifier": str(collection.provider_plant_id),
        }
        for h in range(24)
    ]
    digest = uuid4().hex + uuid4().hex
    edition = MeterEdition.objects.create(
        provider="epias",
        product=collection.source_kind,
        market_zone=collection.timezone_name,
        provider_identifier=collection.provider_plant_id,
        normalization_contract=collection.contract_version,
        period_start=start_local.astimezone(UTC),
        period_end=end_local.astimezone(UTC),
        wire_start_day=target_day,
        wire_end_day=target_day,
        edition_key=f"content:{digest}",
        content_sha256=digest,
        readings=readings,
        raw_items=[],
        expected_hours=24,
        reported_hours=24,
        period_complete=True,
        day_completeness={target_day.isoformat(): {"complete": True, "reported_hours": 24}},
        first_acquired_at=acquired_at,
    )
    req = MeterRequest.objects.create(
        request_uuid=uuid4(),
        provider="epias",
        product=collection.source_kind,
        market_zone=collection.timezone_name,
        provider_identifier=collection.provider_plant_id,
        normalization_contract=collection.contract_version,
        period_start=start_local.astimezone(UTC),
        period_end=end_local.astimezone(UTC),
        wire_start_day=target_day,
        wire_end_day=target_day,
        endpoint="https://seffaflik.epias.com.tr/electricity-service/v1/generation/data/realtime-generation",
        requested_at=acquired_at,
    )
    receipt = MeterReceipt.objects.create(
        request=req,
        outcome=MeterReceiptOutcome.ADMITTED,
        acquired_at=acquired_at,
        recorded_at=acquired_at,
        http_status=200,
        edition=edition,
    )
    if publish:
        MeterPublication.objects.create(edition=edition, receipt=receipt, available_at=acquired_at)
    return period, req, receipt, edition


def _seed_hosted_run(latitude: float, longitude: float, fetched_at: datetime) -> None:
    first_hour = fetched_at.replace(hour=0, minute=0, second=0, microsecond=0) - DAY
    seed_hosted_run(
        latitude=Decimal(str(latitude)),
        longitude=Decimal(str(longitude)),
        cell_latitude=latitude,
        cell_longitude=longitude,
        mode=Mode.PAID,
        model="icon_global",
        kind="fixed_24h",
        version=1,
        first_hour=first_hour,
        hour_count=24,
        elevation_m=750.0,
        fetched_at=fetched_at,
        sha256=uuid4().hex + uuid4().hex,
        ghi=[200.0] * 24,
        dni=[200.0] * 24,
        dhi=[50.0] * 24,
        temperature_2m=[18.0] * 24,
        wind_speed_10m=[2.0] * 24,
        request={},
    )


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_live_work_open_consolidates_probes_and_agrees_across_every_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert LIVE_WORK_LOOKAHEAD == LEASE
    system, plant = make_plant(monkeypatch)
    at = QUIET_AT
    lookahead = at + LIVE_WORK_LOOKAHEAD

    with captured_statements() as idle_statements:
        assert live_work_open(at) is False
    assert len(idle_statements) <= 3

    with captured_statements() as flight_statements:
        assert free_places(at, Resource.COMPUTATION)
    assert len(flight_statements) <= 1

    # Existing-phase update uses one statement instead of update_or_create.
    record_dispatch_phase("method", at, duration_ms=1, published=0)
    with captured_statements() as status_statements:
        record_dispatch_phase("method", at + MINUTE, duration_ms=2, published=0)
    assert len(status_statements) <= 1

    # 1. MethodSlotJob open (due at lookahead) and excluded when internal.
    slot = MethodSlotJob.objects.create(
        plant=plant, slot_at=at, available_at=lookahead, status=SlotStatus.PENDING
    )
    assert live_work_open(at) is True
    system.tenant.is_internal = True
    system.tenant.save(update_fields=("is_internal",))
    assert live_work_open(at) is False
    system.tenant.is_internal = False
    system.tenant.save(update_fields=("is_internal",))
    slot.delete()

    # 2. MorningOpportunity open (pending at lookahead and running).
    opp = MorningOpportunity.objects.create(
        latitude=Decimal("40.00"),
        longitude=Decimal("29.00"),
        mode=Mode.PAID,
        feed_contract_sha256=feed_contract_sha256(Mode.PAID),
        reference_at=at.replace(hour=5, minute=40),
        check_at=lookahead,
        timezone="Europe/Istanbul",
        status=MorningOpportunityStatus.PENDING,
        available_at=lookahead,
    )
    assert live_work_open(at) is True
    MorningOpportunity.objects.filter(pk=opp.pk).update(status=MorningOpportunityStatus.SUPERSEDED)

    # 3. MeterRequirement holding running vs pending when period_store.store is None.
    collection = MeterCollection.objects.create(
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        eic="40X000000000001R",
        provider_plant_id=701,
        opened_at=at - 10 * DAY,
    )
    period = MeterPeriod.objects.create(
        collection=collection, period_start=at.date() - DAY, period_end=at.date() - DAY
    )
    req = MeterRequirement.objects.create(
        period=period,
        check_key="test:1",
        reason=CheckReason.NIGHTLY,
        scheduled_for=at,
        available_at=lookahead,
        status="pending",
        background=False,
    )
    monkeypatch.setattr(period_store, "store", object())
    assert live_work_open(lookahead - timedelta(seconds=1)) is False
    assert live_work_open(lookahead) is True
    monkeypatch.setattr(period_store, "store", None)
    assert live_work_open(at) is False
    req.status = "running"
    req.lease_token = uuid4()
    req.lease_expires_at = at + MINUTE
    req.save(update_fields=("status", "lease_token", "lease_expires_at"))
    assert live_work_open(at) is True
    req.delete()

    # 4. Foreground vs background EpiasCollectionJob projection.
    conn = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=701,
        eic="40X000000000001R",
        name="Site",
        connected_by=system.admin,
    )
    sub = MeterSubscription.objects.create(
        connection=conn,
        collection=collection,
        meter_period_start=conn.revision,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        plant=plant,
        entry_market_day=at.date() - 10 * DAY,
        entry_floor_day=at.date() - 10 * DAY,
        entered_at=at - 10 * DAY,
        active=True,
    )
    _, _, receipt_old, _ = _seed_edition_with_receipt(
        collection, at.date() - 5 * DAY, acquired_at=at - HOUR
    )
    MeterPeriod.objects.filter(collection=collection, period_start=at.date() - 5 * DAY).update(
        latest_receipt=receipt_old
    )
    bg_job = EpiasCollectionJob.objects.create(
        plant=plant,
        connection=conn,
        subscription=sub,
        configuration=plant.current_configuration,
        connection_revision=conn.revision,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=at.date() - 5 * DAY,
        scheduled_for=at,
        available_at=at,
        status=EpiasJobStatus.PENDING,
        receipt=receipt_old,
        provider_plant={"id": 701, "eic": "40X000000000001R"},
    )
    assert live_work_open(at) is False
    _, _, receipt_yday, _ = _seed_edition_with_receipt(
        collection, at.date() - DAY, acquired_at=at - HOUR
    )
    MeterPeriod.objects.filter(collection=collection, period_start=at.date() - DAY).update(
        latest_receipt=receipt_yday
    )
    fg_job = EpiasCollectionJob.objects.create(
        plant=plant,
        connection=conn,
        subscription=sub,
        configuration=plant.current_configuration,
        connection_revision=conn.revision,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=at.date() - DAY,
        scheduled_for=at,
        available_at=lookahead,
        status=EpiasJobStatus.PENDING,
        receipt=receipt_yday,
        provider_plant={"id": 701, "eic": "40X000000000001R"},
    )
    assert live_work_open(at) is True
    bg_job.delete()
    fg_job.delete()

    # 5. OfficialRequest, ScheduleDiscoveryJob, OfficialScheduleJob + MarketAccount pause gate.
    official_req = OfficialRequest.objects.create(
        product="plant_list",
        purpose="catalogue",
        scope_key="a" * 64,
        target_date=at.date(),
        status="pending",
        available_at=at,
    )
    assert live_work_open(at) is True
    MarketAccount.objects.update_or_create(pk=1, defaults={"provider_pause_until": at + HOUR})
    assert live_work_open(at) is False
    official_req.status = "running"
    official_req.lease_token = uuid4()
    official_req.lease_expires_at = at + MINUTE
    official_req.save(update_fields=("status", "lease_token", "lease_expires_at"))
    assert live_work_open(at) is True
    official_req.delete()
    MarketAccount.objects.filter(pk=1).update(provider_pause_until=None)

    rev = seed_activation(conn, at - DAY, code_run_start=conn.revision)
    disc = ScheduleDiscoveryJob.objects.create(
        connection_revision=rev,
        status=EpiasJobStatus.PENDING,
        available_at=at,
    )
    assert live_work_open(at) is True
    MarketAccount.objects.filter(pk=1).update(provider_pause_until=at + HOUR)
    assert live_work_open(at) is False
    disc.status = EpiasJobStatus.RUNNING
    disc.lease_token = uuid4()
    disc.lease_expires_at = at + MINUTE
    disc.save(update_fields=("status", "lease_token", "lease_expires_at"))
    assert live_work_open(at) is True
    disc.delete()
    MarketAccount.objects.filter(pk=1).update(provider_pause_until=None)

    system_plan, plant_plan = make_plant(monkeypatch, label="official")
    mapping = automatic_mapping(system_plan, plant_plan, at.date() - 5 * DAY, at - DAY)
    plan_job = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=at.date(),
        status=EpiasJobStatus.PENDING,
        available_at=at,
    )
    assert live_work_open(at) is False
    # A plan whose own day has passed waits behind past readings, so it may not hold them.
    OfficialScheduleJob.objects.filter(pk=plan_job.pk).update(retry_until=at)
    assert live_work_open(at) is False
    OfficialScheduleJob.objects.filter(pk=plan_job.pk).update(retry_until=at + HOUR)
    assert live_work_open(at) is True
    assert live_work_open(at, market=False) is False
    MarketAccount.objects.filter(pk=1).update(provider_pause_until=at + HOUR)
    assert live_work_open(at) is False
    plan_job.status = EpiasJobStatus.RUNNING
    plan_job.lease_token = uuid4()
    plan_job.lease_expires_at = at + MINUTE
    plan_job.save(update_fields=("status", "lease_token", "lease_expires_at"))
    assert live_work_open(at) is True
    plan_job.delete()
    MarketAccount.objects.filter(pk=1).update(provider_pause_until=None)

    assert live_work_open(at) is False


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_pending_epias_ids_skips_withdrawals_and_admission_when_no_jobs_are_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_idle_plant(QUIET_AT, monkeypatch)
    withdrawal_reads = 0
    admission_calls = 0

    def withdrawn_editions() -> set[int]:
        nonlocal withdrawal_reads
        withdrawal_reads += 1
        return set()

    def fail_admission() -> bool:
        nonlocal admission_calls
        admission_calls += 1
        return True

    with captured_statements() as statements:
        ids = pending_epias_ids(
            QUIET_AT, include_background=fail_admission, withdrawn_editions=withdrawn_editions
        )
    assert ids == []
    assert withdrawal_reads == 0
    assert admission_calls == 0
    assert len(statements) <= 1

    # background_projections_allowed avoids duplicating morning_opportunity_open.
    extra_calls = 0
    real_morning_open = morning_opportunity_open

    def spy_morning(now: datetime, lookahead: datetime) -> bool:
        nonlocal extra_calls
        extra_calls += 1
        return real_morning_open(now, lookahead)

    assert background_projections_allowed(QUIET_AT, extra_live_due=morning_opportunity_open) is True
    assert background_projections_allowed(QUIET_AT, extra_live_due=spy_morning) is True
    assert extra_calls == 1


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_pending_epias_ids_returns_first_limit_foreground_without_asking_background(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at = QUIET_AT
    yesterday = at.astimezone(TIMEZONE).date() - DAY

    def seed_ready_job(
        *,
        label: str,
        provider_id: int,
        eic: str,
        target_day: date,
        available_at: datetime,
    ) -> EpiasCollectionJob:
        system, plant = make_plant(monkeypatch, label=label)
        assert plant.current_configuration is not None
        collection = MeterCollection.objects.create(
            source_kind=EpiasSourceKind.REALTIME_GENERATION,
            eic=eic,
            provider_plant_id=provider_id,
            opened_at=at - 10 * DAY,
        )
        conn = EpiasConnection.objects.create(
            plant=plant,
            provider_plant_id=provider_id,
            eic=eic,
            name=f"Site {label}",
            connected_by=system.admin,
        )
        sub = MeterSubscription.objects.create(
            connection=conn,
            collection=collection,
            meter_period_start=conn.revision,
            source_kind=EpiasSourceKind.REALTIME_GENERATION,
            plant=plant,
            entry_market_day=at.date() - 10 * DAY,
            entry_floor_day=at.date() - 10 * DAY,
            entered_at=at - 10 * DAY,
            active=True,
        )
        period, _, receipt, _ = _seed_edition_with_receipt(
            collection, target_day, acquired_at=at - HOUR
        )
        period.latest_receipt = receipt
        period.save(update_fields=("latest_receipt",))
        return EpiasCollectionJob.objects.create(
            plant=plant,
            connection=conn,
            subscription=sub,
            configuration=plant.current_configuration,
            connection_revision=conn.revision,
            source_kind=EpiasSourceKind.REALTIME_GENERATION,
            target_date=target_day,
            scheduled_for=available_at,
            available_at=available_at,
            status=EpiasJobStatus.PENDING,
            receipt=receipt,
            provider_plant={"id": provider_id, "eic": eic},
        )

    # Create three ready foreground projections out of available_at order plus an older ready
    # background projection so the product's sort order differs from insertion order.
    fg_third = seed_ready_job(
        label="fg-third",
        provider_id=711,
        eic="40X000000000711R",
        target_day=yesterday,
        available_at=at - MINUTE,
    )
    fg_first = seed_ready_job(
        label="fg-first",
        provider_id=712,
        eic="40X000000000712R",
        target_day=yesterday,
        available_at=at - 3 * MINUTE,
    )
    fg_second = seed_ready_job(
        label="fg-second",
        provider_id=713,
        eic="40X000000000713R",
        target_day=yesterday,
        available_at=at - 2 * MINUTE,
    )
    bg_job = seed_ready_job(
        label="bg-extra",
        provider_id=714,
        eic="40X000000000714R",
        target_day=yesterday - 4 * DAY,
        available_at=at - 10 * MINUTE,
    )

    def fail_background() -> bool:
        pytest.fail("include_background must not be called when foreground fills limit")

    assert pending_epias_ids(at, limit=2, include_background=fail_background) == [
        fg_first.pk,
        fg_second.pk,
    ]
    assert pending_epias_ids(at, limit=3, include_background=fail_background) == [
        fg_first.pk,
        fg_second.pk,
        fg_third.pk,
    ]
    assert pending_epias_ids(at, limit=4, include_background=lambda: True) == [
        fg_first.pk,
        fg_second.pk,
        fg_third.pk,
        bg_job.pk,
    ]

    # The cycle classifies a waiting projection once and answers later questions from that.
    jobs = [fg_first, bg_job]
    admission = background_admission.CycleAdmission(at)
    classified = admission.projection_priorities(jobs, at)
    assert [classified[job.pk].foreground for job in jobs] == [True, False]
    with captured_statements() as repeated:
        assert admission.projection_priorities(jobs, at) == classified
    assert repeated == []


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_quiet_cycle_evaluates_live_work_once_and_flips_on_update_window_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_idle_plant(QUIET_AT, monkeypatch)
    calls = 0
    real_live = retrospective_throttle.live_work_open

    def count_live(*args: Any, **kwargs: Any) -> bool:
        nonlocal calls
        calls += 1
        return real_live(*args, **kwargs)

    monkeypatch.setattr(retrospective_throttle, "live_work_open", count_live)
    broker = StubBroker()
    actors = register_actors(broker)
    for _, operation in phases(actors, QUIET_AT):
        assert not operation().error
    broker.close()
    assert calls == 1

    # Crossing 05:24:59 -> 05:25:00 and 05:29:59 -> 05:30:00 flips pure-Python window gates
    # immediately with zero extra SQL inside one reconcile cycle.
    calls = 0
    clock = [datetime(2026, 11, 10, 5, 24, 59, tzinfo=UTC)]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    seen_weather_step = 0
    seen_retro_step = 0
    real_weather = weather_history_reconcile.reconcile_weather_feeds
    real_retro = retrospective_reconcile.reconcile_retrospective

    def advance_at_weather(now: datetime, **kwargs: Any) -> None:
        nonlocal seen_weather_step
        seen_weather_step += 1
        clock[0] = datetime(2026, 11, 10, 5, 25, 0, tzinfo=UTC)
        real_weather(now, **kwargs)

    def check_at_retro(now: datetime, **kwargs: Any) -> None:
        nonlocal seen_retro_step
        seen_retro_step += 1
        real_retro(now, **kwargs)

    monkeypatch.setattr(reconcile, "reconcile_weather_feeds", advance_at_weather)
    monkeypatch.setattr(reconcile, "reconcile_retrospective", check_at_retro)
    broker2 = StubBroker()
    actors2 = register_actors(broker2)
    phase_map = dict(phases(actors2, clock[0]))
    assert not phase_map["reconcile"]().error
    broker2.close()
    assert calls == 1
    assert seen_weather_step == 1
    assert seen_retro_step == 1

    # Verify CycleAdmission flips both quiet_for_planning at 05:25 and live_priority at 05:30
    # with zero additional DB queries once live_work_open is populated, and caches the withdrawn
    # editions across calls until invalidated.
    admission = background_admission.CycleAdmission(datetime(2026, 11, 10, 5, 24, 59, tzinfo=UTC))
    first_withdrawn = admission.withdrawn_editions()
    assert admission.quiet_for_planning(datetime(2026, 11, 10, 5, 24, 59, tzinfo=UTC)) is True
    with captured_statements() as boundary_stmts:
        assert admission.withdrawn_editions() is first_withdrawn
        assert admission.quiet_for_planning(datetime(2026, 11, 10, 5, 25, 0, tzinfo=UTC)) is False
        assert (
            admission.live_priority(datetime(2026, 11, 10, 5, 29, 59, tzinfo=UTC), market=False)
            is False
        )
        assert (
            admission.live_priority(datetime(2026, 11, 10, 5, 30, 0, tzinfo=UTC), market=False)
            is True
        )
    assert boundary_stmts == []


@override_settings(PYRACAST_OPENMETEO_API_KEY="test-only-WEATHER")
@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_a_cycle_asks_about_live_work_once_however_many_weather_points_it_visits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at = QUIET_AT
    _seed_idle_plant(at, monkeypatch)
    WeatherHistorySettings.objects.get_or_create(pk=1)
    with transaction.atomic():
        for latitude in (37.0, 38.0, 39.0):
            ensure_weather_feed(latitude, 33.0, "Europe/Istanbul", at)
    monkeypatch.setattr(weather_history_reconcile._earlier_days_searches, "_until", {})
    asked: list[datetime] = []
    visited: list[int] = []
    searches: list[datetime] = []
    real_live, real_close = retrospective_throttle.live_work_open, weather_history_reconcile._close
    real_search = discover_weather_extensions

    def live(now: datetime, **shared: Any) -> bool:
        asked.append(now)
        return real_live(now, **shared)

    def close(pk: int, now: datetime) -> int | None:
        visited.append(pk)
        return real_close(pk, now)

    def search(now: datetime, **shared: Any) -> None:
        searches.append(now)
        real_search(now, **shared)

    monkeypatch.setattr(retrospective_throttle, "live_work_open", live)
    monkeypatch.setattr(weather_history_reconcile, "_close", close)
    monkeypatch.setattr(weather_history_reconcile, "discover_weather_extensions", search)
    broker = StubBroker()
    actors = register_actors(broker)
    for elapsed in (timedelta(), 10 * MINUTE - timedelta(seconds=1), 10 * MINUTE):
        asked.clear()
        visited.clear()
        monkeypatch.setattr(timezone, "now", lambda now=at + elapsed: now)
        for name, operation in phases(actors, at + elapsed):
            if name in ("metering", "reconcile", "background"):
                assert not operation().error
        assert len(visited) == 3
        assert len(asked) == 1
    broker.close()
    assert searches == [at, at + 10 * MINUTE]


@override_settings(PYRACAST_OPENMETEO_API_KEY="test-only-WEATHER")
@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_reconcile_writes_and_partial_failures_invalidate_cycle_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at = QUIET_AT
    monkeypatch.setattr(timezone, "now", lambda: at)
    monkeypatch.setattr(operator, "FACTS_DEFERRED", Deferrals(BACK_OFF))
    WeatherService.objects.update_or_create(
        mode=Mode.PAID, defaults={"unverified_opening_weight": 0.1}
    )
    WeatherHistorySettings.objects.update_or_create(
        pk=1, defaults={"calls_per_point_entry": 2500, "calls_per_month": 10000}
    )

    # Case 1: reconcile_completed_meter_jobs recovery invalidates CycleAdmission.
    system1, plant1 = make_plant(monkeypatch)
    collection = MeterCollection.objects.create(
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        eic="40X000000000091R",
        provider_plant_id=901,
        opened_at=at - 10 * DAY,
    )
    conn1 = EpiasConnection.objects.create(
        plant=plant1,
        provider_plant_id=901,
        eic="40X000000000091R",
        name="Recovered site",
        connected_by=system1.admin,
    )
    sub1 = MeterSubscription.objects.create(
        connection=conn1,
        collection=collection,
        meter_period_start=conn1.revision,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        plant=plant1,
        entry_market_day=at.date() - 10 * DAY,
        entry_floor_day=at.date() - 10 * DAY,
        entered_at=at - 10 * DAY,
        active=True,
    )
    period1, meter_req1, _receipt1, _ed1 = _seed_edition_with_receipt(
        collection, at.date() - DAY, acquired_at=at - HOUR, publish=True
    )
    req1 = MeterRequirement.objects.create(
        period=period1,
        check_key="recover:1",
        reason=CheckReason.NIGHTLY,
        scheduled_for=at - HOUR,
        available_at=at - HOUR,
        status="running",
        lease_token=uuid4(),
        lease_expires_at=at - MINUTE,
        active_meter_request=meter_req1,
        background=False,
    )
    EpiasCollectionJob.objects.create(
        plant=plant1,
        connection=conn1,
        subscription=sub1,
        configuration=plant1.current_configuration,
        connection_revision=conn1.revision,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=at.date() - DAY,
        scheduled_for=at - HOUR,
        available_at=at,
        status=EpiasJobStatus.PENDING,
        requirement=req1,
        provider_plant={"id": 901, "eic": "40X000000000091R"},
    )
    admission1 = background_admission.CycleAdmission(at)
    _ = admission1.withdrawn_editions()
    assert admission1.live_work_open(at) is False
    reconcile.reconcile(at, admission=admission1)
    assert admission1.live_work_open(at) is True

    EpiasCollectionJob.objects.all().delete()
    MeterRequirement.objects.all().delete()

    # Case 1b: A recovered receipt that settles into a retry (not completion) still writes
    # and must clear both CycleAdmission slots so later reconcile steps see the live retry.
    retry_day = at.date() - 2 * DAY
    retry_start = datetime.combine(retry_day, time.min, TIMEZONE)
    retry_end = datetime.combine(retry_day + DAY, time.min, TIMEZONE)
    retry_period = MeterPeriod.objects.create(
        collection=collection,
        period_start=retry_day,
        period_end=retry_day,
    )
    retry_meter_req = MeterRequest.objects.create(
        request_uuid=uuid4(),
        provider="epias",
        product=collection.source_kind,
        market_zone="TR",
        provider_identifier=collection.provider_plant_id,
        normalization_contract="epias_v1",
        period_start=retry_start.astimezone(UTC),
        period_end=retry_end.astimezone(UTC),
        wire_start_day=retry_day,
        wire_end_day=retry_day,
        endpoint="https://seffaflik.epias.com.tr/electricity-service/v1/generation/data/realtime-generation",
        requested_at=at - 2 * MINUTE,
    )
    MeterReceipt.objects.create(
        request=retry_meter_req,
        outcome=MeterReceiptOutcome.TRANSPORT,
        acquired_at=at - 2 * MINUTE,
        recorded_at=at - 2 * MINUTE,
        retryable=True,
        error_code="epias_timeout",
    )
    retry_req = MeterRequirement.objects.create(
        period=retry_period,
        check_key="recover:retry",
        reason=CheckReason.NIGHTLY,
        scheduled_for=at - HOUR,
        available_at=at - HOUR,
        status="running",
        attempts=1,
        lease_token=uuid4(),
        lease_expires_at=at - MINUTE,
        active_meter_request=retry_meter_req,
        background=False,
    )
    admission_retry = background_admission.CycleAdmission(at)
    assert admission_retry.withdrawn_editions() is not None
    assert admission_retry.live_work_open(at) is False
    reconcile.reconcile(at, admission=admission_retry)
    retry_req.refresh_from_db()
    assert retry_req.status == "pending"
    assert retry_req.available_at <= at + LEASE
    assert admission_retry._withdrawn_editions is None
    assert admission_retry.live_work_open(at) is True

    MeterRequirement.objects.all().delete()

    # Case 2: Partial failure in reconcile_method_facts (candidate 1 writes facts, candidate 2
    # raises OperationalError -> ItemsFailedError) still invalidates both slots so subsequent
    # reconcile checks re-evaluate live_work_open fresh and see the newly foreground projection.
    _, plant_ok = neutral_plant(monkeypatch, label="facts-ok")
    assert plant_ok.current_configuration is not None
    _, plant_bad = neutral_plant(monkeypatch, label="facts-bad")
    monkeypatch.setattr(timezone, "now", lambda: at)
    Region.objects.filter(pk=plant_bad.region_id).update(latitude=37.5, longitude=30.5)
    assert plant_bad.current_configuration is not None
    replace_rows(
        PlantConfiguration.objects.filter(pk=plant_bad.current_configuration.pk),
        latitude=37.5,
        longitude=30.5,
    )
    plant_bad.current_configuration.refresh_from_db()
    plant_bad.region.refresh_from_db()
    _seed_hosted_run(float(plant_ok.region.latitude), float(plant_ok.region.longitude), at - HOUR)
    _seed_hosted_run(37.5, 30.5, at - HOUR)

    target_day = at.date() - 3 * DAY
    coll2 = MeterCollection.objects.create(
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        eic="40X000000000092R",
        provider_plant_id=902,
        opened_at=at - 10 * DAY,
    )
    conn2 = EpiasConnection.objects.create(
        plant=plant_ok,
        provider_plant_id=902,
        eic="40X000000000092R",
        name="Facts site",
        connected_by=system1.admin,
    )
    sub2 = MeterSubscription.objects.create(
        connection=conn2,
        collection=coll2,
        meter_period_start=conn2.revision,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        plant=plant_ok,
        entry_market_day=at.date() - 10 * DAY,
        entry_floor_day=at.date() - 10 * DAY,
        entered_at=at - 10 * DAY,
        active=True,
    )
    _, _, prior_receipt, prior_ed = _seed_edition_with_receipt(
        coll2, target_day, acquired_at=at - 2 * DAY, total_mwh="1.0"
    )
    prior_job = EpiasCollectionJob.objects.create(
        plant=plant_ok,
        connection=conn2,
        subscription=sub2,
        configuration=plant_ok.current_configuration,
        connection_revision=conn2.revision,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=target_day,
        scheduled_for=at - 2 * DAY,
        available_at=at - 2 * DAY,
        status=EpiasJobStatus.SUCCEEDED,
        receipt=prior_receipt,
        provider_plant={"id": 902, "eic": "40X000000000092R"},
    )
    EpiasSnapshot.objects.create(
        job=prior_job,
        attempt=1,
        connection=conn2,
        configuration=plant_ok.current_configuration,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=target_day,
        provider_plant={"id": 902, "eic": "40X000000000092R"},
        endpoint="https://seffaflik.epias.com.tr/electricity-service/v1/generation/data/realtime-generation",
        collected_at=at - 2 * DAY,
        available_at=at - 2 * DAY,
        complete=True,
        readings=prior_ed.readings,
        raw_payload={},
        content_sha256=prior_ed.content_sha256,
        meter_publication=prior_ed.publication,
    )
    period2, _, new_receipt, _ = _seed_edition_with_receipt(
        coll2, target_day, acquired_at=at - HOUR, total_mwh="3.0"
    )
    period2.latest_receipt = new_receipt
    period2.save(update_fields=("latest_receipt",))
    EpiasCollectionJob.objects.create(
        plant=plant_ok,
        connection=conn2,
        subscription=sub2,
        configuration=plant_ok.current_configuration,
        connection_revision=conn2.revision,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=target_day,
        scheduled_for=at - HOUR,
        available_at=at,
        status=EpiasJobStatus.PENDING,
        receipt=new_receipt,
        provider_plant={"id": 902, "eic": "40X000000000092R"},
    )

    real_record = operator._record_candidate_facts

    def fail_bad(candidate: Any, moment: datetime) -> PlantMethodFacts | None:
        if candidate.plant_id == plant_bad.pk:
            raise OperationalError("simulated peer failure")
        return real_record(candidate, moment)

    monkeypatch.setattr(operator, "_record_candidate_facts", fail_bad)
    observed_weather_live: list[bool] = []
    real_weather_reconcile = weather_history_reconcile.reconcile_weather_feeds

    def observe_weather(moment: datetime, *, admission: Any = None) -> None:
        assert admission is not None
        observed_weather_live.append(admission.live_work_open(moment))
        real_weather_reconcile(moment, admission=admission)

    monkeypatch.setattr(reconcile, "reconcile_weather_feeds", observe_weather)

    admission2 = background_admission.CycleAdmission(at)
    assert admission2.withdrawn_editions() == set()
    assert admission2.live_work_open(at) is False
    with pytest.raises(ItemsFailedError) as err:
        reconcile.reconcile(at, admission=admission2)
    assert err.value.count == 1
    assert PlantMethodFacts.objects.filter(plant=plant_ok).exists()
    assert not PlantMethodFacts.objects.filter(plant=plant_bad).exists()
    assert observed_weather_live == [True]
    assert admission2._withdrawn_editions is None


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_same_cycle_live_work_and_retention_writes_reach_later_phases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at = QUIET_AT
    monkeypatch.setattr(timezone, "now", lambda: at)
    system, plant = make_plant(monkeypatch)
    dispatched(at)

    collection = MeterCollection.objects.create(
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        eic="40X000000000081R",
        provider_plant_id=801,
        opened_at=at - 10 * DAY,
    )
    conn = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=801,
        eic="40X000000000081R",
        name="Same-cycle site",
        connected_by=system.admin,
    )
    sub = MeterSubscription.objects.create(
        connection=conn,
        collection=collection,
        meter_period_start=conn.revision,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        plant=plant,
        entry_market_day=at.date() - 10 * DAY,
        entry_floor_day=at.date() - 10 * DAY,
        entered_at=at - 10 * DAY,
        active=True,
    )
    period, _, receipt, _ = _seed_edition_with_receipt(
        collection, at.date() - 5 * DAY, acquired_at=at - HOUR
    )
    period.latest_receipt = receipt
    period.save(update_fields=("latest_receipt",))
    EpiasCollectionJob.objects.create(
        plant=plant,
        connection=conn,
        subscription=sub,
        configuration=plant.current_configuration,
        connection_revision=conn.revision,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=at.date() - 5 * DAY,
        scheduled_for=at - HOUR,
        available_at=at,
        status=EpiasJobStatus.PENDING,
        receipt=receipt,
        provider_plant={"id": 801, "eic": "40X000000000081R"},
    )

    live_calls = 0
    real_live = retrospective_throttle.live_work_open

    def spy_live(*args: Any, **kwargs: Any) -> bool:
        nonlocal live_calls
        live_calls += 1
        return real_live(*args, **kwargs)

    monkeypatch.setattr(retrospective_throttle, "live_work_open", spy_live)
    # The method phase opening a MorningOpportunity at 06:25:00 blocks metering & reconcile in
    # the same cycle with the same two evaluations.
    at_catchup = datetime(2026, 11, 10, 6, 25, 0, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: at_catchup)
    WeatherService.objects.update_or_create(
        mode=Mode.PAID, defaults={"unverified_opening_weight": 0.1}
    )
    with transaction.atomic():
        feed = ensure_weather_feed(40.0, 29.0, "Europe/Istanbul", at_catchup - DAY)
    # Mark feed caught up so the background phase has no ready weather candidate; only metering
    # and reconcile evaluate admission, sharing two live_work_open calls across the cycle.
    feed.next_work_at = None
    feed.next_work_tier = None
    feed.save(update_fields=("next_work_at", "next_work_tier"))
    live_calls = 0
    broker2 = StubBroker()
    actors2 = register_actors(broker2)
    with override_settings(PYRACAST_OPENMETEO_API_KEY="test-only-WEATHER"):
        for _, operation in phases(actors2, at_catchup):
            assert not operation().error
    assert MorningOpportunity.objects.filter(
        check_at=datetime(2026, 11, 10, 6, 25, tzinfo=UTC)
    ).exists()
    queued2 = [Message.decode(raw).actor_name for raw in broker2.queues[METERING.queue].queue]
    assert METERING.actor not in queued2
    broker2.close()
    assert live_calls == 1

    # Expired ProductionImportJob purged by retention unblocks the background phase. The
    # method phase stays out: the morning look it opens would be live work of its own.
    MorningOpportunity.objects.filter(status=MorningOpportunityStatus.PENDING).update(
        status=MorningOpportunityStatus.SUPERSEDED
    )
    EpiasCollectionJob.objects.all().delete()
    monkeypatch.setattr(timezone, "now", lambda: at)
    expired_import = ProductionImportJob.objects.create(
        plant=plant,
        configuration=plant.current_configuration,
        actor=system.member,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        code_run=plant.current_configuration.code_run,
        capacity_revision=capacity_of(plant).revision,
        file_name="expired.csv",
        file_sha256="b" * 64,
        file_size=1,
        file_format=ProductionImportFormat.CSV,
        file_bytes=b"x",
        status=ProductionImportJobStatus.UPLOADED,
        cutoff_at=at - DAY,
        dispatched_at=at - MINUTE,
        available_at=at - 2 * DAY,
        expires_at=at - MINUTE,
    )
    assert not free_places(at, Resource.COMPUTATION)
    facts = PlantMethodFacts.objects.create(
        plant=plant,
        revision=1,
        altitude_m=750.0,
        latitude=plant.region.latitude,
        longitude=plant.region.longitude,
        history_from=at.date() - 30 * DAY,
        recorded_at=at - 10 * DAY,
        origin=MethodFactsOrigin.PERSON,
        actor=system.admin,
        reason="test",
    )
    MethodSlotJob.objects.create(
        plant=plant,
        slot_at=at.replace(hour=5, minute=40),
        available_at=at.replace(hour=5, minute=40),
        status=SlotStatus.SUCCEEDED,
    )
    request = RetrospectiveRequest.objects.create(
        plant=plant,
        capacity=capacity_of(plant),
        facts=facts,
        actor=system.admin,
        first_day=at.date() - 2 * DAY,
        last_day=at.date() - 2 * DAY,
        times=["05:40"],
        created_at=at - HOUR,
    )
    unit = RetrospectiveUnit.objects.create(
        request=request,
        target_date=at.date() - 2 * DAY,
        slot_at=at - 2 * DAY,
        status=UnitStatus.PENDING,
        available_at=at - MINUTE,
    )
    broker3 = StubBroker()
    actors3 = register_actors(broker3)
    for name, operation in phases(actors3, at):
        if name == "method":
            continue
        assert not operation().error
    sent = [Message.decode(held) for held in broker3.queues[RETROSPECTIVE_UNIT.queue].queue]
    assert [(message.actor_name, message.args) for message in sent].count(
        (RETROSPECTIVE_UNIT.actor, (unit.pk,))
    ) == 1
    broker3.close()
    expired_import.refresh_from_db()
    assert expired_import.status == ProductionImportJobStatus.EXPIRED
    unit.refresh_from_db()
    assert unit.dispatched_at is not None


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_delivery_health_counts_match_listed_across_all_checks_and_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day = date(2026, 11, 10)
    t_early = datetime(2026, 11, 10, 5, 45, tzinfo=UTC)
    t_mid = datetime(2026, 11, 10, 5, 57, tzinfo=UTC)
    t_late = datetime(2026, 11, 10, 6, 5, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: t_late)

    # Plant A (ordinary): enrolled,
    # morning_weather_late (3 mornings), weather_unreadable (both yesterday & today 05:55),
    # tomorrow_missing on today's morning, invalid recipient, and failed notification.
    sys_a, plant_a = neutral_plant(monkeypatch, label="par-a")
    facts_a = enroll(sys_a, plant_a, monkeypatch, at=t_late - 20 * DAY)
    monkeypatch.setattr(timezone, "now", lambda: t_late)

    # Plant B (ordinary).
    region_b = Region.objects.create(
        tenant=sys_a.tenant,
        name="Site par-b",
        latitude=40.1,
        longitude=30.1,
        timezone="Europe/Istanbul",
    )
    Region.objects.filter(pk=region_b.pk).update(
        status="approved",
        approved_revision=1,
        approved_at=t_late,
    )

    # Plant C (internal).
    internal_tenant = Tenant.objects.create(name="Tenant par-c", is_internal=True)
    region_c = Region.objects.create(
        tenant=internal_tenant,
        name="Site par-c",
        latitude=40.2,
        longitude=30.2,
        timezone="Europe/Istanbul",
    )
    Region.objects.filter(pk=region_c.pk).update(
        status="approved",
        approved_revision=1,
        approved_at=t_late,
    )

    # Yesterday live paid issue for plant_a (enrolled; no issue for today's 05:40 reference yet ->
    # tomorrow_missing is 0 at 05:45/05:57 and 1 at 06:05!).
    yday_ref = datetime(2026, 11, 9, 5, 40, tzinfo=UTC)
    today_ref = datetime(2026, 11, 10, 5, 40, tzinfo=UTC)
    held_issue(
        facts_a,
        day=date(2026, 11, 10),
        slot=yday_ref,
        issued_at=yday_ref,
        origin=MethodIssueOrigin.LIVE,
    )

    # morning_weather_late (3 recent mornings) + weather_unreadable on yesterday & today 05:55.
    for offset in (0, 1, 2):
        ref = today_ref - timedelta(days=offset)
        slot_job = MethodSlotJob.objects.create(
            plant=plant_a,
            slot_at=ref,
            available_at=ref,
            status=SlotStatus.SUCCEEDED,
        )
        run_iso = gate_run(Member.ICON_GLOBAL, ref).isoformat()
        check_time = ref + timedelta(minutes=15)
        MethodCheck.objects.create(
            job=slot_job,
            check_at=check_time,
            started_at=check_time,
            finished_at=check_time if offset > 0 else datetime(2026, 11, 10, 5, 56, tzinfo=UTC),
            runs=[{"member": Member.ICON_GLOBAL.value, "run": run_iso, "outcome": "invalid"}],
            issued=[],
            late_days=[ref.date().isoformat()],
            meter_day_complete=True,
        )

    # Market response changed on plant_a (EpiasCollectionJob failed with response_changed).
    conn_a = EpiasConnection.objects.create(
        plant=plant_a,
        provider_plant_id=955,
        eic="40X000000000055R",
        name="Changed site",
        connected_by=sys_a.admin,
    )
    seed_activation(conn_a, t_late - 2 * DAY, code_run_start=conn_a.revision)
    assert plant_a.current_configuration is not None
    EpiasCollectionJob.objects.create(
        plant=plant_a,
        connection=conn_a,
        configuration=plant_a.current_configuration,
        connection_revision=conn_a.revision,
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        target_date=day - DAY,
        scheduled_for=t_early - HOUR,
        available_at=t_early - HOUR,
        status=EpiasJobStatus.FAILED,
        last_error=EpiasJobError.RESPONSE_CHANGED,
        attempt_ended_at=t_early - MINUTE,
        provider_plant={"id": 955, "eic": "40X000000000055R"},
    )

    # Deliveries, mail (ordinary + internal).
    sched_a = ReminderSchedule.objects.create(
        region=sys_a.region, enabled=True, effective_from=t_early - DAY
    )
    sched_b = ReminderSchedule.objects.create(
        region=region_b, enabled=True, effective_from=t_early - DAY
    )
    store(sched_a, ["bad-a"])
    store(sched_b, ["valid@example.test"])
    sched_c = ReminderSchedule.objects.create(
        region=region_c, enabled=True, effective_from=t_early - DAY
    )
    store(sched_c, ["bad-c"])
    NotificationDelivery.objects.create(
        schedule=sched_a,
        region_revision=sys_a.region.revision,
        scheduled_for=t_early - HOUR,
        preparation_deadline=t_early - HOUR,
        available_at=t_early - HOUR,
        status="failed",
    )
    OutboundMail.objects.create(
        kind=OutboundMailKind.PASSWORD_CHANGED,
        recipient="internal@example.test",
        language="en",
        status=OutboundMailStatus.FAILED,
        created_at=t_early - HOUR,
        available_at=t_early - HOUR,
        expires_at=t_early + DAY,
        finished_at=t_early - MINUTE,
        context={},
    )
    MailRefusal.objects.create(
        address_digest="0" * 64,
        address="no@gol.example",
        source=RefusalSource.PHONE,
        refused_at=t_early - 10 * DAY,
    )
    platform_scopes = {
        "weather",
        "weather_centres",
        "older_weather",
        "grid",
        "official_schedules",
        "market_incidents",
        "market_account",
        "market_acquisitions",
        "market_prices",
        "dollar_rates",
        "outreach",
        "outreach_refusals",
        "forecast_past",
    }

    def assert_parity(at: datetime, lag: timedelta) -> None:
        window = Window(at, lag)
        counts, internal_counts, silent_counts = health_module._counts(window)
        assert set(counts) == {item.key for item in CHECKS}
        for item in CHECKS:
            if item.scope == "weather":
                continue
            counted = counts[item.key] + silent_counts.get(item.key, 0)
            expected_count = (
                health_count(item.key, at, lag)
                if item.scope == "weather_centres"
                else listed(item, window).count()
            )
            assert counted == expected_count, (at, item.key)
            if item.scope not in platform_scopes:
                internal_qs = TABLES[item.scope]().filter(
                    item.condition(window), health_module._internal(item.scope)
                )
                assert internal_counts[item.key] == internal_qs.count(), (at, item.key)

    # Test with 1 invalid recipient, 2 invalid recipients, and 0 invalid recipients across
    # all three morning-boundary timestamps (05:45, 05:57, 06:05 UTC).
    assert_parity(t_early, timedelta(minutes=5))
    store(sched_b, ["bad-b"])
    assert_parity(t_mid, timedelta(minutes=10))
    store(sched_a, ["ok-a@example.test"])
    store(sched_b, ["ok-b@example.test"])
    assert_parity(t_late, timedelta(minutes=15))

    # Confirm the boundary timestamps actually distinguished tomorrow_missing.
    assert health_module._counts(Window(t_early, timedelta(minutes=5)))[0]["tomorrow_missing"] == 0
    assert health_module._counts(Window(t_mid, timedelta(minutes=10)))[0]["tomorrow_missing"] == 0
    assert health_module._counts(Window(t_late, timedelta(minutes=15)))[0]["tomorrow_missing"] == 1
    assert (
        health_module._counts(Window(t_late, timedelta(minutes=5)))[1][
            "invalid_reminder_recipients"
        ]
        == 1
    )


def _subscribed_meter(
    monkeypatch: pytest.MonkeyPatch,
    at: datetime,
    source_kind: EpiasSourceKind = EpiasSourceKind.REALTIME_GENERATION,
    *,
    label: str = "",
) -> tuple[System, MeterSubscription]:
    system, plant = make_plant(monkeypatch, label=label)
    eic = "40X000000000001R"
    collection, _ = MeterCollection.objects.get_or_create(
        source_kind=source_kind,
        eic=eic,
        provider_plant_id=701,
        opened_at=at - 500 * DAY,
    )
    connection = EpiasConnection.objects.create(
        plant=plant,
        provider_plant_id=701,
        eic=eic,
        name="Site",
        connected_by=system.admin,
    )
    first_day = at.date() - 500 * DAY
    subscription = MeterSubscription.objects.create(
        connection=connection,
        collection=collection,
        meter_period_start=connection.revision,
        source_kind=collection.source_kind,
        plant=plant,
        entry_market_day=first_day,
        entry_floor_day=first_day,
        entered_at=at - 500 * DAY,
        active=True,
    )
    return system, subscription


def _reading_job(
    subscription: MeterSubscription, at: datetime, day: date, **values: Any
) -> EpiasCollectionJob:
    collection = subscription.collection
    fields = {
        "plant": subscription.plant,
        "connection": subscription.connection,
        "configuration": subscription.plant.current_configuration,
        "connection_revision": subscription.connection.revision,
    }
    return EpiasCollectionJob(
        subscription=subscription,
        source_kind=collection.source_kind,
        target_date=day,
        scheduled_for=at,
        available_at=at,
        provider_plant={"id": collection.provider_plant_id, "eic": collection.eic},
        **(fields | values),
    )


def _known_day(job: EpiasCollectionJob, day: date, at: datetime) -> EpiasSnapshot:
    return EpiasSnapshot(
        job=job,
        attempt=1,
        connection=job.connection,
        configuration=job.configuration,
        target_date=day,
        source_kind=job.source_kind,
        provider_plant=job.provider_plant,
        collected_at=at,
        available_at=at,
        raw_payload={},
        readings=[],
        content_sha256="0" * 64,
        complete=True,
    )


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_the_live_work_question_costs_no_more_with_400_readings_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at = QUIET_AT
    _, subscription = _subscribed_meter(monkeypatch, at)
    waiting = []
    for age in range(2, 402):
        day = at.date() - age * DAY
        period, _, receipt, _ = _seed_edition_with_receipt(
            subscription.collection, day, acquired_at=at - HOUR
        )
        MeterPeriod.objects.filter(pk=period.pk).update(latest_receipt=receipt)
        waiting.append(_reading_job(subscription, at, day, receipt=receipt))

    def statements() -> int:
        with captured_statements() as asked:
            assert not live_work_open(at)
        return len(asked)

    EpiasCollectionJob.objects.bulk_create(waiting[:1])
    alone = statements()
    EpiasCollectionJob.objects.bulk_create(waiting[1:])
    assert statements() == alone

    # Any known day may have a correction, so a negative answer requires judging every reading.
    EpiasSnapshot.objects.bulk_create(_known_day(job, job.target_date, at) for job in waiting)
    judged: list[date] = []

    def classify(
        jobs: Sequence[EpiasCollectionJob], _now: datetime
    ) -> dict[int, ProjectionPriority]:
        judged.extend(job.target_date for job in jobs)
        return {job.pk: ProjectionPriority(foreground=False, deadline=None) for job in jobs}

    assert not live_work_open(at, classify=classify)
    assert judged == [job.target_date for job in waiting]


def _awaited_check(period: MeterPeriod, at: datetime, **values: Any) -> MeterRequirement:
    return MeterRequirement.objects.create(
        period=period,
        check_key=uuid4().hex,
        reason=CheckReason.INITIAL,
        background=True,
        scheduled_for=at,
        available_at=at,
        **values,
    )


@pytest.mark.django_db
def test_the_live_work_question_finds_an_urgent_settlement_after_20_other_readings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at = QUIET_AT
    _, subscription = _subscribed_meter(monkeypatch, at, EpiasSourceKind.SETTLEMENT_INJECTION)
    last = at.date() - 10 * DAY
    earliest = last - 20 * DAY
    periods = [
        MeterPeriod.objects.create(
            collection=subscription.collection, period_start=last - age * DAY, period_end=last
        )
        for age in range(21)
    ]
    seed_completed_meter_history([_awaited_check(period, at) for period in periods], now=at)
    source = EpiasCollectionJob.objects.get(subscription=subscription, target_date=last)
    _known_day(source, last, at).save()

    def classify(
        jobs: Sequence[EpiasCollectionJob], _now: datetime
    ) -> dict[int, ProjectionPriority]:
        return {
            job.pk: ProjectionPriority(foreground=job.target_date == earliest, deadline=None)
            for job in jobs
        }

    assert live_work_open(at, classify=classify)


@pytest.mark.django_db
def test_only_arrived_readings_of_yesterday_or_a_known_day_are_judged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at = QUIET_AT
    # Only this source answers for several days at once.
    system, subscription = _subscribed_meter(monkeypatch, at, EpiasSourceKind.SETTLEMENT_INJECTION)
    plant, collection = subscription.plant, subscription.collection
    connection, configuration = subscription.connection, plant.current_configuration
    assert configuration is not None
    neighbour = second_plant(system, monkeypatch)
    yesterday = at.astimezone(TIMEZONE).date() - DAY
    old = yesterday - 40 * DAY

    def known(day: date, **values: Any) -> None:
        source = _reading_job(subscription, at, day, status="succeeded", **values)
        source.save()
        _known_day(source, day, at).save()

    def known_before_the_configuration_changed() -> None:
        known(old)
        newer = PlantConfiguration.objects.get(pk=configuration.pk)
        newer.pk, newer.revision, newer._state.adding = None, configuration.revision + 1, True
        newer.save()
        Plant.objects.filter(pk=plant.pk).update(current_configuration=newer)
        plant.current_configuration = newer

    def known_before_the_code_was_replaced() -> None:
        known(old)
        connection.revision += 1
        connection.save()

    def known_at_the_neighbour() -> None:
        linked = EpiasConnection.objects.create(
            plant=neighbour, provider_plant_id=702, eic="40X000000000002P", name="Neighbour"
        )
        known(
            old,
            plant=neighbour,
            connection=linked,
            configuration=neighbour.current_configuration,
        )

    days: dict[str, tuple[bool, date, date, Callable[[], None]]] = {
        "yesterday": (True, yesterday, yesterday, lambda: None),
        "a month that ends yesterday": (True, yesterday - 29 * DAY, yesterday, lambda: None),
        "an unknown day": (False, old, old, lambda: None),
        "a known day": (True, old, old, lambda: known(old)),
        "the day after a known one": (False, old, old, lambda: known(old - DAY)),
        "a month with a known day": (True, old - 9 * DAY, old + 9 * DAY, lambda: known(old)),
        "before a new configuration": (True, old, old, known_before_the_configuration_changed),
        "before a new code": (True, old, old, known_before_the_code_was_replaced),
        "known at another plant": (False, old, old, known_at_the_neighbour),
    }

    def awaited(first: date, last: date) -> dict[str, Any]:
        period = MeterPeriod.objects.create(
            collection=collection, period_start=first, period_end=last
        )
        return {"requirement": _awaited_check(period, at)}

    def given_up(first: date, last: date) -> dict[str, Any]:
        reading = awaited(first, last)
        MeterRequirement.objects.update(status="superseded")
        return reading

    def arrives(check: MeterRequirement) -> dict[str, Any]:
        # An active subscription would get a job here, beside the one that `judged` makes.
        MeterSubscription.objects.update(active=False)
        seed_completed_meter_history([check], now=at - HOUR)
        MeterSubscription.objects.update(active=True)
        check.refresh_from_db()
        return {"requirement": check, "receipt": check.receipt}

    def answered(first: date, last: date) -> dict[str, Any]:
        return arrives(awaited(first, last)["requirement"])

    def asked_again(first: date, last: date) -> dict[str, Any]:
        reading = answered(first, last)
        _awaited_check(reading["requirement"].period, at, generation=5)
        return reading

    def answered_again(first: date, last: date) -> dict[str, Any]:
        reading = answered(first, last)
        arrives(_awaited_check(reading["requirement"].period, at, generation=5))
        return reading

    def held(first: date, last: date) -> dict[str, Any]:
        reading = answered(first, last)
        MeterRequirement.objects.update(status="superseded")
        return {"receipt": reading["receipt"]}

    def held_and_replaced(first: date, last: date) -> dict[str, Any]:
        reading = held(first, last)
        MeterPeriod.objects.update(latest_receipt=None)
        return reading

    def withdrawn(first: date, last: date) -> dict[str, Any]:
        reading = answered(first, last)
        edition = reading["receipt"].edition
        MeterWithdrawal.objects.create(
            edition=edition,
            starts_at=edition.period_start,
            ends_at=edition.period_end,
            notice_reference="notice",
            notice_sha256="0" * 64,
            reason="wrong",
            effective_at=at - HOUR,
            recorded_by=system.admin,
        )
        return reading

    readings: dict[Callable[[date, date], dict[str, Any]], bool] = {
        awaited: False,
        given_up: False,
        answered: True,
        asked_again: True,
        answered_again: False,
        withdrawn: False,
        held: True,
        held_and_replaced: False,
    }

    def judged(first: date, last: date, reading: dict[str, Any]) -> bool:
        waiting = _reading_job(
            subscription, at, first, period_end_day=last if last != first else None, **reading
        )
        waiting.save()
        seen: list[int] = []

        def classify(
            jobs: Sequence[EpiasCollectionJob], _now: datetime
        ) -> dict[int, ProjectionPriority]:
            seen.extend(job.pk for job in jobs)
            return {job.pk: ProjectionPriority(foreground=True, deadline=None) for job in jobs}

        assert live_work_open(at, classify=classify) == bool(seen)
        assert seen in ([], [waiting.pk])
        return bool(seen)

    answers, expected = {}, {}
    for name, (urgent, first, last, know) in days.items():
        for wait, current in readings.items():
            with transaction.atomic():
                know()
                answers[name, wait.__name__] = judged(first, last, wait(first, last))
                transaction.set_rollback(True)
            plant.current_configuration = configuration
            connection.refresh_from_db()
            expected[name, wait.__name__] = urgent and current
    assert answers == expected


@pytest.mark.django_db
@pytest.mark.parametrize("planner", ["", "nestloop", "hashjoin", "indexscan, bitmapscan"])
def test_the_live_work_question_looks_nothing_up_for_readings_that_have_not_arrived(
    monkeypatch: pytest.MonkeyPatch, planner: str
) -> None:
    at = QUIET_AT
    _, subscription = _subscribed_meter(monkeypatch, at)
    days = [at.date() - age * DAY for age in range(2, 3002)]
    periods = MeterPeriod.objects.bulk_create(
        MeterPeriod(collection=subscription.collection, period_start=day, period_end=day)
        for day in days
    )
    checks = MeterRequirement.objects.bulk_create(
        MeterRequirement(
            period=period,
            check_key="initial",
            reason=CheckReason.INITIAL,
            background=True,
            scheduled_for=at,
            available_at=at,
        )
        for period in periods
    )
    known = _reading_job(subscription, at, days[0], status="succeeded")
    known.save()
    EpiasSnapshot.objects.bulk_create(_known_day(known, day, at) for day in days)
    EpiasCollectionJob.objects.bulk_create(
        _reading_job(subscription, at, day, requirement=check)
        for day, check in zip(days, checks, strict=True)
    )
    arrived = days[:3]
    seed_completed_meter_history(checks[:3], now=at - HOUR)

    question: list[tuple[str, Any]] = []
    judged: list[date] = []

    def remember(
        execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
    ) -> Any:
        if "metering_epiassnapshot" in sql:
            question.append((sql, params))
        return execute(sql, params, many, context)

    def classify(
        jobs: Sequence[EpiasCollectionJob], _now: datetime
    ) -> dict[int, ProjectionPriority]:
        judged.extend(job.target_date for job in jobs)
        return {job.pk: ProjectionPriority(foreground=False, deadline=None) for job in jobs}

    with database.execute_wrapper(remember):
        assert not live_work_open(at, classify=classify)
    assert judged == arrived

    [(sql, params)] = question
    with database.cursor() as cursor:
        cursor.execute("ANALYZE")
        for method in filter(None, planner.split(", ")):
            cursor.execute(f"SET LOCAL enable_{method} = off")
        cursor.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}", params)
        [[[plan]]] = cursor.fetchall()

    def looked_up(node: dict[str, Any]) -> Iterator[int]:
        if node.get("Parent Relationship") == "SubPlan":
            yield node["Actual Loops"]
        for child in node.get("Plans", ()):
            yield from looked_up(child)

    # One look for a newer answer and one for the known days, for each reading that arrived.
    assert sum(looked_up(plan["Plan"])) == 2 * len(arrived)


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_idle_one_plant_quiet_cycle_stays_within_statement_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keep_the_whole_copy(QUIET_AT)
    _seed_idle_plant(QUIET_AT, monkeypatch)
    broker = StubBroker()
    actors = register_actors(broker)

    def measure() -> tuple[int, dict[str, int]]:
        per_phase: dict[str, int] = {}
        with captured_statements() as total:
            for name, operation in phases(actors, QUIET_AT):
                with captured_statements() as phase_statements:
                    assert not operation().error
                per_phase[name] = len(phase_statements)
        return len(total), per_phase

    first, first_phases = measure()
    ordinary, ordinary_phases = measure()
    broker.close()
    assert first <= 144, (first, first_phases)
    assert first_phases["reconcile"] <= 20, first_phases
    assert first_phases["metering"] <= 57, first_phases
    assert ordinary <= 144, (ordinary, ordinary_phases)
    assert ordinary_phases["reconcile"] <= 18, ordinary_phases


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_idle_one_plant_busy_window_cycle_stays_within_statement_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_idle_plant(BUSY_AT, monkeypatch)
    broker = StubBroker()
    actors = register_actors(broker)
    per_phase: dict[str, int] = {}
    with captured_statements() as total:
        for name, operation in phases(actors, BUSY_AT):
            with captured_statements() as phase_statements:
                assert not operation().error
            per_phase[name] = len(phase_statements)
    broker.close()
    assert len(total) <= 121, (len(total), per_phase)
    assert per_phase["metering"] <= 44, per_phase


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_sent_mail_cycle_at_1600_matches_statement_count_without_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support.method_email import enroll_reminder, finished_morning
    from tests.support.method_email import issue as seed_issue

    at_1600 = datetime(2026, 11, 10, 13, 0, tzinfo=UTC)
    mail_time = datetime(2026, 11, 10, 6, 0, tzinfo=UTC)
    tomorrow = date(2026, 11, 11)
    system = _seed_idle_plant(at_1600, monkeypatch)
    facts = enroll_reminder(system, monkeypatch, at=mail_time - HOUR)
    finished_morning(facts.plant, mail_time)
    seed_issue(facts, tomorrow, mail_time - HOUR, 50)
    schedule = ReminderSchedule.objects.get(region=system.region)
    schedule.effective_from = mail_time - HOUR
    schedule.save(update_fields=("effective_from",))
    NotificationDelivery.objects.filter(schedule=schedule).delete()

    monkeypatch.setattr(timezone, "now", lambda: mail_time)
    (delivery_id,) = enqueue_due(mail_time)
    assert process_notification(delivery_id, mail_time)
    sent = NotificationDelivery.objects.get(pk=delivery_id)
    assert sent.status == "sent"
    assert sent.method_issue is not None
    assert sent.method_issue.target_date == tomorrow

    monkeypatch.setattr(timezone, "now", lambda: at_1600)
    dispatched(at_1600)
    # Warm up non-notification phases so only the steady-state 16:00 cycle is measured.
    warm_broker = StubBroker()
    warm_actors = register_actors(warm_broker)
    for _, operation in phases(warm_actors, at_1600):
        assert not operation().error
    warm_broker.close()
    MethodSlotJob.objects.update(
        status=SlotStatus.SUCCEEDED, lease_token=None, lease_expires_at=None
    )

    def measure_cycle() -> tuple[int, dict[str, int]]:
        update_schedule._not_material_memo.clear()
        broker = StubBroker()
        actors = register_actors(broker)
        per_phase: dict[str, int] = {}
        with captured_statements() as statements:
            for name, operation in phases(actors, at_1600):
                with captured_statements() as phase_statements:
                    assert not operation().error
                per_phase[name] = len(phase_statements)
        broker.close()
        return len(statements), per_phase

    sent_total, sent_per_phase = measure_cycle()
    NotificationDelivery.objects.filter(pk=sent.pk).update(status="skipped")
    without_total, without_per_phase = measure_cycle()

    assert sent_per_phase["notifications"] == without_per_phase["notifications"], (
        sent_per_phase,
        without_per_phase,
    )
    assert sent_total == without_total, (
        sent_total,
        without_total,
        sent_per_phase,
        without_per_phase,
    )


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
@pytest.mark.parametrize("kind", list(EpiasSourceKind))
def test_repeated_answers_skip_plant_windows_and_hour_payloads(
    monkeypatch: pytest.MonkeyPatch,
    kind: EpiasSourceKind,
) -> None:
    from pyracast.method_forecasts.projection_priority import projection_priorities

    at = QUIET_AT
    subscribers = [_subscribed_meter(monkeypatch, at, kind, label=str(i))[1] for i in range(10)]
    settlement = kind == EpiasSourceKind.SETTLEMENT_INJECTION
    for sub in subscribers:
        if settlement:
            sub.connection.settlement_plant_id = sub.collection.provider_plant_id
            sub.connection.save(update_fields=("settlement_plant_id",))
        seed_activation(sub.connection, at - 180 * DAY)
    waiting = []
    snapshots = []
    for age in range(2, 102):
        day = at.date() - age * DAY
        period, _, receipt, edition = _seed_edition_with_receipt(
            subscribers[0].collection, day, acquired_at=at - HOUR
        )
        MeterPeriod.objects.filter(pk=period.pk).update(latest_receipt=receipt)
        for sub in subscribers:
            job = _reading_job(
                sub, at, day, receipt=receipt, period_end_day=day if settlement else None
            )
            waiting.append(job)
            known = _known_day(job, day, at)
            known.readings = edition.readings
            known.meter_publication = edition.publication
            snapshots.append(known)
    EpiasCollectionJob.objects.bulk_create(waiting)
    EpiasSnapshot.objects.bulk_create(snapshots)
    with captured_statements() as statements:
        assert (
            pending_epias_ids(
                at, limit=10, include_background=False, classify=projection_priorities
            )
            == []
        )
    assert len(statements) <= 8
    assert not any(
        'FROM "plants_plantmethodfacts"' in q
        or ', "metering_epiassnapshot"."readings" AS' in q.split(" FROM ")[0]
        for q in statements
    )
    assert pending_epias_ids(at, limit=10, classify=projection_priorities) == [
        job.pk for job in waiting[:10]
    ]


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_shared_feed_keeps_each_plants_meter_identity_at_the_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.metering.meter_periods import meter_identities_at

    at = QUIET_AT
    current, changed, disabled = [
        _subscribed_meter(monkeypatch, at, label=label)[1]
        for label in ("current", "changed", "disabled")
    ]
    for sub in (current, changed, disabled):
        seed_activation(sub.connection, at - DAY)
    EpiasConnection.objects.filter(pk=changed.connection_id).update(provider_plant_id=702)
    EpiasConnection.objects.filter(pk=disabled.connection_id).update(enabled=False)
    identities = meter_identities_at(
        [current.plant_id, changed.plant_id, disabled.plant_id], effective_at=at, known_at=at
    )
    assert set(identities) == {current.plant_id}
    assert identities[current.plant_id].connection_id == current.connection_id


@pytest.mark.django_db
@pytest.mark.parametrize("held", [True, False])
def test_recovery_ignores_a_fully_withdrawn_answer_without_a_job(
    monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    from pyracast.metering.models import MeterWithdrawal
    from pyracast.metering.subscriptions import feeds_missing_projections

    at = QUIET_AT
    system, sub = _subscribed_meter(monkeypatch, at)
    period, _, receipt, edition = _seed_edition_with_receipt(
        sub.collection, at.date() - 3 * DAY, acquired_at=at - HOUR
    )
    if held:
        MeterPeriod.objects.filter(pk=period.pk).update(latest_receipt=receipt)
    else:
        _awaited_check(period, at, status="completed", receipt=receipt, generation=1)
    feeds = {sub.collection_id}
    assert feeds_missing_projections(feeds, at) == feeds
    MeterWithdrawal.objects.create(
        edition=edition,
        starts_at=edition.period_start,
        ends_at=edition.period_end,
        notice_reference="Correction",
        notice_sha256="a" * 64,
        reason="Recalled",
        effective_at=at,
        recorded_by=system.admin,
    )
    assert not feeds_missing_projections(feeds, at)


@pytest.mark.django_db
@pytest.mark.parametrize("clipped", [True, False])
def test_settlement_after_ten_repeats_can_restore_only_an_eligible_realtime_hour(
    monkeypatch: pytest.MonkeyPatch, clipped: bool
) -> None:
    from pyracast.metering.models import MeterWithdrawal
    from pyracast.method_forecasts import projection_priority as priority
    from pyracast.method_forecasts.inputs import MeterWindow
    from pyracast.plants.measurements import select_configuration_provider_hours

    at = QUIET_AT
    system, sub = _subscribed_meter(monkeypatch, at, EpiasSourceKind.SETTLEMENT_INJECTION)
    sub.connection.settlement_plant_id = sub.collection.provider_plant_id
    sub.connection.save(update_fields=("settlement_plant_id",))
    seed_activation(sub.connection, at - 90 * DAY)
    monkeypatch.setattr(
        priority, "_plant_meter_window", lambda *_: MeterWindow(at - 60 * DAY, at, at)
    )
    for age in range(2, 13):
        day = at.date() - age * DAY
        period, _, receipt, edition = _seed_edition_with_receipt(
            sub.collection, day, acquired_at=at - HOUR
        )
        MeterPeriod.objects.filter(pk=period.pk).update(latest_receipt=receipt)
        job = _reading_job(sub, at, day, receipt=receipt, period_end_day=day)
        job.save()
        known = _known_day(job, day, at)
        known.meter_publication = edition.publication
        known.readings = edition.readings[1:] if clipped and age == 12 else edition.readings
        known.save()
    if not clipped:
        MeterWithdrawal.objects.create(
            edition=edition,
            starts_at=edition.period_start,
            ends_at=edition.period_start + HOUR,
            notice_reference="First hour",
            notice_sha256="b" * 64,
            reason="Recalled",
            effective_at=at,
            recorded_by=system.admin,
        )
    feed = MeterCollection.objects.create(
        source_kind=EpiasSourceKind.REALTIME_GENERATION,
        provider_plant_id=sub.connection.provider_plant_id,
        eic=sub.connection.eic,
        opened_at=sub.entered_at,
    )
    realtime_sub = MeterSubscription.objects.create(
        collection=feed,
        connection=sub.connection,
        plant=sub.plant,
        source_kind=feed.source_kind,
        meter_period_start=sub.meter_period_start,
        entry_market_day=sub.entry_market_day,
        entry_floor_day=sub.entry_floor_day,
        entered_at=sub.entered_at,
    )
    realtime = _reading_job(realtime_sub, at, day, status="succeeded")
    realtime.save()
    prior = _known_day(realtime, day, at)
    prior.readings = edition.readings
    prior.save()
    hours = select_configuration_provider_hours(
        [job.configuration], edition.period_start, edition.period_end, at
    )
    assert [h.source for h in hours] == [realtime.source_kind] + [job.source_kind] * 23
    assert pending_epias_ids(
        at, limit=10, include_background=False, classify=priority.projection_priorities
    ) == ([job.pk] if clipped else [])

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from django.db import OperationalError, transaction
from django.test import override_settings
from django.utils import timezone
from dramatiq import Message
from dramatiq.brokers.stub import StubBroker

from pyracast.background.deadlines import LEASE
from pyracast.background.failures import BACK_OFF, Deferrals, ItemsFailedError
from pyracast.epias import TIMEZONE
from pyracast.forecasts.models import CollectionEndpoint, CollectionJob, CollectionJobStatus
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
    WithdrawalProjectionContext,
    pending_epias_ids,
    withdrawal_projection_context,
)
from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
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
    background_projections_allowed,
    unit_in_flight,
)
from pyracast.method_forecasts.models import (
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
from pyracast.method_forecasts.weather_feeds import ensure_weather_feed
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.openmeteo.access import Mode
from pyracast.orchestration import reconcile
from pyracast.orchestration.dispatcher import phases, record_dispatch_phase
from pyracast.orchestration.kinds import METERING, RETROSPECTIVE_UNIT, register_actors
from pyracast.plants.models import (
    CalibrationRun,
    CalibrationStatus,
    MeasurementBasis,
    MethodFactsOrigin,
    PlantMethodFacts,
    ProductionImportFormat,
    ProductionImportJob,
    ProductionImportJobStatus,
)
from pyracast.regions.models import Region
from tests.support.budgets import captured_statements
from tests.support.delivery_health import dispatched, recent_forecast
from tests.support.domain import System, make_system, provider_key
from tests.support.hosted_weather import seed_hosted_run
from tests.support.meter_periods import seed_activation
from tests.support.method_issues import capacity_of, neutral_plant
from tests.support.notifications import store
from tests.support.official_schedule import automatic_mapping
from tests.support.plant_operations import make_plant

QUIET_AT = datetime(2026, 11, 10, 10, 0, tzinfo=UTC)
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)


def _seed_idle_plant(at: datetime, monkeypatch: pytest.MonkeyPatch) -> System:
    monkeypatch.setattr(timezone, "now", lambda: at)
    system = make_system(approved=True)
    recent_forecast(system, at=at)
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
    CollectionJob.objects.update(status="succeeded", lease_token=None, lease_expires_at=None)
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
        market_zone="TR",
        provider_identifier=collection.provider_plant_id,
        normalization_contract="epias_v1",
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
        market_zone="TR",
        provider_identifier=collection.provider_plant_id,
        normalization_contract="epias_v1",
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
    recent_forecast(system, at=QUIET_AT)
    CollectionJob.objects.update(status="succeeded", lease_token=None, lease_expires_at=None)
    at = QUIET_AT
    lookahead = at + LIVE_WORK_LOOKAHEAD

    with captured_statements() as idle_statements:
        assert live_work_open(at) is False
    assert len(idle_statements) <= 3

    with captured_statements() as flight_statements:
        assert unit_in_flight(at) is False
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

    # 3. CollectionJob (FORECASTS) holding running and ready at lookahead.
    cj = CollectionJob.objects.create(
        binding=system.binding,
        endpoint=CollectionEndpoint.FORECASTS,
        scheduled_for=at,
        target_date=at.date() + DAY,
        available_at=lookahead,
        status=CollectionJobStatus.PENDING,
    )
    assert live_work_open(at) is True
    cj.delete()

    # 4. MeterRequirement holding running vs pending when period_store.store is None.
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
    assert live_work_open(at) is True
    monkeypatch.setattr(period_store, "store", None)
    assert live_work_open(at) is False
    req.status = "running"
    req.lease_token = uuid4()
    req.lease_expires_at = at + MINUTE
    req.save(update_fields=("status", "lease_token", "lease_expires_at"))
    assert live_work_open(at) is True
    req.delete()

    # 5. Foreground vs background EpiasCollectionJob projection.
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

    # 6. OfficialRequest, ScheduleDiscoveryJob, OfficialScheduleJob + MarketAccount pause gate.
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
    CollectionJob.objects.filter(binding=system_plan.binding).update(status="succeeded")
    mapping = automatic_mapping(system_plan, plant_plan, at.date() - 5 * DAY, at - DAY)
    plan_job = OfficialScheduleJob.objects.create(
        mapping=mapping,
        target_date=at.date(),
        status=EpiasJobStatus.PENDING,
        available_at=at,
    )
    assert live_work_open(at) is True
    MarketAccount.objects.filter(pk=1).update(provider_pause_until=at + HOUR)
    assert live_work_open(at) is False
    plan_job.status = EpiasJobStatus.RUNNING
    plan_job.lease_token = uuid4()
    plan_job.lease_expires_at = at + MINUTE
    plan_job.save(update_fields=("status", "lease_token", "lease_expires_at"))
    assert live_work_open(at) is True
    plan_job.delete()
    MarketAccount.objects.filter(pk=1).update(provider_pause_until=None)

    # 7. CalibrationRun ready at lookahead and holding running.
    cal = CalibrationRun.objects.create(
        plant=plant,
        configuration=plant.current_configuration,
        binding=system.binding,
        status=CalibrationStatus.PENDING,
        window_start=at - 30 * DAY,
        window_end=at,
        cutoff_at=at,
        available_at=lookahead,
    )
    assert live_work_open(at) is True
    cal.status = CalibrationStatus.RUNNING
    cal.lease_token = uuid4()
    cal.lease_expires_at = at + MINUTE
    cal.save(update_fields=("status", "lease_token", "lease_expires_at"))
    assert live_work_open(at) is True
    cal.delete()
    assert live_work_open(at) is False


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_pending_epias_ids_skips_withdrawal_context_and_admission_when_no_jobs_are_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_idle_plant(QUIET_AT, monkeypatch)
    context_calls = 0
    admission_calls = 0

    def fail_context(_now: datetime) -> WithdrawalProjectionContext:
        nonlocal context_calls
        context_calls += 1
        return withdrawal_projection_context(_now)

    def fail_admission() -> bool:
        nonlocal admission_calls
        admission_calls += 1
        return True

    monkeypatch.setattr(
        "pyracast.metering.jobs.withdrawal_projection_context",
        fail_context,
    )
    with captured_statements() as statements:
        ids = pending_epias_ids(QUIET_AT, include_background=fail_admission)
    assert ids == []
    assert context_calls == 0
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
    # with zero additional DB queries once live_work_open is populated, and caches withdrawal
    # context across calls until invalidated.
    admission = background_admission.CycleAdmission(datetime(2026, 11, 10, 5, 24, 59, tzinfo=UTC))
    first_context = admission.withdrawal_context()
    assert admission.quiet_for_planning(datetime(2026, 11, 10, 5, 24, 59, tzinfo=UTC)) is True
    with captured_statements() as boundary_stmts:
        assert admission.withdrawal_context() is first_context
        assert admission.quiet_for_planning(datetime(2026, 11, 10, 5, 25, 0, tzinfo=UTC)) is False
        assert admission.live_priority(datetime(2026, 11, 10, 5, 29, 59, tzinfo=UTC)) is False
        assert admission.live_priority(datetime(2026, 11, 10, 5, 30, 0, tzinfo=UTC)) is True
    assert boundary_stmts == []


@override_settings(PYRACAST_OPENMETEO_API_KEY=provider_key("WEATHER"))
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
    recent_forecast(system1, at=at)
    CollectionJob.objects.update(status="succeeded", lease_token=None, lease_expires_at=None)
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
    _ = admission1.withdrawal_context()
    assert admission1.live_work_open(at) is False
    reconcile.reconcile(at, admission=admission1)
    assert admission1.live_work_open(at) is True

    EpiasCollectionJob.objects.all().delete()
    MeterRequirement.objects.all().delete()

    # Case 2: Partial failure in reconcile_method_facts (candidate 1 writes facts, candidate 2
    # raises OperationalError -> ItemsFailedError) still invalidates both slots so subsequent
    # reconcile checks re-evaluate live_work_open fresh and see the newly foreground projection.
    _, plant_ok = neutral_plant(monkeypatch, label="facts-ok")
    assert plant_ok.current_configuration is not None
    system_bad, plant_bad = neutral_plant(monkeypatch, label="facts-bad")
    monkeypatch.setattr(timezone, "now", lambda: at)
    CollectionJob.objects.update(status="succeeded", lease_token=None, lease_expires_at=None)
    Region.objects.filter(pk=plant_bad.region_id).update(latitude=37.5, longitude=30.5)
    system_bad.binding.latitude = 37.5
    system_bad.binding.longitude = 30.5
    system_bad.binding.save(update_fields=("latitude", "longitude"))
    assert plant_bad.current_configuration is not None
    plant_bad.current_configuration.latitude = 37.5
    plant_bad.current_configuration.longitude = 30.5
    plant_bad.current_configuration.save(update_fields=("latitude", "longitude"))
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
    ctx_before = admission2.withdrawal_context()
    assert ctx_before is not None
    assert admission2.live_work_open(at) is False
    with pytest.raises(ItemsFailedError) as err:
        reconcile.reconcile(at, admission=admission2)
    assert err.value.count == 1
    assert PlantMethodFacts.objects.filter(plant=plant_ok).exists()
    assert not PlantMethodFacts.objects.filter(plant=plant_bad).exists()
    assert observed_weather_live == [True]
    assert admission2._withdrawal_context is None


@pytest.mark.django_db(transaction=True, databases=["default", "auth_cache"])
def test_same_cycle_live_work_and_retention_writes_reach_later_phases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at = QUIET_AT
    monkeypatch.setattr(timezone, "now", lambda: at)
    system, plant = make_plant(monkeypatch)
    # Keep the approval job settled so phase 3 (collection) creates today's due forecast job.
    CollectionJob.objects.update(status="succeeded", lease_token=None, lease_expires_at=None)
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
    broker = StubBroker()
    actors = register_actors(broker)
    for _, operation in phases(actors, at):
        assert not operation().error
    queued = [Message.decode(raw).actor_name for raw in broker.queues[METERING.queue].queue]
    assert METERING.actor not in queued
    broker.close()
    assert live_calls == 1

    # Phase 1 (method) opening a MorningOpportunity at 06:25:00 blocks metering & reconcile in
    # the same cycle with a single live_work_open evaluation.
    at_catchup = datetime(2026, 11, 10, 6, 25, 0, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: at_catchup)
    CollectionJob.objects.update(status="succeeded", lease_token=None, lease_expires_at=None)
    WeatherService.objects.update_or_create(
        mode=Mode.PAID, defaults={"unverified_opening_weight": 0.1}
    )
    with transaction.atomic():
        feed = ensure_weather_feed(40.0, 29.0, "Europe/Istanbul", at_catchup - DAY)
    # Mark feed caught up so phase 8 (background) has no ready weather candidate; only metering
    # and reconcile evaluate admission, sharing one live_work_open call across the cycle.
    feed.next_work_at = None
    feed.next_work_tier = None
    feed.save(update_fields=("next_work_at", "next_work_tier"))
    live_calls = 0
    broker2 = StubBroker()
    actors2 = register_actors(broker2)
    with override_settings(PYRACAST_OPENMETEO_API_KEY=provider_key("WEATHER")):
        for name, operation in phases(actors2, at_catchup):
            if name == "collection":
                continue
            assert not operation().error
    assert MorningOpportunity.objects.filter(
        check_at=datetime(2026, 11, 10, 6, 25, tzinfo=UTC)
    ).exists()
    queued2 = [Message.decode(raw).actor_name for raw in broker2.queues[METERING.queue].queue]
    assert METERING.actor not in queued2
    broker2.close()
    assert live_calls == 1

    # Phase 4 (calibration) with a due CalibrationRun blocks metering & reconcile in the same
    # cycle with a single live_work_open evaluation.
    MorningOpportunity.objects.update(status=MorningOpportunityStatus.SUPERSEDED)
    monkeypatch.setattr(timezone, "now", lambda: at)
    cal = CalibrationRun.objects.create(
        plant=plant,
        configuration=plant.current_configuration,
        binding=system.binding,
        status=CalibrationStatus.PENDING,
        window_start=at - 30 * DAY,
        window_end=at,
        cutoff_at=at,
        available_at=at,
    )
    live_calls = 0
    broker_cal = StubBroker()
    actors_cal = register_actors(broker_cal)
    for name, operation in phases(actors_cal, at):
        if name == "collection":
            continue
        assert not operation().error
    queued_cal = [Message.decode(raw).actor_name for raw in broker_cal.queues[METERING.queue].queue]
    assert METERING.actor not in queued_cal
    broker_cal.close()
    assert live_calls == 1
    cal.delete()

    # Expired ProductionImportJob purged in phase 5 (retention) unblocks phase 8 (background).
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
    assert unit_in_flight(at) is True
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
        if name == "collection":
            continue
        assert not operation().error
    assert broker3.queues[RETROSPECTIVE_UNIT.queue].qsize() == 1
    broker3.close()
    expired_import.refresh_from_db()
    assert expired_import.status == ProductionImportJobStatus.EXPIRED
    unit.refresh_from_db()
    assert unit.dispatched_at is not None

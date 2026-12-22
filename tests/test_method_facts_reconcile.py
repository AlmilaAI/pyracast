from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from threading import Barrier
from typing import Any

import pytest
from django.conf import LazySettings
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import OperationalError, connection, connections, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from dramatiq import Actor
from dramatiq.brokers.stub import StubBroker

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.background.failures import BACK_OFF, ItemsFailedError
from pyracast.errors import ConflictError, DomainError, ErrorCode
from pyracast.forecasts.models import (
    CollectionJob,
    CollectionJobStatus,
    DispatcherPhase,
    DispatcherStatus,
)
from pyracast.forecasts.validation import validate_binding
from pyracast.hosted_weather.models import (
    HostedRun,
    WeatherFeed,
    WeatherHistorySettings,
)
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.method_forecasts import operator, weather_history_reconcile
from pyracast.method_forecasts.capacity_save import save_capacity
from pyracast.method_forecasts.inputs import WeatherSite, history_refusal, prepare
from pyracast.method_forecasts.issue import HISTORY_THRESHOLDS
from pyracast.method_forecasts.models import MethodSlotJob, SlotStatus
from pyracast.method_forecasts.operator import proposed_facts, store_facts
from pyracast.method_forecasts.retrospective import computable_period
from pyracast.method_forecasts.retrospective_runtime import past_weather_site
from pyracast.method_forecasts.runtime import Lease, Scope, _claim
from pyracast.method_forecasts.slots import plant_morning_to_open
from pyracast.method_forecasts.weather_history_eligibility import history_site
from pyracast.openmeteo.access import Mode
from pyracast.orchestration.delivery_health import DISPATCH_LAG, Window, delivery_health
from pyracast.orchestration.dispatcher import phases
from pyracast.orchestration.kinds import register_actors
from pyracast.orchestration.waiting_steps import WaitingStep, waiting_steps
from pyracast.plants.approval import decide_review
from pyracast.plants.capacity import (
    Add,
    CapacityArray,
    Correct,
    DeclareLayout,
    OtherGenerationSpec,
    Row,
    StorageSpec,
    Values,
    assumed_array_for_mounting,
    history_start,
    record_capacity,
)
from pyracast.plants.models import (
    ArrayPlacement,
    CapacityOrigin,
    MeasurementBasis,
    MountingType,
    MountKind,
    Plant,
    PlantConfiguration,
    PlantMethodFacts,
    ProductionObservation,
    ThermalClass,
)
from pyracast.plants.operations import create_plant, revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.production_changes import ObservationInput
from pyracast.platform_admin.read_models import not_forecast_yet_reasons
from pyracast.regions.models import Region, RegionStatus
from pyracast.regions.operations import (
    approve_location_change,
    request_location_change,
    submit_region,
)
from pyracast.trash import restore_region, trash_region
from tests.support.admin_setup import form_fields
from tests.support.api import verified_admin
from tests.support.approvals import approve_region
from tests.support.budgets import assert_scale_invariant
from tests.support.concurrency import (
    behind_open_transaction,
    committed_elsewhere,
    paused_in,
    row_locked_elsewhere,
    short_lock_timeout,
)
from tests.support.delivery_health import answering_broker
from tests.support.domain import FakeAdapter, System, make_system, provider_key
from tests.support.hosted_weather import seed_hosted_run, seed_hosted_runs
from tests.support.method_issues import capacity_of
from tests.support.production_files import import_file
from tests.support.weather_accounts import seed_services

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
QUIET_NOW = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
START = date(2025, 10, 23)
CELL_A = (39.0, 35.0)
CELL_B = (39.9334, 32.8597)


@pytest.fixture(autouse=True)
def paid_weather(settings: LazySettings) -> None:
    settings.PYRACAST_OPENMETEO_API_KEY = provider_key("WEATHER")


def _actors() -> dict[str, Actor[[int], None]]:
    return register_actors(StubBroker())


def _run_phase(name: str, now: datetime) -> Any:
    return dict(phases(_actors(), now))[name]()


def _dispatch_with_held_weather(now: datetime) -> None:
    from django.test import override_settings

    from pyracast.method_forecasts.morning_opportunities import deliver_morning_opportunity
    from pyracast.method_forecasts.morning_schedule import pending_morning_opportunity_ids

    _run_phase("method", now)
    with override_settings(DEBUG=False, PYRACAST_OPENMETEO_API_KEY=""):
        for pk in pending_morning_opportunity_ids(now):
            deliver_morning_opportunity(pk)
    assert not pending_morning_opportunity_ids(now)


def _mark_healthy_dispatcher(now: datetime) -> None:
    for phase in DispatcherPhase:
        DispatcherStatus.objects.update_or_create(
            phase=phase,
            defaults={
                "attempted_at": now,
                "succeeded_at": now,
                "last_error": "",
                "duration_ms": 1,
                "published": 0,
            },
        )


def _seed_run(
    latitude: float,
    longitude: float,
    *,
    elevation_m: float = 812.0,
    fetched_at: datetime = QUIET_NOW - HOUR,
    mode: str = "paid",
    first_hour: datetime = datetime(2026, 12, 9, 0, 0, tzinfo=UTC),
    model: str = "icon_global",
    version: int = 1,
    legacy: bool = False,
) -> HostedRun:
    lat = coordinate_decimal(latitude)
    lon = coordinate_decimal(longitude)
    return seed_hosted_run(
        legacy=legacy,
        model=model,
        kind="fixed_24h",
        first_hour=first_hour,
        hour_count=24,
        latitude=lat,
        longitude=lon,
        mode=mode,
        cell_latitude=float(lat),
        cell_longitude=float(lon),
        elevation_m=elevation_m,
        ghi=[200.0] * 24,
        dni=[200.0] * 24,
        dhi=[50.0] * 24,
        temperature_2m=[18.0] * 24,
        wind_speed_10m=[2.0] * 24,
        request={},
        fetched_at=fetched_at,
        sha256="a" * 64,
        version=version,
    )


def _make_site(
    *,
    latitude: float = CELL_A[0],
    longitude: float = CELL_A[1],
    first_day: date = START,
    capacity_start: date | None = None,
    mounting_type: str = MountingType.TRACKING,
    fixed_declared: bool = False,
    approved: bool = True,
    approved_at: datetime = QUIET_NOW - 2 * DAY,
    label: str = "plant",
) -> tuple[User, User, Tenant, Region, Plant]:
    member = User.objects.create(username=f"member-{label}")
    admin = User.objects.create(username=f"admin-{label}", is_staff=True, is_superuser=True)
    tenant = Tenant.objects.create(name=f"Tenant {label}")
    Membership.objects.create(user=member, tenant=tenant, role=WorkspaceRole.ADMIN)
    region = submit_region(
        WorkspaceMember(member),
        tenant.pk,
        name=f"Site {label}",
        latitude=latitude,
        longitude=longitude,
    )
    plant = create_plant(
        WorkspaceMember(member),
        tenant.pk,
        region.pk,
        PlantParameters(production_start=first_day, name=f"Plant {label}"),
        Values(80, 100, capacity_start or first_day, mounting_type=mounting_type),
    )
    if approved:
        approve_region(admin, region.pk, None, approved_at, verified_market_code=False)
        region.refresh_from_db()
        plant.refresh_from_db()
    if fixed_declared:
        assert plant.current_configuration_id is not None
        PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
            measurement_basis=MeasurementBasis.AC_GENERATION
        )
        plant.refresh_from_db()
        roof = (
            CapacityArray(
                dc_share=Decimal("1.000000"),
                placement=ArrayPlacement.ROOF,
                mount=MountKind.FIXED,
                tilt=15.0,
                azimuth=180.0,
                gamma_pdc=-0.0035,
                thermal_class=ThermalClass.SEMI_INTEGRATED,
            ),
        )
        record_capacity(
            plant,
            (
                Row(
                    entry=1,
                    first_day=first_day,
                    export_limit_mw=None,
                    dc_capacity_mw=14.0,
                    inverter_capacity_mw=14.0,
                    arrays=roof,
                ),
            ),
            actor=admin,
            origin=CapacityOrigin.PLATFORM,
            recorded_at=approved_at,
            revision=capacity_of(plant).revision + 1,
        )
    return member, admin, tenant, region, plant


def _move_and_reapprove(
    member: User,
    admin: User,
    tenant: Tenant,
    region: Region,
    latitude: float,
    longitude: float,
    *,
    at: datetime,
) -> None:
    change = request_location_change(
        WorkspaceMember(member),
        region.pk,
        tenant.pk,
        expected_revision=region.revision,
        latitude=latitude,
        longitude=longitude,
    )
    approve_location_change(admin, change.pk, expected_revision=region.revision)
    approve_region(admin, region.pk, None, at, verified_market_code=False)
    region.refresh_from_db()


def test_reconcile_writes_initial_system_facts_from_earliest_held_run_and_opens_next_morning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = QUIET_NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(
        weather_history_reconcile, "_admissions", weather_history_reconcile._Rotation()
    )

    # The earlier free run must not supply paid facts.
    _, _, _, tracker_region, tracker = _make_site(
        latitude=39.004,
        longitude=35.004,
        first_day=date(2025, 1, 1),
        approved_at=now,
        label="tracker",
    )
    _seed_run(39.00, 35.00, elevation_m=812.0, fetched_at=now - 2 * HOUR, mode="free")
    earliest = _seed_run(39.00, 35.00, elevation_m=850.0, fetched_at=now - HOUR, mode="paid")

    assert (
        proposed_facts(tracker, now.date(), as_of=now, mode=Mode.PAID).source_run_id == earliest.pk
    )

    # Declared fixed roof at .005 boundary -> cell (39.01, 35.01), fetched_at tie broken by pk.
    _, _, _, roof_region, roof = _make_site(
        latitude=39.005,
        longitude=35.005,
        first_day=date(2026, 6, 1),
        mounting_type=MountingType.FIXED,
        fixed_declared=True,
        label="roof",
    )
    tied_first = _seed_run(
        39.01,
        35.01,
        elevation_m=710.0,
        fetched_at=now - HOUR,
        model="icon_global",
    )
    _seed_run(
        39.01,
        35.01,
        elevation_m=799.0,
        fetched_at=now - HOUR,
        model="gfs_global",
    )

    _run_phase("reconcile", now)

    tracker_facts = PlantMethodFacts.objects.get(plant=tracker, revision=1)
    assert tracker_facts.altitude_m == 850.0
    assert tracker_facts.history_from == date(2025, 12, 10)
    assert (tracker_facts.latitude, tracker_facts.longitude) == (
        tracker_region.latitude,
        tracker_region.longitude,
    )
    assert tracker_facts.recorded_at == now
    assert tracker_facts.origin == "system"
    assert tracker_facts.source_run_id == earliest.pk
    assert tracker_facts.actor_id is None
    assert tracker_facts.reason == ""

    roof_facts = PlantMethodFacts.objects.get(plant=roof, revision=1)
    assert roof_facts.altitude_m == 710.0
    assert roof_facts.history_from == date(2026, 6, 1)
    assert (roof_facts.latitude, roof_facts.longitude) == (
        roof_region.latitude,
        roof_region.longitude,
    )
    assert roof_facts.origin == "system"
    assert roof_facts.source_run_id == tied_first.pk
    assert roof_facts.actor_id is None
    assert roof_facts.reason == ""

    # Second reconcile pass writes nothing.
    _run_phase("reconcile", now + timedelta(minutes=5))
    assert PlantMethodFacts.objects.filter(plant=tracker).count() == 1
    assert PlantMethodFacts.objects.filter(plant=roof).count() == 1

    # Same-day morning before recorded_at does not open; next morning opens a MethodSlotJob.
    _dispatch_with_held_weather(now)
    assert not MethodSlotJob.objects.filter(plant__in=(tracker, roof)).exists()

    next_morning = datetime(2026, 12, 11, 5, 40, 5, tzinfo=UTC)
    now = next_morning
    _dispatch_with_held_weather(next_morning)
    assert set(MethodSlotJob.objects.values_list("plant_id", "slot_at")) == {
        (tracker.pk, datetime(2026, 12, 11, 5, 40, tzinfo=UTC)),
        (roof.pk, datetime(2026, 12, 11, 5, 40, tzinfo=UTC)),
    }


def test_reconcile_uses_plant_local_date_rollover_for_initial_history_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rollover = datetime(2026, 12, 10, 22, 0, tzinfo=UTC)  # 2026-12-11 01:00 Europe/Istanbul
    monkeypatch.setattr(timezone, "now", lambda: rollover)
    monkeypatch.setattr(
        weather_history_reconcile, "_admissions", weather_history_reconcile._Rotation()
    )

    _, _, _, _, plant = _make_site(
        latitude=38.5,
        longitude=34.5,
        first_day=date(2024, 1, 1),
        approved_at=rollover,
        label="rollover",
    )
    _seed_run(38.5, 34.5, elevation_m=900.0, fetched_at=rollover - HOUR)

    _run_phase("reconcile", rollover)

    facts = PlantMethodFacts.objects.get(plant=plant, revision=1)
    assert facts.history_from == date(2025, 12, 11)


def test_missing_source_waits_quietly_under_not_forecast_yet_until_cell_run_arrives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = QUIET_NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(
        weather_history_reconcile, "_admissions", weather_history_reconcile._Rotation()
    )
    answering_broker(monkeypatch)

    _, _, _, region, plant = _make_site(latitude=39.0, longitude=35.0, label="waiting")
    _seed_run(37.0, 31.0, elevation_m=500.0, fetched_at=now - HOUR)

    _run_phase("reconcile", now)
    _dispatch_with_held_weather(now)

    assert not PlantMethodFacts.objects.filter(plant=plant).exists()
    assert not MethodSlotJob.objects.filter(plant=plant).exists()

    _mark_healthy_dispatcher(now)
    report = delivery_health(now)
    assert report.counts["plants_not_forecast_yet"] == 1
    assert report.counts["steps_waiting_for_platform_admin"] == 0
    assert report.healthy is True
    assert not_forecast_yet_reasons(Window(now, DISPATCH_LAG))[region.pk] == (
        "No production data yet.",
        "Waiting for weather data.",
    )

    arrived = _seed_run(39.0, 35.0, elevation_m=812.0, fetched_at=now + timedelta(minutes=1))
    now = now + timedelta(minutes=2)
    _run_phase("reconcile", now)

    facts = PlantMethodFacts.objects.get(plant=plant, revision=1)
    assert facts.altitude_m == 812.0
    assert facts.source_run_id == arrived.pk


def test_reconcile_enforces_eligibility_unqualified_zone_isolation_live_priority_and_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = QUIET_NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(
        weather_history_reconcile, "_admissions", weather_history_reconcile._Rotation()
    )
    answering_broker(monkeypatch)

    _seed_run(39.0, 35.0, elevation_m=812.0, fetched_at=now - HOUR)
    _seed_run(52.52, 13.40, elevation_m=45.0, fetched_at=now - HOUR)

    # Ineligible plants at the same held cell.
    _, _, _, _, pending = _make_site(approved=False, label="pending")
    _, _, _, rejected_region, rejected = _make_site(label="rejected")
    Region.objects.filter(pk=rejected_region.pk).update(status=RegionStatus.REJECTED)
    _, _, _, suspended_region, suspended = _make_site(label="suspended")
    Region.objects.filter(pk=suspended_region.pk).update(status=RegionStatus.SUSPENDED)
    _, _, _, stale_region, stale = _make_site(label="stale")
    Region.objects.filter(pk=stale_region.pk).update(revision=2, approved_revision=2)
    _, _, _, trashed_region, trashed = _make_site(label="trashed")
    Region.objects.filter(pk=trashed_region.pk).update(deleted_at=now - HOUR)

    _, _, _, berlin_region, berlin = _make_site(label="berlin")
    Region.objects.filter(pk=berlin_region.pk).update(
        latitude=52.52, longitude=13.40, timezone="Europe/Berlin"
    )
    PlantConfiguration.objects.filter(plant=berlin).update(
        latitude=52.52, longitude=13.40, timezone="Europe/Berlin"
    )
    berlin_region.refresh_from_db()
    assert berlin_region.timezone == "Europe/Berlin"
    _, _, _, _, fixed_assumed = _make_site(mounting_type=MountingType.FIXED, label="fixed-assumed")
    _, dual_admin, dual_tenant, dual_region, dual_axis = _make_site(label="dual-axis")
    save_capacity(
        Platform(dual_admin),
        dual_tenant.pk,
        dual_region.pk,
        dual_axis.pk,
        1,
        DeclareLayout(
            entry=1,
            export_limit_mw=80.0,
            inverter_capacity_mw=None,
            arrays=(
                CapacityArray(
                    dc_share=Decimal("1.000000"),
                    placement=ArrayPlacement.GROUND,
                    mount=MountKind.DUAL_AXIS,
                    tilt=None,
                    azimuth=None,
                    gamma_pdc=-0.0035,
                    thermal_class=ThermalClass.FREESTANDING,
                ),
            ),
            stations=(),
            storage=StorageSpec(),
            other_generation=OtherGenerationSpec(),
        ),
    )
    _, storage_admin, storage_tenant, storage_region, storage_plant = _make_site(label="storage")
    save_capacity(
        Platform(storage_admin),
        storage_tenant.pk,
        storage_region.pk,
        storage_plant.pk,
        1,
        DeclareLayout(
            entry=1,
            export_limit_mw=80.0,
            inverter_capacity_mw=None,
            arrays=(assumed_array_for_mounting(MountingType.TRACKING),),
            stations=(),
            storage=StorageSpec(present=True),
            other_generation=OtherGenerationSpec(),
        ),
    )

    # Tenant B eligible control plant at the same held cell.
    _, _, _, _, eligible_b = _make_site(label="tenant-b")

    # Live priority (update_windows(now, LEASE)): writes nothing and executes 0 HostedRun queries.
    now = datetime(2026, 12, 10, 5, 31, tzinfo=UTC)
    with CaptureQueriesContext(connection) as queries:
        _run_phase("reconcile", now)
    assert not any('FROM "hosted_weather_hostedrun"' in item["sql"] for item in queries)
    assert not PlantMethodFacts.objects.exists()

    # Quiet pass writes only tenant B's eligible plant.
    now = QUIET_NOW
    _run_phase("reconcile", now)
    assert list(PlantMethodFacts.objects.values_list("plant_id", flat=True)) == [eligible_b.pk]
    for excluded in (
        pending,
        rejected,
        suspended,
        stale,
        trashed,
        berlin,
        fixed_assumed,
        dual_axis,
        storage_plant,
    ):
        assert not PlantMethodFacts.objects.filter(plant=excluded).exists()

    # Unqualified zone (Europe/Berlin) is absent from plants_not_forecast_yet and waiting text.
    _mark_healthy_dispatcher(now)
    report = delivery_health(now)
    assert berlin_region.pk not in not_forecast_yet_reasons(Window(now, DISPATCH_LAG))
    admin_client, _ = verified_admin()
    berlin_html = admin_client.get(f"/admin/plants/{berlin_region.pk}/").content.decode()
    assert "Waiting for weather data." not in berlin_html
    assert "Forecast details missing." not in berlin_html
    assert report.counts["steps_waiting_for_platform_admin"] == 1
    assert waiting_steps(now) == {pending.region_id: (WaitingStep.PLANT_REVIEW,)}


@pytest.mark.django_db(transaction=True, databases="__all__")
def test_reconcile_idle_statement_count_is_scale_invariant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: QUIET_NOW)
    monkeypatch.setattr(
        weather_history_reconcile, "_admissions", weather_history_reconcile._Rotation()
    )
    counter = 0

    def seed(count: int) -> None:
        nonlocal counter
        for _ in range(count):
            counter += 1
            _make_site(
                latitude=38.0 + (counter % 5) * 0.1,
                longitude=34.0 + (counter // 5) * 0.1,
                label=f"idle-{counter}",
            )
        WeatherFeed.objects.update(
            entry_remaining_items=0,
            recent_entry_complete_at=QUIET_NOW,
            entry_complete_at=QUIET_NOW,
            forward_cursor=QUIET_NOW,
            next_work_at=QUIET_NOW + DAY,
        )

    def action() -> None:
        _run_phase("reconcile", QUIET_NOW)

    assert_scale_invariant(seed, action, small=2, large=20)


def test_reconcile_concurrency_person_race_preservation_busy_lock_and_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = QUIET_NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(
        weather_history_reconcile, "_admissions", weather_history_reconcile._Rotation()
    )

    # (a) Two concurrent reconcile passes synchronized with Barrier(2) create exactly one rev 1.
    _, _, _, _, plant_a = _make_site(latitude=39.0, longitude=35.0, label="conc-a")
    _seed_run(39.0, 35.0, elevation_m=812.0, fetched_at=now - HOUR)
    barrier = Barrier(2)

    def run_concurrent() -> None:
        try:
            barrier.wait(timeout=10)
            _run_phase("reconcile", now)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(run_concurrent) for _ in range(2)]
        for future in futures:
            future.result(timeout=20)

    assert PlantMethodFacts.objects.filter(plant=plant_a).count() == 1
    first = PlantMethodFacts.objects.get(plant=plant_a, revision=1)
    assert first.altitude_m == 812.0
    assert first.origin == "system"
    assert first.source_run_id is not None

    # (c) Person saves 830 after system rev 1 (812): rev 2 stays person across later passes.
    _, admin = verified_admin()
    rev2 = store_facts(
        admin,
        plant_a,
        830.0,
        START,
        "Verified altitude from site survey",
        expected_revision=1,
        region_revision=plant_a.region.revision,
    )
    assert rev2.revision == 2
    assert rev2.origin == "person"
    assert rev2.source_run_id is None
    assert rev2.actor_id == admin.pk
    _run_phase("reconcile", now + timedelta(minutes=5))
    assert PlantMethodFacts.objects.filter(plant=plant_a).count() == 2

    # (b) Reconcile racing person save on a moved plant (both orders).
    m_b1, a_b1, t_b1, r_b1, plant_b1 = _make_site(latitude=39.0, longitude=35.0, label="race-1")
    _run_phase("reconcile", now)
    assert PlantMethodFacts.objects.filter(plant=plant_b1).count() == 1
    _move_and_reapprove(m_b1, a_b1, t_b1, r_b1, CELL_B[0], CELL_B[1], at=now)
    moved_run = _seed_run(
        CELL_B[0], CELL_B[1], elevation_m=640.0, fetched_at=now - timedelta(minutes=10)
    )

    def person_save(plant: Plant, expected_revision: int) -> str | None:
        try:
            store_facts(
                admin,
                plant,
                650.0,
                START,
                "Manual altitude at new location",
                expected_revision=expected_revision,
                region_revision=plant.region.revision,
            )
        except ConflictError as error:
            return error.code
        except DomainError as error:
            return error.code
        return None

    # Order 1: reconcile writes rev 2; racing person gets BUSY/CONFLICT, stale gets CONFLICT.
    _, outcome1 = behind_open_transaction(
        lambda: _run_phase("reconcile", now), lambda: person_save(plant_b1, 1)
    )
    assert outcome1 in (ErrorCode.CONFLICT, ErrorCode.BUSY)
    assert person_save(plant_b1, 1) == ErrorCode.CONFLICT
    assert PlantMethodFacts.objects.filter(plant=plant_b1).count() == 2
    automatic = PlantMethodFacts.objects.get(plant=plant_b1, revision=2)
    assert automatic.origin == "system"
    assert (automatic.source_run_id, automatic.actor_id, automatic.reason) == (
        moved_run.pk,
        None,
        "",
    )
    assert (automatic.altitude_m, automatic.history_from) == (640, date(2025, 12, 10))

    # Order 2: person holds and writes rev 2; reconcile racing writes nothing.
    m_b2, a_b2, t_b2, r_b2, plant_b2 = _make_site(latitude=39.0, longitude=35.0, label="race-2")
    _run_phase("reconcile", now)
    _move_and_reapprove(m_b2, a_b2, t_b2, r_b2, CELL_B[0], CELL_B[1], at=now)
    behind_open_transaction(
        lambda: store_facts(
            admin,
            plant_b2,
            655.0,
            START,
            "Person won race",
            expected_revision=1,
            region_revision=r_b2.revision,
        ),
        lambda: _run_phase("reconcile", now),
    )
    _run_phase("reconcile", now)
    assert PlantMethodFacts.objects.filter(plant=plant_b2).count() == 2
    person = PlantMethodFacts.objects.get(plant=plant_b2, revision=2)
    assert person.origin == "person"
    assert (person.source_run_id, person.actor_id, person.reason) == (
        None,
        admin.pk,
        "Person won race",
    )
    assert (person.altitude_m, person.history_from) == (655, START)

    # (d) Busy Tenant lock skips without ItemsFailedError or back-off; next pass writes rev 1.
    _, _, tenant_d, _, plant_d = _make_site(latitude=39.0, longitude=35.0, label="busy-lock")
    with row_locked_elsewhere(Tenant, tenant_d.pk):
        _run_phase("reconcile", now)
    assert not PlantMethodFacts.objects.filter(plant=plant_d).exists()
    _run_phase("reconcile", now)
    assert PlantMethodFacts.objects.filter(plant=plant_d).count() == 1

    # (e) Forced failure on plant 1 raises ItemsFailedError(1), backs off plant 1, still writes
    # plant 2 and runs reconcile_weather_feeds; after BACK_OFF plant 1 succeeds.
    WeatherHistorySettings.objects.get_or_create(
        pk=1, defaults={"calls_per_point_entry": 2500, "calls_per_month": 10000}
    )
    _, _, _, _, bad_plant = _make_site(latitude=37.5, longitude=30.5, label="transient")
    _seed_run(37.5, 30.5, elevation_m=750.0, fetched_at=now - HOUR)
    write = operator._record_candidate_facts
    failed = False

    def fail_once(candidate: operator._FactsCandidate, now: datetime) -> PlantMethodFacts | None:
        nonlocal failed
        if candidate.plant_id == bad_plant.pk and not failed:
            failed = True
            raise OperationalError("connection lost")
        return write(candidate, now)

    monkeypatch.setattr(operator, "_record_candidate_facts", fail_once)
    _, _, _, _, good_plant = _make_site(latitude=39.0, longitude=35.0, label="good-peer")
    history_calls = 0
    real_reconcile_history = weather_history_reconcile.reconcile_weather_feeds

    def spy_history(moment: datetime, *, admission: Any = None) -> None:
        nonlocal history_calls
        history_calls += 1
        real_reconcile_history(moment, admission=admission)

    monkeypatch.setattr("pyracast.orchestration.reconcile.reconcile_weather_feeds", spy_history)
    with pytest.raises(ItemsFailedError) as raised:
        _run_phase("reconcile", now)
    assert raised.value.count == 1
    assert history_calls == 1
    assert not PlantMethodFacts.objects.filter(plant=bad_plant).exists()
    assert PlantMethodFacts.objects.filter(plant=good_plant).count() == 1

    _run_phase("reconcile", now + BACK_OFF - timedelta(seconds=1))
    assert not PlantMethodFacts.objects.filter(plant=bad_plant).exists()
    now = now + BACK_OFF
    _run_phase("reconcile", now)
    assert PlantMethodFacts.objects.get(plant=bad_plant, revision=1).altitude_m == 750.0


def test_move_return_clamped_history_and_midday_correction_apply_facts_by_site(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    day1 = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    now = day1
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(
        weather_history_reconcile, "_admissions", weather_history_reconcile._Rotation()
    )
    answering_broker(monkeypatch)

    member, admin, tenant, region, plant = _make_site(
        latitude=CELL_A[0], longitude=CELL_A[1], first_day=date(2025, 1, 1), label="mover"
    )
    _seed_run(CELL_A[0], CELL_A[1], elevation_m=812.0, fetched_at=now - HOUR)
    _run_phase("reconcile", now)
    rev1 = PlantMethodFacts.objects.get(plant=plant, revision=1)
    h1 = rev1.history_from

    _, alice = verified_admin()
    h2 = h1 + timedelta(days=10)
    rev2 = store_facts(
        alice,
        plant,
        830.0,
        h2,
        "Alice survey at cell A",
        expected_revision=1,
        region_revision=region.revision,
    )

    # Move to cell B without held runs at B.
    now = day1 + HOUR
    _move_and_reapprove(member, admin, tenant, region, CELL_B[0], CELL_B[1], at=now)
    next_morning = datetime(2026, 12, 11, 5, 40, 5, tzinfo=UTC)
    now = next_morning
    _dispatch_with_held_weather(now)

    assert not MethodSlotJob.objects.filter(plant=plant).exists()
    assert plant_morning_to_open(plant.pk, now) is None
    _mark_healthy_dispatcher(now)
    report = delivery_health(now)
    assert report.counts["failed_method_jobs"] == 0
    assert report.counts["plants_not_forecast_yet"] == 1
    assert report.healthy is True

    # Cell B run arrives -> rev 3 (640, never 830, H2 carried); next morning claims rev 3.
    now = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)
    b_run = _seed_run(
        CELL_B[0], CELL_B[1], elevation_m=640.0, fetched_at=now - timedelta(minutes=5)
    )
    _run_phase("reconcile", now)
    rev3 = PlantMethodFacts.objects.get(plant=plant, revision=3)
    assert (rev3.altitude_m, rev3.history_from, rev3.origin, rev3.source_run_id) == (
        640.0,
        h2,
        "system",
        b_run.pk,
    )
    morning_b = datetime(2026, 12, 12, 5, 40, 5, tzinfo=UTC)
    now = morning_b
    _dispatch_with_held_weather(now)
    job_b = MethodSlotJob.objects.get(
        plant=plant, slot_at=datetime(2026, 12, 12, 5, 40, tzinfo=UTC)
    )
    lease_b = _claim(Scope(job_b.pk, plant.pk, region.pk, tenant.pk))
    assert isinstance(lease_b, Lease)
    assert lease_b.facts.pk == rev3.pk
    MethodSlotJob.objects.filter(pk=job_b.pk).update(
        status=SlotStatus.SUCCEEDED, lease_token=None, lease_expires_at=None, finished_at=now
    )

    # Bob edits rev 3 -> rev 4 (655 / H3).
    _, bob = verified_admin()
    h3 = h2 + timedelta(days=5)
    now = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
    store_facts(
        bob,
        plant,
        655.0,
        h3,
        "Bob survey at cell B",
        expected_revision=3,
        region_revision=region.revision,
    )

    _move_and_reapprove(member, admin, tenant, region, CELL_A[0], CELL_A[1], at=now)
    _run_phase("reconcile", now + timedelta(minutes=5))
    assert PlantMethodFacts.objects.filter(plant=plant).count() == 5
    returned = PlantMethodFacts.objects.get(plant=plant, revision=5)
    assert returned.pk != rev2.pk

    morning_a = datetime(2026, 12, 13, 5, 40, 5, tzinfo=UTC)
    now = morning_a
    _dispatch_with_held_weather(now)
    job_a = MethodSlotJob.objects.get(
        plant=plant, slot_at=datetime(2026, 12, 13, 5, 40, tzinfo=UTC)
    )
    lease_a = _claim(Scope(job_a.pk, plant.pk, region.pk, tenant.pk))
    assert isinstance(lease_a, Lease)
    assert lease_a.facts.pk == returned.pk
    assert (lease_a.facts.altitude_m, lease_a.facts.history_from) == (812.0, h3)
    MethodSlotJob.objects.filter(pk=job_a.pk).update(
        status=SlotStatus.SUCCEEDED, lease_token=None, lease_expires_at=None, finished_at=now
    )

    plant.refresh_from_db()
    site = history_site(plant, now)
    assert site is not None
    assert site.first == h3
    assert site.facts_revision == returned.revision

    admin_client, _ = verified_admin()
    page = admin_client.get(f"/admin/plants/{region.pk}/")
    assert page.status_code == 200
    fields = form_fields(page.content, "save_forecast_details")
    facts_form = page.context["facts_form"]
    assert fields["facts-expected_revision"] == "5"
    assert float(facts_form["altitude_m"].value()) == 812.0
    assert str(facts_form["history_from"].value()) == h3.isoformat()

    # Mid-day person correction (rev 6 at 08:00 UTC) does not block late-recovered 05:40 morning.
    now = datetime(2026, 12, 14, 8, 0, tzinfo=UTC)
    store_facts(
        alice,
        plant,
        835.0,
        h2,
        "Mid-day altitude tweak",
        expected_revision=5,
        region_revision=region.revision,
    )
    now = datetime(2026, 12, 14, 8, 5, tzinfo=UTC)
    _dispatch_with_held_weather(now)
    late_job = MethodSlotJob.objects.get(
        plant=plant, slot_at=datetime(2026, 12, 14, 5, 40, tzinfo=UTC)
    )
    late_lease = _claim(Scope(late_job.pk, plant.pk, region.pk, tenant.pk))
    assert isinstance(late_lease, Lease)
    assert late_lease.facts.pk == returned.pk
    MethodSlotJob.objects.filter(pk=late_job.pk).update(
        status=SlotStatus.SUCCEEDED, lease_token=None, lease_expires_at=None, finished_at=now
    )

    # Second move case: production_start moved forward past carried history_from -> clamped on move.
    now = day1
    cm, ca, ct, cr, clamp_plant = _make_site(
        latitude=CELL_A[0],
        longitude=CELL_A[1],
        first_day=date(2025, 1, 1),
        approved_at=now,
        label="clamp",
    )
    _run_phase("reconcile", now)
    assert PlantMethodFacts.objects.get(plant=clamp_plant, revision=1).history_from == date(
        2025, 12, 10
    )
    later_start = date(2026, 3, 1)
    record_capacity(
        clamp_plant,
        (
            Row(
                entry=1,
                first_day=later_start,
                export_limit_mw=80.0,
                dc_capacity_mw=100.0,
                arrays=(assumed_array_for_mounting(MountingType.TRACKING),),
            ),
        ),
        actor=ca,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=now + timedelta(minutes=1),
        revision=capacity_of(clamp_plant).revision + 1,
    )
    revise_plant(
        WorkspaceMember(cm),
        ct.pk,
        cr.pk,
        clamp_plant.pk,
        PlantParameters(name=clamp_plant.name, production_start=later_start),
    )
    _seed_run(*CELL_B, elevation_m=640.0, fetched_at=now, first_hour=now.replace(hour=0, minute=0))
    _move_and_reapprove(cm, ca, ct, cr, CELL_B[0], CELL_B[1], at=now + timedelta(minutes=2))
    _run_phase("reconcile", now + timedelta(minutes=5))
    clamped = PlantMethodFacts.objects.get(plant=clamp_plant, revision=2)
    assert clamped.history_from == later_start
    assert clamped.altitude_m == 640.0


def test_proposed_facts_keeps_values_and_expected_revision_from_one_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = QUIET_NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    member, admin, tenant, region, plant = _make_site(
        latitude=CELL_A[0], longitude=CELL_A[1], label="r1-snap"
    )
    _seed_run(CELL_A[0], CELL_A[1], elevation_m=812.0, fetched_at=now - HOUR)
    _run_phase("reconcile", now)
    store_facts(
        admin,
        plant,
        820.0,
        START,
        "First survey",
        expected_revision=1,
        region_revision=region.revision,
    )

    def read_with_concurrent_edit(
        new_altitude: float, expected_revision: int
    ) -> tuple[Any, PlantMethodFacts]:
        interleaved = False
        concurrent: list[PlantMethodFacts] = []

        def intercept(
            execute: Any, sql: str, params: Any, many: bool, context: dict[str, Any]
        ) -> Any:
            nonlocal interleaved
            result = execute(sql, params, many, context)
            if not interleaved and '"plants_plantmethodfacts"' in sql:
                interleaved = True
                concurrent.append(
                    committed_elsewhere(
                        lambda: store_facts(
                            admin,
                            plant,
                            new_altitude,
                            START,
                            "Concurrent altitude edit",
                            expected_revision=expected_revision,
                            region_revision=region.revision,
                        )
                    )
                )
            return result

        with connection.execute_wrapper(intercept):
            proposal = proposed_facts(plant, now.date(), as_of=now, mode=Mode.PAID)
        assert len(concurrent) == 1
        return proposal, concurrent[0]

    # Case 1: concurrent revision 3 committed between reads at the same cell.
    proposal, rev3 = read_with_concurrent_edit(830.0, expected_revision=2)
    assert (proposal.revision, proposal.altitude_m) == (2, 820.0)
    with pytest.raises(ConflictError) as conflict:
        store_facts(
            admin,
            plant,
            proposal.altitude_m,
            START + DAY,
            "History-only edit on stale form",
            expected_revision=proposal.revision,
            region_revision=region.revision,
        )
    assert conflict.value.code == ErrorCode.CONFLICT
    assert (
        PlantMethodFacts.objects.get(plant=plant, revision=3).altitude_m == rev3.altitude_m == 830.0
    )
    assert PlantMethodFacts.objects.filter(plant=plant).count() == 3

    # Case 2: A -> B -> A return with concurrent revision 5 committed at A between reads.
    _move_and_reapprove(
        member, admin, tenant, region, CELL_B[0], CELL_B[1], at=now + timedelta(minutes=1)
    )
    _seed_run(CELL_B[0], CELL_B[1], elevation_m=640.0, fetched_at=now - timedelta(minutes=10))
    _run_phase("reconcile", now + timedelta(minutes=2))
    assert PlantMethodFacts.objects.get(plant=plant, revision=4).altitude_m == 640.0
    _move_and_reapprove(
        member, admin, tenant, region, CELL_A[0], CELL_A[1], at=now + timedelta(minutes=3)
    )
    plant.refresh_from_db()
    region.refresh_from_db()
    plant.region = region

    returned_proposal, rev5 = read_with_concurrent_edit(845.0, expected_revision=4)
    assert (returned_proposal.revision, returned_proposal.altitude_m) == (4, 812.0)
    with pytest.raises(ConflictError) as conflict:
        store_facts(
            admin,
            plant,
            returned_proposal.altitude_m,
            START + DAY,
            "History-only edit after return",
            expected_revision=returned_proposal.revision,
            region_revision=region.revision,
        )
    assert conflict.value.code == ErrorCode.CONFLICT
    assert (
        PlantMethodFacts.objects.get(plant=plant, revision=5).altitude_m == rev5.altitude_m == 845.0
    )
    assert PlantMethodFacts.objects.filter(plant=plant).count() == 5


def test_busy_tenant_lock_skips_reconcile_without_failure_or_deferral_for_sole_plant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = QUIET_NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    planner = weather_history_reconcile._Rotation()
    monkeypatch.setattr(weather_history_reconcile, "_admissions", planner)
    _, _, tenant, _, plant = _make_site(latitude=CELL_A[0], longitude=CELL_A[1], label="sole-busy")
    WeatherFeed.objects.all().delete()
    assert weather_history_reconcile._eligible_plants().filter(pk=plant.pk).exists()
    _seed_run(CELL_A[0], CELL_A[1], elevation_m=812.0, fetched_at=now - HOUR)

    with row_locked_elsewhere(Tenant, tenant.pk), short_lock_timeout():
        _run_phase("reconcile", now)

    assert not PlantMethodFacts.objects.filter(plant=plant).exists()
    assert planner.last == plant.pk
    assert planner.failures.active(now) == []
    assert not WeatherFeed.objects.exists()

    _run_phase("reconcile", now)
    assert WeatherFeed.objects.count() == 1
    assert not weather_history_reconcile._eligible_plants().filter(pk=plant.pk).exists()
    assert PlantMethodFacts.objects.get(plant=plant, revision=1).altitude_m == 812.0


def test_unavailable_access_cannot_supply_automatic_altitude(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.test import override_settings

    monkeypatch.setattr(timezone, "now", lambda: QUIET_NOW)
    *_, plant = _make_site()
    _seed_run(*CELL_A, elevation_m=812, fetched_at=QUIET_NOW - HOUR)
    with override_settings(DEBUG=False, PYRACAST_OPENMETEO_API_KEY=""):
        assert (
            proposed_facts(
                plant, QUIET_NOW.date(), as_of=QUIET_NOW, mode=operator.configured_facts_mode()
            ).source_run_id
            is None
        )
        assert not _run_phase("reconcile", QUIET_NOW).error
    assert not PlantMethodFacts.objects.filter(plant=plant).exists()


def test_free_access_uses_free_weather_for_proposal_and_reconciliation(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: QUIET_NOW)
    settings.DEBUG = True
    settings.PYRACAST_OPENMETEO_API_KEY = ""
    *_, plant = _make_site()
    _seed_run(*CELL_A, elevation_m=850, fetched_at=QUIET_NOW - 2 * HOUR)
    free = _seed_run(*CELL_A, elevation_m=812, mode="free")
    assert (
        proposed_facts(
            plant, QUIET_NOW.date(), as_of=QUIET_NOW, mode=operator.configured_facts_mode()
        ).source_run_id
        == free.pk
    )
    assert not _run_phase("reconcile", QUIET_NOW).error
    assert PlantMethodFacts.objects.get(plant=plant).source_run_id == free.pk


@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.django_db(transaction=True, databases="__all__")
def test_reconciliation_has_constant_cost_with_saved_or_queued_estimates(
    monkeypatch: pytest.MonkeyPatch, queued: bool
) -> None:
    from pyracast.method_forecasts.models import RetrospectiveRequest
    from tests.support.budgets import captured_statements
    from tests.support.method_issues import count_stations
    from tests.support.retrospective import NOW, held_issue

    monkeypatch.setattr(timezone, "now", lambda: QUIET_NOW)
    monkeypatch.setattr(
        weather_history_reconcile, "_admissions", weather_history_reconcile._Rotation()
    )
    total = 0

    def seed(count: int) -> None:
        nonlocal total
        for _ in range(count):
            total += 1
            _, admin, _, region, plant = _make_site(label=f"saved-{total}")
            facts = PlantMethodFacts.objects.create(
                plant=plant,
                revision=1,
                altitude_m=900,
                latitude=region.latitude,
                longitude=region.longitude,
                recorded_at=NOW,
                actor=admin,
                reason="Meter start",
                history_from=START,
            )
            held_issue(facts, inputs={"as_of": NOW.isoformat()})
            if queued:
                count_stations(plant, admin, QUIET_NOW)
        if queued:
            for _ in range(count):
                _run_phase("reconcile", QUIET_NOW)
            assert RetrospectiveRequest.objects.filter(status="open").count() == total

    def run() -> None:
        with captured_statements() as statements:
            _run_phase("reconcile", QUIET_NOW)
        if queued:
            assert not any("FOR UPDATE" in sql and "retrospective" in sql for sql in statements)
        else:
            assert not RetrospectiveRequest.objects.exists()

    assert_scale_invariant(seed, run, small=2, large=20)


APPROVAL = datetime(2027, 7, 1, 7, tzinfo=UTC)
PRODUCTION = date(2024, 1, 1)
FIRST_DAY = date(2026, 7, 1)
FIRST_HOUR = datetime(2026, 6, 30, 21, tzinfo=UTC)
MORNING = datetime(2027, 7, 6, 5, 40, tzinfo=UTC)


def _training_site(plant: Plant, facts: PlantMethodFacts) -> WeatherSite:
    config = plant.current_configuration
    assert config is not None
    return past_weather_site(
        plant, facts, capacity_of(plant), MORNING, Mode.PAID, config.measurement_basis
    )


def _weather_day(day: datetime, available: datetime, elevation: float = 810.0) -> HostedRun:
    return HostedRun(
        model="icon_global",
        kind="fixed_24h",
        first_hour=day,
        hour_count=24,
        latitude=39,
        longitude=35,
        mode="paid",
        cell_latitude=39,
        cell_longitude=35,
        elevation_m=elevation,
        ghi=[200.0] * 24,
        dni=[200.0] * 24,
        dhi=[50.0] * 24,
        temperature_2m=[18.0] * 24,
        wind_speed_10m=[2.0] * 24,
        request={},
        fetched_at=available,
        sha256=f"{day.toordinal():064x}",
    )


def _archive(plant: Plant, available: datetime) -> None:
    start = datetime(2024, 7, 1, tzinfo=UTC)
    days = []
    for offset in range((available - start).days + 1):
        row = _weather_day(start + offset * DAY, available)
        row.latitude = coordinate_decimal(plant.region.latitude)
        row.longitude = coordinate_decimal(plant.region.longitude)
        row.cell_latitude, row.cell_longitude = float(row.latitude), float(row.longitude)
        if row.first_hour.date() == date(2026, 9, 15):
            row.ghi[9] = None
            row.ghi[10] = row.dni[10] = row.dhi[10] = 0.0
        days.append(row)
    seed_hosted_runs(days)


def test_midnight_arrivals_keep_the_same_training_hours_and_first_past_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = APPROVAL
    monkeypatch.setattr(timezone, "now", lambda: now)
    boundaries: list[tuple[date, date, date]] = []
    training = []
    for minute in (50, 70):
        if boundaries:
            call_command("flush", verbosity=0, interactive=False)
            seed_services()
        now = APPROVAL
        _, _, _, _, plant = _make_site(
            first_day=PRODUCTION, capacity_start=date(2025, 1, 1), approved_at=now
        )
        now = datetime(2027, 7, 2, 20, tzinfo=UTC) + timedelta(minutes=minute)
        source = _seed_run(*CELL_A, fetched_at=now)
        (facts,) = operator.reconcile_method_facts(now)
        assert facts.source_run_id == source.pk
        assert facts.recorded_at == source.availability.available_at == now
        now = APPROVAL + 4 * DAY
        seed_hosted_runs(
            _weather_day(datetime(2026, 6, 30, tzinfo=UTC) + i * DAY, now) for i in range(7)
        )
        site = _training_site(plant, facts)
        period = computable_period(plant, now)
        assert period is not None
        boundaries.append(
            (facts.history_from, history_start(facts.history_from, site.capacity), period.first)
        )
        training.append(prepare(site, MORNING, {}).inputs.history)
    assert boundaries == [(FIRST_DAY, FIRST_DAY, date(2026, 8, 30))] * 2
    assert training[0] == training[1]
    assert training[0][0].hours[0].start == FIRST_HOUR


def test_first_morning_waits_for_actual_recording_at_each_point(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = APPROVAL
    monkeypatch.setattr(timezone, "now", lambda: now)
    *_, early = _make_site(approved_at=now, label="early")
    *_, late = _make_site(approved_at=now, label="late", latitude=CELL_B[0], longitude=CELL_B[1])
    slot = datetime(2027, 7, 2, 5, 40, tzinfo=UTC)
    now = slot - timedelta(minutes=25)
    _seed_run(*CELL_A, fetched_at=now - timedelta(minutes=1))
    (first,) = operator.reconcile_method_facts(now)
    assert (first.plant_id, first.recorded_at) == (early.pk, now)
    now = slot + timedelta(minutes=35)
    _seed_run(*CELL_B, fetched_at=now)
    (second,) = operator.reconcile_method_facts(now)
    assert (second.plant_id, second.recorded_at) == (late.pk, now)
    assert plant_morning_to_open(early.pk, now) == slot
    assert plant_morning_to_open(late.pk, now) is None
    assert plant_morning_to_open(late.pk, slot + DAY) == slot + DAY


def _approve_binding(system: System, now: datetime) -> None:
    validate_binding(system.admin, system.binding.pk, FakeAdapter(), now - HOUR)
    approve_region(
        system.admin, system.region.pk, system.binding.pk, now, verified_market_code=False
    )
    CollectionJob.objects.filter(binding=system.binding).update(
        status=CollectionJobStatus.SUCCEEDED
    )


def _register_tracker(system: System) -> Plant:
    return create_plant(
        WorkspaceMember(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=PRODUCTION, name="Tracker"),
        Values(10, 10, PRODUCTION, mounting_type=MountingType.TRACKING),
    )


def test_empty_location_uses_plant_creation_despite_a_later_edit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2024, 6, 1, 10, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    system = make_system()
    _approve_binding(system, now)
    now = APPROVAL
    plant = _register_tracker(system)
    now += 4 * DAY
    revise_plant(
        WorkspaceMember(system.member),
        system.tenant.pk,
        plant.region_id,
        plant.pk,
        PlantParameters(name="Updated tracker", production_start=PRODUCTION - DAY),
    )
    plant.refresh_from_db()
    assert plant.current_configuration is not None
    assert plant.current_configuration.created_at == now
    now += 5 * DAY
    _seed_run(40, 29, fetched_at=now)
    (facts,) = operator.reconcile_method_facts(now)
    assert facts.history_from == FIRST_DAY


def test_reapproval_and_restore_keep_the_original_approval_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = APPROVAL - 11 * DAY
    monkeypatch.setattr(timezone, "now", lambda: now)
    member, admin, tenant, region, plant = _make_site(approved=False, first_day=PRODUCTION)
    now = APPROVAL
    approve_region(admin, region.pk, None, now, verified_market_code=False)
    now += 3 * DAY
    assert decide_review(admin, region.pk, "suspend", reason="Check equipment")
    approve_region(admin, region.pk, None, now, verified_market_code=False)
    now += 2 * DAY
    trash_region(WorkspaceMember(member), tenant.pk, region.pk)
    restore_region(WorkspaceMember(member), tenant.pk, region.pk)
    region.refresh_from_db()
    assert region.approved_at == APPROVAL
    assert plant.created_at < APPROVAL
    now += 4 * DAY
    _seed_run(*CELL_A, fetched_at=now)
    (facts,) = operator.reconcile_method_facts(now)
    assert facts.history_from == FIRST_DAY


def test_leap_day_approval_counts_back_exactly_365_days(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2028, 2, 29, 9, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: now)
    _make_site(first_day=PRODUCTION, approved_at=now)
    now += 5 * DAY
    _seed_run(*CELL_A, fetched_at=now)
    (facts,) = operator.reconcile_method_facts(now)
    assert facts.history_from == date(2027, 3, 1)


def test_three_year_archive_respects_each_plants_first_capacity_and_recorded_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = APPROVAL - 400 * DAY
    monkeypatch.setattr(timezone, "now", lambda: now)
    _, admin, _, region, established = _make_site(
        label="established", first_day=PRODUCTION, approved_at=now
    )
    saved = store_facts(
        admin,
        established,
        812,
        date(2025, 1, 1),
        "Survey",
        expected_revision=0,
        region_revision=region.revision,
    )
    now = APPROVAL
    *_, early = _make_site(
        label="early", first_day=PRODUCTION, capacity_start=date(2024, 6, 1), approved_at=now
    )
    later = date(2026, 10, 15)
    member, _, tenant, _, late = _make_site(
        label="late", first_day=PRODUCTION, capacity_start=later, approved_at=now
    )
    now += 4 * DAY
    _archive(early, now)
    written = {f.plant_id: f.history_from for f in operator.reconcile_method_facts(now)}
    assert written == {early.pk: FIRST_DAY, late.pk: later}
    assert PlantMethodFacts.objects.get(plant=established).history_from == date(2025, 1, 1)
    history = prepare(_training_site(established, saved), MORNING, {}).inputs.history
    assert history[0].day == date(2025, 1, 1)
    assert history[0].hours[12].ghi_wm2 == 200
    save_capacity(
        WorkspaceMember(member),
        tenant.pk,
        late.region_id,
        late.pk,
        1,
        Add(Row(2, date(2026, 8, 1), 75, 95)),
    )
    assert operator.reconcile_method_facts(now) == []
    assert PlantMethodFacts.objects.get(plant=late).history_from == later


def test_altitude_waits_for_daylight_with_all_required_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = QUIET_NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    *_, plant = _make_site()
    _, admin, _, region, corrected = _make_site(label="corrected")
    manual = store_facts(
        admin, corrected, 825, START, "Survey", expected_revision=0, region_revision=region.revision
    )
    client, _ = verified_admin()
    day = now.replace(hour=0) - 10 * DAY
    _seed_run(*CELL_A, mode="free", elevation_m=640, fetched_at=now - 3 * HOUR)
    _seed_run(*CELL_A, elevation_m=50000, legacy=True, fetched_at=now - 2 * HOUR)
    empty = _weather_day(day, now - HOUR)
    wind = _weather_day(day + DAY, now - HOUR, 820)
    for row in (empty, wind):
        row.ghi = row.dni = row.dhi = row.temperature_2m = [None] * 24
    empty.wind_speed_10m = [None] * 24
    seed_hosted_runs([empty, wind])

    def waiting() -> None:
        proposal = proposed_facts(plant, now.date(), as_of=now, mode=Mode.PAID)
        assert (proposal.source_run_id, proposal.altitude_m) == (None, None)
        assert operator.reconcile_method_facts(now) == []
        assert not PlantMethodFacts.objects.filter(plant=plant).exists()
        assert plant_morning_to_open(plant.pk, now + DAY) is None
        for language, text in (
            ("en", "Waiting for weather data."),
            ("tr", "Hava verileri bekleniyor."),
        ):
            html = client.get(
                f"/admin/plants/{plant.region_id}/", HTTP_ACCEPT_LANGUAGE=language
            ).content.decode()
            assert f'<p class="row-meta">{text}</p>' in html

    assert operator._facts_candidates(now) == []
    waiting()
    night = _weather_day(day + 2 * DAY, now - HOUR, 830)
    night.ghi = night.dni = night.dhi = [0.0] + [None] * 23
    disjoint = _weather_day(day + 3 * DAY, now - HOUR, 840)
    disjoint.ghi = disjoint.dni = disjoint.dhi = [100.0] * 12 + [None] * 12
    disjoint.temperature_2m = [None] * 12 + [18.0] * 12
    seed_hosted_runs([night, disjoint])
    assert [c.plant_id for c in operator._facts_candidates(now)] == [plant.pk]
    waiting()
    zero = _weather_day(day + 4 * DAY, now, 745)
    zero.ghi = zero.dni = zero.dhi = [None] * 9 + [0.0] + [None] * 14
    seed_hosted_runs([zero, _weather_day(day + 5 * DAY, now, 900)])
    assert [c.plant_id for c in operator._facts_candidates(now)] == [plant.pk]
    proposal = proposed_facts(plant, now.date(), as_of=now, mode=Mode.PAID)
    assert (proposal.source_run_id, proposal.altitude_m) == (zero.pk, 745)
    (facts,) = operator.reconcile_method_facts(now)
    assert (facts.source_run_id, facts.altitude_m) == (zero.pk, 745)
    assert PlantMethodFacts.objects.get(plant=corrected) == manual


def test_training_starts_at_private_midnight_and_preserves_missing_weather(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = APPROVAL
    monkeypatch.setattr(timezone, "now", lambda: now)
    system = make_system()
    plant = _register_tracker(system)
    _approve_binding(system, now)
    plant.refresh_from_db()
    now += 4 * DAY
    _archive(plant, now)
    (facts,) = operator.reconcile_method_facts(now)
    site = _training_site(plant, facts)

    def readings(start: datetime, end: datetime) -> None:
        import_file(
            system,
            plant,
            [
                ObservationInput(hour, hour + HOUR, Decimal("10.0"))
                for hour in (start + i * HOUR for i in range((end - start) // HOUR))
            ],
        )

    readings(datetime(2025, 12, 31, 21, tzinfo=UTC), FIRST_HOUR + 3 * DAY)
    refusal = history_refusal(site, (MORNING.date(),), HISTORY_THRESHOLDS, as_of=MORNING)
    assert refusal is not None
    assert set(refusal) == {MORNING.date()}
    readings(FIRST_HOUR + 3 * DAY, FIRST_HOUR + 365 * DAY)
    prepared = prepare(site, MORNING, {})
    meter = prepared.inputs.meter
    assert (facts.history_from, min(hour.start for hour in meter)) == (FIRST_DAY, FIRST_HOUR)
    assert all(hour.start >= FIRST_HOUR for hour in meter)
    assert max(count[0] for count in refusal[MORNING.date()].member_meter_counts) == 3
    assert len(meter) == 365 * 24
    assert (
        ProductionObservation.objects.filter(
            plant=plant, starts_at__lt=FIRST_HOUR, is_current=True
        ).count()
        == 181 * 24
    )
    hours = {h.start: h for run in prepared.inputs.history for h in run.hours}
    missing = datetime(2026, 9, 15, 9, tzinfo=UTC)
    assert hours[missing].ghi_wm2 is None
    assert hours[missing + HOUR].ghi_wm2 == 0.0


def test_first_record_rechecks_capacity_after_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    now = APPROVAL
    monkeypatch.setattr(timezone, "now", lambda: now)
    member, _, tenant, region, plant = _make_site(first_day=PRODUCTION, approved_at=now)
    source = _seed_run(*CELL_A, fetched_at=now)
    later = date(2026, 11, 1)

    def edit() -> Plant:
        return save_capacity(
            WorkspaceMember(member),
            tenant.pk,
            region.pk,
            plant.pk,
            1,
            Correct(Row(1, later, 80, 100)),
        )

    written, _ = paused_in(
        monkeypatch,
        operator,
        "_facts_candidates",
        lambda: operator.reconcile_method_facts(now),
        edit,
        after=True,
    )
    (facts,) = written
    assert (facts.revision, facts.origin, facts.source_run_id) == (1, "system", source.pk)
    assert facts.history_from == later


def test_polar_night_allows_a_single_complete_hour_as_altitude_evidence() -> None:
    from pyracast.hosted_weather.points import rounded_point

    row = _weather_day(QUIET_NOW.replace(hour=0) - DAY, QUIET_NOW)
    row.latitude, row.cell_latitude = Decimal("89.00"), 89
    row.ghi = row.dni = row.dhi = [0.0] + [None] * 23
    seed_hosted_runs([row])
    assert operator._select_facts_source(
        rounded_point(89, 35), as_of=QUIET_NOW, mode=Mode.PAID
    ) == (row.pk, row.elevation_m)


def test_altitude_lookup_stays_fast_when_the_planner_believes_the_weather_is_empty() -> None:
    from pyracast.hosted_weather.points import rounded_point

    midnight = QUIET_NOW.replace(hour=0)
    days = [_weather_day(midnight - offset * DAY, QUIET_NOW) for offset in range(1, 1501)]
    for never_complete in days[:-1]:
        never_complete.ghi = [100.0] * 12 + [None] * 12
        never_complete.dni = [None] * 12 + [100.0] * 12
    seed_hosted_runs(days)
    with transaction.atomic(), connection.cursor() as cursor:
        for table in ("hostedrun", "hostedrunevidence", "hostedrunavailability"):
            cursor.execute(
                "SELECT pg_restore_relation_stats('schemaname', 'public', 'relname', %s::text,"
                " 'relpages', 1::integer, 'reltuples', 0::real)",
                [f"hosted_weather_{table}"],
            )
        cursor.execute("SET LOCAL statement_timeout = '1s'")
        with CaptureQueriesContext(connection) as statements:
            found = operator._select_facts_source(
                rounded_point(39, 35), as_of=QUIET_NOW, mode=Mode.PAID
            )
    assert found == (days[-1].pk, 810.0)
    assert len(statements) == 4


def test_ready_weather_alone_cannot_qualify_an_undeclared_array_direction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: QUIET_NOW)
    *_, plant = _make_site(mounting_type=MountingType.FIXED)
    _seed_run(*CELL_A)
    proposal = proposed_facts(plant, QUIET_NOW.date(), as_of=QUIET_NOW, mode=Mode.PAID)
    assert proposal.history_from is None
    assert not proposal.pending_recording
    assert operator.reconcile_method_facts(QUIET_NOW) == []


def test_same_cell_move_requires_fresh_facts_while_rebinding_keeps_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.hosted_weather.models import WeatherPurchaseAttempt
    from pyracast.regions.operations import configure_binding
    from tests.support.method_issues import enroll, neutral_plant

    system, plant = neutral_plant(monkeypatch)
    member, admin, tenant, region = system.member, system.admin, system.tenant, system.region
    facts = enroll(system, plant, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: QUIET_NOW)
    _seed_run(39, 35)
    binding = configure_binding(
        admin,
        region.pk,
        provider_account_id=system.account.pk,
        site_id="new",
        capacity_kw=1,
        capacity_semantics_verified=True,
    )
    validate_binding(admin, binding.pk, FakeAdapter(), QUIET_NOW - HOUR)
    approve_region(admin, region.pk, binding.pk, QUIET_NOW, verified_market_code=False)
    CollectionJob.objects.filter(binding__region=region).update(
        status=CollectionJobStatus.SUCCEEDED
    )
    region.refresh_from_db()
    plant.refresh_from_db()
    assert (
        proposed_facts(plant, QUIET_NOW.date(), as_of=QUIET_NOW, mode=Mode.PAID).current_facts
        == facts
    )
    assert operator.reconcile_method_facts(QUIET_NOW) == []
    _move_and_reapprove(member, admin, tenant, region, 39.004, 35.004, at=QUIET_NOW)
    plant.refresh_from_db()
    assert (
        proposed_facts(plant, QUIET_NOW.date(), as_of=QUIET_NOW, mode=Mode.PAID).current_facts
        is None
    )
    assert plant_morning_to_open(plant.pk, QUIET_NOW + DAY) is None
    (fresh,) = operator.reconcile_method_facts(QUIET_NOW)
    assert fresh.altitude_m == 812
    assert fresh.history_from == facts.history_from
    assert not WeatherPurchaseAttempt.objects.exists()


def test_return_move_to_previous_cell_does_not_revive_earlier_facts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pyracast.hosted_weather.models import WeatherPurchaseAttempt

    monkeypatch.setattr(timezone, "now", lambda: QUIET_NOW)
    member, admin, tenant, region, plant = _make_site()
    old = store_facts(
        admin, plant, 951, START, "Survey", expected_revision=0, region_revision=region.revision
    )
    run = _seed_run(*CELL_A)
    for point in (CELL_B, CELL_A):
        _move_and_reapprove(member, admin, tenant, region, *point, at=QUIET_NOW)
    plant.refresh_from_db()
    assert (
        proposed_facts(plant, QUIET_NOW.date(), as_of=QUIET_NOW, mode=Mode.PAID).current_facts
        is None
    )
    (fresh,) = operator.reconcile_method_facts(QUIET_NOW)
    assert (fresh.source_run_id, fresh.altitude_m, fresh.history_from) == (
        run.pk,
        812,
        old.history_from,
    )
    assert not WeatherPurchaseAttempt.objects.exists()


@pytest.mark.parametrize("move_first", [True, False])
def test_location_change_and_meter_replacement_stay_independent_in_both_orders(
    monkeypatch: pytest.MonkeyPatch, move_first: bool
) -> None:
    from pyracast.incidents.detection_state import current_outage_meter_revisions
    from tests.support.meter_periods import Meter, attach, detach, revision_rows

    member, admin, tenant, region, plant = _make_site(approved_at=QUIET_NOW - 6 * DAY)
    clock = QUIET_NOW - 4 * DAY
    monkeypatch.setattr(timezone, "now", lambda: clock)
    first = attach(monkeypatch, plant, admin, clock)
    _seed_run(*CELL_A, fetched_at=clock - HOUR)
    (initial,) = operator.reconcile_method_facts(clock)
    plant.refresh_from_db()
    capacity = capacity_of(plant)
    original = plant.current_configuration
    assert original is not None
    meter_revision = 1
    for move in (move_first, not move_first):
        clock += DAY
        if move:
            before = list(revision_rows(first))
            _move_and_reapprove(member, admin, tenant, region, 39.004, 35.004, at=clock)
            plant.refresh_from_db()
            assert plant_morning_to_open(plant.pk, clock + DAY) is None
            (new,) = operator.reconcile_method_facts(clock)
            assert new.site_location_change_id
            assert new.pk != initial.pk
            assert list(revision_rows(first)) == before
            assert plant.current_configuration
            assert plant.current_configuration.pk != original.pk
            assert plant.current_configuration.latitude == 39.004
            assert plant.current_configuration.measurement_basis == original.measurement_basis
            assert plant_morning_to_open(plant.pk, clock + DAY) is not None
        else:
            detach(monkeypatch, plant, admin, clock)
            meter_revision = 2
            second = attach(monkeypatch, plant, admin, clock + HOUR, Meter(realtime=70901))
            assert list(
                revision_rows(second).values_list("meter_period_start", "code_run_start")
            ) == [(1, 1), (2, 1)]
            assert operator.reconcile_method_facts(clock + HOUR) == []
        assert (
            current_outage_meter_revisions(plant.current_configuration).get().revision
            == meter_revision
        )
        assert capacity_of(plant) == capacity

from datetime import UTC, date, datetime, timedelta

import pytest
from django.contrib.auth.models import User
from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.models import ProtectedError
from django.test import override_settings
from django.utils import timezone

from pyracast.accounts.authorization import Member as WorkspaceMember
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.background.failures import BACK_OFF, Deferrals, ItemsFailedError
from pyracast.db import violated_constraint
from pyracast.hosted_weather.models import (
    HostedRun,
    WeatherFeed,
)
from pyracast.hosted_weather.points import coordinate_decimal
from pyracast.method_forecasts import inputs as forecast_inputs
from pyracast.method_forecasts import (
    operator,
    weather_history_eligibility,
    weather_history_reconcile,
)
from pyracast.method_forecasts.assemble import ZERO_HISTORY_THRESHOLDS
from pyracast.method_forecasts.assemble import (
    history_refusal as assemble_history_refusal,
)
from pyracast.method_forecasts.inputs import WeatherSite, undated_plant_facts
from pyracast.method_forecasts.operator import (
    ProposedFacts,
    _FactsCandidate,
    _record_candidate_facts,
    reconcile_method_facts,
    store_facts,
)
from pyracast.method_forecasts.retrospective import stored_period
from pyracast.method_forecasts.slots import morning_to_open, plant_morning_to_open
from pyracast.openmeteo.access import Mode
from pyracast.plants.capacity import (
    Row,
    Values,
    assumed_array_for_mounting,
    latest_capacity,
    record_capacity,
)
from pyracast.plants.models import (
    CapacityOrigin,
    MountingType,
    Plant,
    PlantMethodFacts,
    ProductionObservation,
)
from pyracast.plants.operations import create_plant, revise_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.regions.models import Region
from pyracast.regions.operations import (
    approve_location_change,
    request_location_change,
    submit_region,
)
from pyracast.trash import RETENTION, purge_expired, trash_region
from tests.support.api import verified_admin
from tests.support.approvals import approve_region
from tests.support.concurrency import paused_in
from tests.support.domain import NOW, make_system
from tests.support.hosted_weather import seed_hosted_run
from tests.support.past_start import moved_to

pytestmark = pytest.mark.django_db(transaction=True)

QUIET_NOW = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
START = date(2025, 10, 23)


def _make_site(
    *,
    label: str,
    latitude: float = 39.0,
    longitude: float = 35.0,
    first_day: date = START,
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
        Values(80, 100, first_day, mounting_type=MountingType.TRACKING),
    )
    approve_region(admin, region.pk, QUIET_NOW - timedelta(days=2), verified_market_code=False)
    region.refresh_from_db()
    plant.refresh_from_db()
    return member, admin, tenant, region, plant


def _seed_run(latitude: float, longitude: float, *, elevation_m: float = 812.0) -> HostedRun:
    lat, lon = coordinate_decimal(latitude), coordinate_decimal(longitude)
    return seed_hosted_run(
        model="icon_global",
        kind="fixed_24h",
        first_hour=datetime(2026, 12, 9, 0, 0, tzinfo=UTC),
        hour_count=24,
        latitude=lat,
        longitude=lon,
        mode="paid",
        cell_latitude=float(lat),
        cell_longitude=float(lon),
        elevation_m=elevation_m,
        ghi=[200.0] * 24,
        dni=[200.0] * 24,
        dhi=[50.0] * 24,
        temperature_2m=[18.0] * 24,
        wind_speed_10m=[2.0] * 24,
        request={},
        fetched_at=QUIET_NOW - timedelta(hours=1),
        sha256="e" * 64,
    )


def test_history_refusal_returns_none_for_empty_target_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: QUIET_NOW)
    _, admin, _, region, plant = _make_site(label="empty-days")
    facts = store_facts(
        admin,
        plant,
        812.0,
        START,
        "Initial enrollment",
        expected_revision=0,
        region_revision=region.revision,
    )
    capacity = latest_capacity(plant.pk)
    assert capacity is not None
    plant_facts = undated_plant_facts(region.latitude, region.longitude, region.timezone, facts)
    site = WeatherSite(plant_facts, facts, capacity, QUIET_NOW, Mode.PAID, "net_export")

    assert (
        assemble_history_refusal(
            plant_facts,
            QUIET_NOW,
            START,
            (),
            (),
            (),
            ZERO_HISTORY_THRESHOLDS,
            as_of=QUIET_NOW,
        )
        is None
    )
    assert (
        forecast_inputs.history_refusal(site, (), ZERO_HISTORY_THRESHOLDS, as_of=QUIET_NOW) is None
    )


@override_settings(PYRACAST_OPENMETEO_API_KEY="test-only-WEATHER")
def test_reconcile_method_facts_defensive_rechecks_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = QUIET_NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    monkeypatch.setattr(operator, "FACTS_DEFERRED", Deferrals(BACK_OFF))

    member, _, tenant, region, plant = _make_site(label="defensive")
    _seed_run(39.0, 35.0)
    candidate = _FactsCandidate(plant.pk, region.pk, tenant.pk, region.revision, 0, Mode.PAID)

    # Quiet window closes between candidate listing and per-plant write.
    quiet_answers = iter([True, False])
    with monkeypatch.context() as patch:
        patch.setattr(operator, "quiet_for_planning", lambda _moment: next(quiet_answers))
        assert reconcile_method_facts(now) == []
    assert not PlantMethodFacts.objects.filter(plant=plant).exists()

    # Candidate revision stale or region revision stale under lock returns None.
    assert (
        _record_candidate_facts(
            _FactsCandidate(plant.pk, region.pk, tenant.pk, region.revision + 1, 0, Mode.PAID), now
        )
        is None
    )
    assert (
        _record_candidate_facts(
            _FactsCandidate(plant.pk, region.pk, tenant.pk, region.revision, 1, Mode.PAID), now
        )
        is None
    )

    # Missing source run or already-recorded proposal under lock returns None.
    with monkeypatch.context() as patch:
        patch.setattr(
            operator,
            "proposed_facts",
            lambda _plant, _today, **_kwargs: ProposedFacts(0, None, START, False, None, None),
        )
        assert _record_candidate_facts(candidate, now) is None

    with monkeypatch.context() as patch:
        patch.setattr(weather_history_eligibility, "history_capacity", lambda *_: None)
        assert _record_candidate_facts(candidate, now) is None

    with monkeypatch.context() as patch:
        patch.setattr(
            operator,
            "proposed_facts",
            lambda _plant, _today, **_kwargs: ProposedFacts(0, 50_000, START, False, 1),
        )
        with pytest.raises(ValueError, match="valid altitude range"):
            _record_candidate_facts(candidate, now)

    # Non-lock OperationalError propagates out of _record_candidate_facts.
    def connection_dropped(*_args: object, **_kwargs: object) -> Plant:
        raise OperationalError("connection lost")

    with monkeypatch.context() as patch:
        patch.setattr(operator, "_lock_facts_plant", connection_dropped)
        with pytest.raises(OperationalError, match="connection lost"):
            _record_candidate_facts(candidate, now)

    # Derived history_from outside [production_start, today] fails per plant and backs off.
    with monkeypatch.context() as patch:
        patch.setattr(operator, "_facts_candidates", lambda _now: [candidate])
        patch.setattr(
            operator,
            "proposed_facts",
            lambda _plant, _today, **_kwargs: ProposedFacts(
                0, 812.0, START - timedelta(days=1), False, 1
            ),
        )
        with pytest.raises(ItemsFailedError) as raised:
            reconcile_method_facts(now)
    assert raised.value.count == 1
    monkeypatch.setattr(operator, "FACTS_DEFERRED", Deferrals(BACK_OFF))

    # Plant trashed between candidate selection and lock returns None cleanly.
    trash_region(WorkspaceMember(member), tenant.pk, region.pk)
    assert _record_candidate_facts(candidate, now) is None


def test_plant_morning_to_open_and_stored_period_boundaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = QUIET_NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    member, admin, tenant, region, plant = _make_site(label="slots-bounds")

    assert stored_period(plant, now) is None
    assert plant_morning_to_open(plant.pk, now) is None

    facts = store_facts(
        admin,
        plant,
        812.0,
        START,
        "Enroll for slots",
        expected_revision=0,
        region_revision=region.revision,
    )
    next_morning = datetime(2026, 12, 11, 6, 0, tzinfo=UTC)
    assert plant_morning_to_open(plant.pk, next_morning) == datetime(
        2026, 12, 11, 5, 40, tzinfo=UTC
    )

    # Out-of-cell facts passed directly to morning_to_open return None.
    Region.objects.filter(pk=region.pk).update(latitude=38.0, longitude=34.0)
    plant.region.refresh_from_db()
    facts.plant = plant
    assert morning_to_open(facts, next_morning) is None

    # Inactive/trashed plant returns None from plant_morning_to_open.
    trash_region(WorkspaceMember(member), tenant.pk, region.pk)
    assert plant_morning_to_open(plant.pk, next_morning) is None


def test_console_provenance_shows_automatic_for_clamped_moved_history_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = QUIET_NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    member, admin, tenant, region, plant = _make_site(
        label="clamped-ui", latitude=39.0, longitude=35.0, first_day=date(2025, 1, 1)
    )
    store_facts(
        admin,
        plant,
        812.0,
        date(2025, 12, 10),
        "Initial survey at cell A",
        expected_revision=0,
        region_revision=region.revision,
    )
    later_start = date(2026, 3, 1)
    capacity = latest_capacity(plant.pk)
    assert capacity is not None
    record_capacity(
        plant,
        (
            Row(
                entry=1,
                first_day=later_start,
                export_limit_mw=80.0,
                dc_capacity_mw=100.0,
                arrays=(assumed_array_for_mounting(MountingType.TRACKING),),
            ),
        ),
        actor=admin,
        origin=CapacityOrigin.PLATFORM,
        recorded_at=now + timedelta(minutes=1),
        revision=capacity.revision + 1,
    )
    revise_plant(
        WorkspaceMember(member),
        tenant.pk,
        region.pk,
        plant.pk,
        PlantParameters(name=plant.name, production_start=later_start),
    )
    change = request_location_change(
        WorkspaceMember(member),
        region.pk,
        tenant.pk,
        expected_revision=region.revision,
        latitude=39.9334,
        longitude=32.8597,
    )
    approve_location_change(admin, change.pk, expected_revision=region.revision)
    approve_region(admin, region.pk, now + timedelta(minutes=2), verified_market_code=False)

    client, _ = verified_admin()
    html = client.get(f"/admin/plants/{region.pk}/", HTTP_ACCEPT_LANGUAGE="en").content.decode()
    assert "Waiting for weather data." in html
    assert "1 March 2026" in html
    assert "Set automatically" in html


def test_history_planner_propagates_non_lock_operational_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    *_, plant = _make_site(label="planner-op-err")

    def connection_dropped(*_args: object, **_kwargs: object) -> Plant | None:
        raise OperationalError("connection lost")

    monkeypatch.setattr(weather_history_reconcile, "lock_history_plant", connection_dropped)
    with pytest.raises(OperationalError, match="connection lost"):
        weather_history_reconcile._open(plant.pk, QUIET_NOW)


@pytest.mark.parametrize("race", ["open_load", "purged"])
def test_history_planner_skips_when_open_load_or_purge_commits_before_lock(
    monkeypatch: pytest.MonkeyPatch, race: str
) -> None:
    now = QUIET_NOW
    monkeypatch.setattr(timezone, "now", lambda: now)
    planner = weather_history_reconcile._Rotation()
    monkeypatch.setattr(weather_history_reconcile, "_admissions", planner)

    member, _, tenant, region, plant = _make_site(label=f"planner-race-{race}")
    WeatherFeed.objects.all().delete()
    assert plant.current_configuration is not None
    day_start = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
    ProductionObservation.objects.create(
        plant=plant,
        configuration=plant.current_configuration,
        measurement_basis=plant.current_configuration.measurement_basis,
        starts_at=day_start,
        ends_at=day_start + timedelta(hours=1),
        energy_mwh=25.0,
        quality="valid",
        source="manual",
        is_current=True,
        recorded_by=member,
    )

    if race == "open_load":

        def commit_open_load() -> int:
            from tests.support.weather_loads import weather_feed

            return weather_feed(plant).pk

        _, first_load_id = paused_in(
            monkeypatch,
            weather_history_reconcile,
            "lock_history_plant",
            lambda: weather_history_reconcile.reconcile_weather_feeds(now),
            commit_open_load,
        )
        assert list(WeatherFeed.objects.values_list("pk", flat=True)) == [first_load_id]
        assert not weather_history_reconcile._eligible_plants().filter(pk=plant.pk).exists()
    else:

        def purge_site() -> None:
            trash_region(WorkspaceMember(member), tenant.pk, region.pk)
            purge_expired(now + RETENTION + timedelta(seconds=1))

        paused_in(
            monkeypatch,
            weather_history_reconcile,
            "lock_history_plant",
            lambda: weather_history_reconcile.reconcile_weather_feeds(now),
            purge_site,
        )
        assert not Plant.objects.filter(pk=plant.pk).exists()
        assert not WeatherFeed.objects.exists()

    assert not weather_history_reconcile._eligible_plants().exists()
    assert planner.failures.active(now) == []


@pytest.mark.parametrize(("minute", "first"), [(59, date(2026, 7, 1)), (60, date(2026, 7, 2))])
def test_the_local_approval_day_requires_current_configuration_and_capacity(
    monkeypatch: pytest.MonkeyPatch, minute: int, first: date
) -> None:
    approval = datetime(2027, 7, 1, 20, tzinfo=UTC) + timedelta(minutes=minute)
    monkeypatch.setattr(timezone, "now", lambda: QUIET_NOW)
    *_, plant = _make_site(label="midnight")
    plant.region.approved_at = approval
    now = approval + timedelta(days=1)
    moved_to(date(2026, 9, 30))

    def proposal() -> ProposedFacts:
        return operator.proposed_facts(plant, now.date(), as_of=now, mode=Mode.PAID)

    assert proposal().history_from == first
    config = plant.current_configuration
    assert config is not None
    config.timezone = "Europe/Berlin"
    assert proposal().history_from is None
    config.timezone = plant.region.timezone
    config.production_start = START + timedelta(days=1)
    assert proposal().history_from is None


@pytest.mark.parametrize("bad_reason", ["", "   "], ids=["empty", "whitespace"])
def test_person_method_facts_reject_blank_or_whitespace_reason(bad_reason: str) -> None:
    system = make_system(approved=True)
    plant = Plant.objects.create(region=system.region, name="Plant")
    with pytest.raises(IntegrityError) as raised, transaction.atomic():
        PlantMethodFacts.objects.create(
            plant=plant,
            revision=1,
            altitude_m=1060.0,
            latitude=system.region.latitude,
            longitude=system.region.longitude,
            history_from=date(2025, 11, 1),
            recorded_at=NOW,
            actor=system.admin,
            reason=bad_reason,
        )
    assert violated_constraint(raised.value) == "plantmethodfacts_source_chk"


def test_method_facts_origin_defaults_to_person_and_stays_immutable() -> None:
    system = make_system(approved=True)
    plant = Plant.objects.create(region=system.region, name="Plant")
    facts = PlantMethodFacts.objects.create(
        plant=plant,
        revision=1,
        altitude_m=1130.0,
        latitude=system.region.latitude,
        longitude=system.region.longitude,
        history_from=date(2025, 11, 1),
        recorded_at=NOW,
        actor=system.admin,
        reason="Initial survey",
    )

    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO plants_plantmethodfacts
                (plant_id, revision, altitude_m, latitude, longitude, history_from,
                 recorded_at, actor_id, reason)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING origin, source_run_id
            """,
            [
                plant.pk,
                2,
                1140.0,
                40.0,
                29.0,
                date(2025, 11, 2),
                NOW,
                system.admin.pk,
                "SQL default test",
            ],
        )
        inserted_origin, inserted_run = cursor.fetchone()
    assert inserted_origin == "person"
    assert inserted_run is None

    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        PlantMethodFacts.objects.filter(pk=facts.pk).update(altitude_m=999.0)


def test_method_facts_provenance_constraints_and_run_protection() -> None:
    system = make_system(approved=True)
    plant = Plant.objects.create(region=system.region, name="Plant")
    run = _seed_run(40.0, 29.0, elevation_m=1060.0)

    invalid_shapes: list[tuple[str, int | None, int | None, str, set[str]]] = [
        ("system", None, None, "", {"plantmethodfacts_source_chk"}),
        ("system", run.pk, system.admin.pk, "", {"plantmethodfacts_source_chk"}),
        ("system", run.pk, None, "unexpected note", {"plantmethodfacts_source_chk"}),
        ("person", run.pk, system.admin.pk, "valid reason", {"plantmethodfacts_source_chk"}),
        ("person", None, None, "valid reason", {"plantmethodfacts_source_chk"}),
        ("person", None, system.admin.pk, "", {"plantmethodfacts_source_chk"}),
        ("person", None, system.admin.pk, "   ", {"plantmethodfacts_source_chk"}),
        (
            "other",
            None,
            system.admin.pk,
            "valid reason",
            {"plantmethodfacts_origin_chk", "plantmethodfacts_source_chk"},
        ),
    ]
    for revision, (origin, source_run_id, actor_id, reason, expected) in enumerate(
        invalid_shapes, start=1
    ):
        with (
            pytest.raises(IntegrityError) as raised,
            transaction.atomic(),
            connection.cursor() as cursor,
        ):
            cursor.execute(
                """
                INSERT INTO plants_plantmethodfacts
                    (plant_id, revision, altitude_m, latitude, longitude, history_from,
                     recorded_at, origin, source_run_id, actor_id, reason)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                [
                    plant.pk,
                    revision,
                    1060.0,
                    system.region.latitude,
                    system.region.longitude,
                    date(2025, 11, 1),
                    NOW,
                    origin,
                    source_run_id,
                    actor_id,
                    reason,
                ],
            )
        assert violated_constraint(raised.value) in expected

    facts = PlantMethodFacts.objects.create(
        plant=plant,
        revision=1,
        altitude_m=1060.0,
        latitude=system.region.latitude,
        longitude=system.region.longitude,
        history_from=date(2025, 11, 1),
        recorded_at=NOW,
        origin="system",
        source_run=run,
        actor=None,
        reason="",
    )
    assert facts.source_run_id == run.pk
    with pytest.raises(ProtectedError):
        run.delete()
    with pytest.raises(IntegrityError), transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("DELETE FROM hosted_weather_hostedrun WHERE id = %s", [run.pk])
    assert Plant.objects.filter(pk=plant.pk).exists()

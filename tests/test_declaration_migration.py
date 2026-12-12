from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from django.apps import apps as live_apps
from django.apps.registry import Apps
from django.contrib.auth.models import User
from django.db import connection
from django.db.models import Model
from django.utils import timezone

from pyracast.metering.models import (
    EpiasCollectionJob,
    EpiasConnection,
    EpiasConnectionRevision,
    EpiasSnapshot,
)
from pyracast.plants.models import (
    CalibrationRun,
    Plant,
    PlantCapacity,
    PlantCapacityRow,
    PlantConfiguration,
    PlantEvent,
    PlantMethodFacts,
    PlantSubmission,
)
from pyracast.regions.models import Region, RegionLocationChangeRequest
from tests.support.domain import System
from tests.support.migrations import (
    forward,
    historical_create,
    historical_rows,
    legacy_system,
    migrate_schema,
    table_columns,
)

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = ("plants", "0018_capacity_only_in_list")
TARGET = ("plants", "0019_declaration")
FIRST = date(2025, 10, 23)
OLDER_FIRST = date(2025, 11, 1)
PENDING = date(2026, 6, 1)
HISTORY = date(2025, 12, 4)
MOVED = 39.9334, 32.8597
METER_CUTOVER = datetime(2026, 12, 10, 13, tzinfo=UTC)
METER_START = date(2026, 12, 8)
HELD_EIC = "48W0000000001234"
DISCONNECTED_EIC = "48W0000000001235"


def capacity(apps: Apps, system: System, plant: Plant, day: date, number: int = 1) -> None:
    revision = historical_create(
        apps,
        PlantCapacity,
        plant_id=plant.pk,
        revision=number,
        origin="workspace",
        actor_id=system.member.pk,
        recorded_at=system.binding.validated_at,
    )
    historical_create(
        apps,
        PlantCapacityRow,
        capacity_id=revision.pk,
        entry=1,
        first_day=day,
        dc_capacity_mw=100,
        export_limit_mw=80,
    )


def configured(
    apps: Apps, system: System, plant: Plant, revision: int, mounting: str, *, bound: bool = True
) -> int:
    result = historical_create(
        apps,
        PlantConfiguration,
        plant_id=plant.pk,
        region_id=system.region.pk,
        binding_id=system.binding.pk if bound else None,
        region_revision=system.region.revision,
        revision=revision,
        latitude=system.region.latitude,
        longitude=system.region.longitude,
        timezone=system.region.timezone,
        mounting_type=mounting,
        created_by_id=system.member.pk,
    )
    plant.current_configuration_id = result.pk
    plant.save(update_fields=("current_configuration",))
    return result.pk


def pending(apps: Apps, system: System, mounting: str = "fixed") -> int:
    region = historical_create(
        apps,
        Region,
        tenant_id=system.tenant.pk,
        name="Pending",
        latitude=41,
        longitude=28,
        timezone="Europe/Istanbul",
    )
    plant = historical_create(apps, Plant, region_id=region.pk, name=region.name)
    capacity(apps, system, plant, PENDING)
    historical_create(
        apps,
        PlantSubmission,
        plant_id=plant.pk,
        mounting_type=mounting,
        submitted_by_id=system.member.pk,
    )
    return plant.pk


def move(
    apps: Apps,
    system: System,
    point: tuple[float, float],
    reviewed_at: datetime,
    zone: str = "Europe/Istanbul",
) -> None:
    historical_create(
        apps,
        RegionLocationChangeRequest,
        region_id=system.region.pk,
        requested_by_id=system.member.pk,
        base_revision=system.region.revision,
        latitude=point[0],
        longitude=point[1],
        timezone=zone,
        status="approved",
        reviewed_by_id=system.admin.pk,
        reviewed_at=reviewed_at,
    )
    system.region.latitude, system.region.longitude = point
    system.region.timezone = zone
    system.region.revision += 1
    system.region.save(update_fields=("latitude", "longitude", "timezone", "revision"))


def configured_at(
    apps: Apps,
    system: System,
    plant: Plant,
    revision: int,
    at: datetime,
    monkeypatch: pytest.MonkeyPatch,
    *,
    bound: bool = True,
) -> int:
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: at)
        return configured(apps, system, plant, revision, "tracking", bound=bound)


def recorded_facts(
    apps: Apps, system: System, plant: Plant, revision: int, at: datetime
) -> PlantMethodFacts:
    return historical_create(
        apps,
        PlantMethodFacts,
        plant_id=plant.pk,
        revision=revision,
        recorded_at=at,
        altitude_m=811 + revision,
        history_from=HISTORY,
        actor_id=system.admin.pk,
        reason="Use the site's recorded history",
    )


def test_declaration_upgrade_uses_the_latest_capacity_list_and_the_only_location_of_the_facts(
    leaf: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    apps = migrate_schema(PREVIOUS)
    system = legacy_system(apps)
    plant = historical_create(apps, Plant, region_id=system.region.pk, name="Tracking")
    capacity(apps, system, plant, OLDER_FIRST)
    capacity(apps, system, plant, FIRST, number=2)
    pending_id = pending(apps, system)
    point = system.region.latitude, system.region.longitude
    configurations = []
    for number in (1, 2):
        # Facts tied with each configuration: one point, so the tie needs no ordering.
        recorded_at = timezone.now() + timedelta(days=number)
        configurations.append(configured_at(apps, system, plant, number, recorded_at, monkeypatch))
        recorded_facts(apps, system, plant, number, recorded_at)
    historical_create(
        apps,
        RegionLocationChangeRequest,
        region_id=system.region.pk,
        requested_by_id=system.member.pk,
        base_revision=system.region.revision,
        latitude=MOVED[0],
        longitude=MOVED[1],
        timezone="Europe/Istanbul",
        status="pending",
    )
    region = historical_create(
        apps,
        Region,
        tenant_id=system.tenant.pk,
        name="Moved",
        latitude=39,
        longitude=35,
        timezone="Europe/Istanbul",
    )
    elsewhere = replace(system, region=region)
    moved = historical_create(apps, Plant, region_id=region.pk, name=region.name)
    capacity(apps, system, moved, FIRST)
    first_at = timezone.now()
    configured_at(apps, elsewhere, moved, 1, first_at, monkeypatch, bound=False)
    move(apps, elsewhere, MOVED, first_at + timedelta(hours=1))
    configured_at(
        apps, elsewhere, moved, 2, first_at + timedelta(hours=1), monkeypatch, bound=False
    )

    migrated = migrate_schema(TARGET)
    declarations: Any = migrated.get_model("plants", "PlantConfiguration")._default_manager
    assert (
        list(
            declarations.filter(pk__in=configurations)
            .order_by("revision")
            .values_list("production_start", "eic", "mounting_type")
        )
        == [(FIRST, "", "tracking")] * 2
    )
    assert list(
        declarations.filter(plant_id=moved.pk)
        .order_by("revision")
        .values_list("latitude", "longitude", "production_start")
    ) == [(39, 35, FIRST), (*MOVED, FIRST)]
    submissions = migrated.get_app_config("plants").get_model("PlantSubmission")._default_manager
    assert submissions.values_list("production_start", "eic").get(plant_id=pending_id) == (
        PENDING,
        "",
    )
    facts = historical_rows(migrated, PlantMethodFacts).filter(plant_id=plant.pk)
    assert list(
        facts.order_by("revision").values_list(
            "latitude", "longitude", "altitude_m", "history_from"
        )
    ) == [(*point, 812, HISTORY), (*point, 813, HISTORY)]


def test_declaration_upgrade_stamps_a_plant_whose_approved_time_zone_corrections_kept_its_point(
    leaf: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    apps = migrate_schema(PREVIOUS)
    system = legacy_system(apps)
    plant = historical_create(apps, Plant, region_id=system.region.pk, name="Tracking")
    capacity(apps, system, plant, FIRST)
    point = system.region.latitude, system.region.longitude
    start = timezone.now()
    configured_at(apps, system, plant, 1, start, monkeypatch)
    recorded_facts(apps, system, plant, 1, start + timedelta(hours=1))
    move(apps, system, point, start + timedelta(hours=2), zone="UTC")
    move(apps, system, point, start + timedelta(hours=3))
    configured_at(apps, system, plant, 2, start + timedelta(hours=3), monkeypatch, bound=False)

    migrated = migrate_schema(TARGET)

    facts = historical_rows(migrated, PlantMethodFacts).filter(plant_id=plant.pk)
    assert list(facts.values_list("latitude", "longitude", "altitude_m")) == [(*point, 812)]


def test_the_capacity_and_declaration_cutovers_keep_a_plant_whose_configuration_differs(
    leaf: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    earlier = {"first_day": "2025-09-15", "dc_mw": 41.25, "export_limit_mw": 30.5}
    in_force = {"first_day": "2026-05-04", "dc_mw": 44.75, "export_limit_mw": 33.5}
    cutover = datetime(2026, 12, 10, 5, 40, tzinfo=UTC)
    apps = migrate_schema(("plants", "0016_configuration_location"))
    system = legacy_system(apps)
    plant = historical_create(apps, Plant, region_id=system.region.pk, name="Tracking")
    with monkeypatch.context() as clock:
        clock.setattr(timezone, "now", lambda: cutover - timedelta(days=10))
        configuration = historical_create(
            apps,
            PlantConfiguration,
            plant_id=plant.pk,
            region_id=system.region.pk,
            binding_id=system.binding.pk,
            region_revision=system.region.revision,
            revision=1,
            latitude=system.region.latitude,
            longitude=system.region.longitude,
            timezone=system.region.timezone,
            mounting_type="tracking",
            export_limit_mw=32.5,
            dc_capacity_mw=43.25,
            created_by_id=system.member.pk,
        )
        historical_create(
            apps,
            PlantSubmission,
            plant_id=plant.pk,
            mounting_type="tracking",
            export_limit_mw=32.5,
            dc_capacity_mw=43.25,
            submitted_by_id=system.member.pk,
        )
    plant.current_configuration_id = configuration.pk
    plant.save(update_fields=("current_configuration",))
    for revision, periods in ((1, [earlier]), (2, [earlier, in_force])):
        historical_create(
            apps,
            PlantMethodFacts,
            plant_id=plant.pk,
            revision=revision,
            recorded_at=cutover - timedelta(days=5 - revision),
            altitude_m=900,
            history_from=HISTORY,
            actor_id=system.admin.pk,
            reason="Site history",
            facts=periods,
        )
    monkeypatch.setattr(timezone, "now", lambda: cutover)
    capsys.readouterr()

    migrated = migrate_schema(TARGET)

    assert (
        f"plants: plant {plant.pk}: configuration 32.5 MW / 43.25 MWp, "
        "capacity in force 33.5 MW / 44.75 MWp"
    ) in capsys.readouterr().out
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT name FROM django_migrations WHERE app = 'plants' AND name >= '0017' ORDER BY id"
        )
        assert [name for (name,) in cursor.fetchall()] == [
            "0017_plant_capacity",
            "0018_capacity_only_in_list",
            "0019_declaration",
        ]
    assert "dc_capacity_mw" not in table_columns("plants_plantconfiguration")
    latest = historical_rows(migrated, PlantCapacity).filter(plant_id=plant.pk).latest("revision")
    assert list(
        historical_rows(migrated, PlantCapacityRow)
        .filter(capacity_id=latest.pk)
        .order_by("first_day")
        .values_list("first_day", "export_limit_mw", "dc_capacity_mw")
    ) == [(date(2025, 9, 15), 30.5, 41.25), (date(2026, 5, 4), 33.5, 44.75)]
    for model in (PlantConfiguration, PlantSubmission):
        assert historical_rows(migrated, model).values_list("production_start", "eic").get(
            plant_id=plant.pk
        ) == (date(2025, 9, 15), "")
    point = system.region.latitude, system.region.longitude
    assert list(
        historical_rows(migrated, PlantMethodFacts)
        .filter(plant_id=plant.pk)
        .order_by("revision")
        .values_list("latitude", "longitude")
    ) == [point, point]


@pytest.mark.parametrize(
    "rule",
    [
        "forecast details recorded before the first approved location",
        "region point is outside the forecast area",
        "pending request point is outside the forecast area",
    ],
)
def test_declaration_upgrade_refuses_locations_it_cannot_verify(leaf: None, rule: str) -> None:
    apps = migrate_schema(PREVIOUS)
    system = legacy_system(apps)
    region = system.region
    row: Model
    if rule.startswith("forecast"):
        plant = historical_create(apps, Plant, region_id=region.pk, name="Tracking")
        capacity(apps, system, plant, FIRST)
        configuration_id = configured(apps, system, plant, 1, "tracking")
        configuration = historical_rows(apps, PlantConfiguration).get(pk=configuration_id)
        row = recorded_facts(
            apps, system, plant, 1, configuration.created_at - timedelta(seconds=1)
        )
        subject = f"Plant {plant.pk}"
    elif rule.startswith("region"):
        region.latitude, region.longitude = 40.6401, 22.9444
        region.deleted_at = timezone.now()
        region.save(update_fields=("latitude", "longitude", "deleted_at"))
        row = region
        subject = f"Region {region.pk}"
    else:
        row = historical_create(
            apps,
            RegionLocationChangeRequest,
            region_id=region.pk,
            requested_by_id=system.member.pk,
            base_revision=region.revision,
            latitude=40.6401,
            longitude=22.9444,
            timezone="Europe/Istanbul",
            status="pending",
        )
        subject = f"Region {region.pk}"
    tables = ("plants_plantsubmission", "plants_plantconfiguration", "plants_plantmethodfacts")
    columns = {table: table_columns(table) for table in tables}
    rows = type(row)._base_manager.filter(pk=row.pk)
    stored = rows.values().get()

    with pytest.raises(RuntimeError, match=f"{subject}: {rule}"):
        migrate_schema(TARGET)

    assert {table: table_columns(table) for table in tables} == columns
    assert rows.values().get() == stored


@pytest.mark.parametrize(
    "steps",
    [
        pytest.param(
            (("facts", 0), ("move", 0), ("configure", 0)),
            id="move-and-first-approval-at-the-instant-of-the-facts",
        ),
        pytest.param(
            (("configure", 0), ("move", 0), ("configure", 0), ("configure", 1), ("facts", 1)),
            id="facts-after-tied-configurations-at-two-points-refused-on-purpose",
        ),
        pytest.param(
            (("configure", 0), ("move", 1), ("facts", 2)),
            id="facts-after-a-move-before-reapproval",
        ),
        pytest.param(
            (("configure", 0), ("facts", 1), ("move", 2), ("configure", 2)),
            id="move-after-the-facts-refused-on-purpose",
        ),
        pytest.param(
            (("configure", 0), ("facts", 1), ("move", 2), ("return", 3), ("configure", 3)),
            id="move-away-and-back-with-every-configuration-at-one-point",
        ),
    ],
)
def test_declaration_upgrade_refuses_forecast_details_of_a_plant_that_moved(
    leaf: None, monkeypatch: pytest.MonkeyPatch, steps: tuple[tuple[str, int], ...]
) -> None:
    apps = migrate_schema(PREVIOUS)
    system = legacy_system(apps)
    plant = historical_create(apps, Plant, region_id=system.region.pk, name="Tracking")
    capacity(apps, system, plant, FIRST)
    origin = system.region.latitude, system.region.longitude
    start = timezone.now()
    revision = 0
    for step, hour in steps:
        at = start + timedelta(hours=hour)
        if step == "configure":
            revision += 1
            configured_at(apps, system, plant, revision, at, monkeypatch)
        elif step in ("move", "return"):
            move(apps, system, MOVED if step == "move" else origin, at)
        else:
            recorded_facts(apps, system, plant, 1, at)
    tables = ("plants_plantsubmission", "plants_plantconfiguration", "plants_plantmethodfacts")
    columns = {table: table_columns(table) for table in tables}
    facts = historical_rows(apps, PlantMethodFacts).filter(plant_id=plant.pk)
    stored = list(facts.values())

    with pytest.raises(
        RuntimeError,
        match=f"Plant {plant.pk}: forecast details of a plant that has been at more than one "
        "location",
    ):
        migrate_schema(TARGET)

    assert {table: table_columns(table) for table in tables} == columns
    assert list(facts.values()) == stored


@pytest.mark.parametrize("rule", ["submission", "configuration", "region", "pending request"])
def test_declaration_upgrade_refuses_unsupported_rows_before_changing_the_schema(
    leaf: None, rule: str
) -> None:
    apps = migrate_schema(PREVIOUS)
    system = legacy_system(apps)
    if rule == "submission":
        identifier = pending(apps, system, "unknown")
    elif rule == "configuration":
        plant = historical_create(apps, Plant, region_id=system.region.pk, name="Tracking")
        capacity(apps, system, plant, FIRST)
        configured(apps, system, plant, 1, "unknown")
        configured(apps, system, plant, 2, "tracking")
        identifier = plant.pk
    else:
        identifier = system.region.pk
        if rule == "region":
            system.region.timezone = "Europe/Berlin"
            system.region.deleted_at = system.binding.validated_at
            system.region.save(update_fields=("timezone", "deleted_at"))
        else:
            historical_create(
                apps,
                RegionLocationChangeRequest,
                region_id=system.region.pk,
                requested_by_id=system.member.pk,
                base_revision=1,
                latitude=37.98,
                longitude=23.73,
                timezone="Europe/Athens",
                status="pending",
            )
    tables = ("plants_plantsubmission", "plants_plantconfiguration", "plants_plantmethodfacts")
    initial = {table: table_columns(table) for table in tables}

    with pytest.raises(RuntimeError) as failure:
        migrate_schema(TARGET)
    message = str(failure.value).lower()
    assert str(identifier) in message
    assert rule in message
    assert {table: table_columns(table) for table in tables} == initial


@pytest.mark.parametrize("revisions", [0, 2], ids=["absent", "emptied"])
def test_declaration_upgrade_refuses_a_plant_without_a_dated_capacity_row(
    leaf: None, revisions: int
) -> None:
    apps = migrate_schema(PREVIOUS)
    system = legacy_system(apps)
    plant = historical_create(apps, Plant, region_id=system.region.pk, name="Tracking")
    if revisions:
        capacity(apps, system, plant, FIRST)
        historical_create(
            apps,
            PlantCapacity,
            plant_id=plant.pk,
            revision=revisions,
            origin="workspace",
            actor_id=system.member.pk,
            recorded_at=system.binding.validated_at,
        )
    configured(apps, system, plant, 1, "tracking")
    tables = ("plants_plantsubmission", "plants_plantconfiguration", "plants_plantmethodfacts")
    initial = {table: table_columns(table) for table in tables}

    with pytest.raises(
        RuntimeError, match=f"Plant {plant.pk}: latest capacity revision needs a dated row"
    ):
        migrate_schema(TARGET)

    assert {table: table_columns(table) for table in tables} == initial


def historical_plant_configuration(
    schema: Apps, region: Region, actor: User, eic: str, binding_id: int | None = None
) -> tuple[Plant, PlantConfiguration]:
    plant = historical_create(schema, Plant, region_id=region.pk, name=region.name)
    configuration = historical_create(
        schema,
        PlantConfiguration,
        plant_id=plant.pk,
        region_id=region.pk,
        region_revision=region.revision,
        revision=1,
        latitude=region.latitude,
        longitude=region.longitude,
        timezone=region.timezone,
        created_by_id=actor.pk,
        binding_id=binding_id,
        production_start=METER_START,
        eic=eic,
    )
    historical_rows(schema, Plant).filter(pk=plant.pk).update(
        current_configuration_id=configuration.pk
    )
    return plant, configuration


def test_upgrade_keeps_legacy_connections_and_history_and_seeds_existing_declarations(
    leaf: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: METER_CUTOVER)
    schema = migrate_schema(
        ("metering", "0011_official_schedule_job_refused_call"), ("plants", "0019_declaration")
    )
    system = legacy_system(schema)
    historical_rows(schema, Region).filter(pk=system.region.pk).update(
        status="approved",
        approved_at=METER_CUTOVER,
        approved_revision=1,
        approved_binding_id=system.binding.pk,
    )
    enabled_plant, enabled_configuration = historical_plant_configuration(
        schema, system.region, system.member, "", system.binding.pk
    )
    expected_connections = []
    expected_revisions = []
    for index, code in enumerate((HELD_EIC, DISCONNECTED_EIC, "48W0000000001236")):
        if index == 0:
            plant = enabled_plant
        else:
            region = historical_create(
                schema,
                Region,
                tenant_id=system.tenant.pk,
                name=f"Disabled plant {index}",
                latitude=40 + index / 10,
                longitude=29,
                timezone="Europe/Istanbul",
                status="approved",
                approved_revision=1,
                approved_at=METER_CUTOVER,
            )
            plant, _ = historical_plant_configuration(schema, region, system.member, code)
        link = historical_create(
            schema,
            EpiasConnection,
            plant_id=plant.pk,
            provider_plant_id=71 + index,
            eic=code,
            name=plant.name,
            enabled=index == 0,
            connected_by_id=system.admin.pk,
            revision=3,
        )
        row = historical_create(
            schema,
            EpiasConnectionRevision,
            connection_id=link.pk,
            revision=3,
            provider_plant_id=link.provider_plant_id,
            eic=code,
            connected_at=METER_CUTOVER - timedelta(days=2),
        )
        expected_connections.append(
            (
                link.pk,
                index == 0,
                3,
                system.admin.pk,
                index != 0,
                system.admin.pk if index == 1 else None,
            )
        )
        expected_revisions.append((row.pk, link.pk, row.provider_plant_id, code))
        if index == 0:
            enabled_link = link
        elif index == 1:
            hold_details = {"provider_plant_id": link.provider_plant_id, "eic": code, "revision": 3}
            held_event = historical_create(
                schema,
                PlantEvent,
                plant_id=plant.pk,
                actor_id=system.admin.pk,
                action="epias_disconnected",
                details=hold_details,
            )

    pending_region = historical_create(
        schema,
        Region,
        tenant_id=system.tenant.pk,
        name="Pending plant",
        latitude=40.4,
        longitude=29,
        timezone="Europe/Istanbul",
    )
    pending = historical_create(
        schema, Plant, region_id=pending_region.pk, name=pending_region.name
    )
    historical_create(
        schema,
        PlantSubmission,
        plant_id=pending.pk,
        submitted_by_id=system.member.pk,
        eic="48W0000000001237",
        production_start=METER_START,
    )
    day = METER_START
    old_job = historical_create(
        schema,
        EpiasCollectionJob,
        plant_id=enabled_plant.pk,
        connection_id=enabled_link.pk,
        configuration_id=enabled_configuration.pk,
        connection_revision=3,
        provider_plant={"id": 71, "eic": HELD_EIC},
        target_date=day,
        scheduled_for=METER_CUTOVER,
        available_at=METER_CUTOVER,
        status="succeeded",
    )
    stored = historical_create(
        schema,
        EpiasSnapshot,
        job_id=old_job.pk,
        attempt=1,
        connection_id=enabled_link.pk,
        configuration_id=enabled_configuration.pk,
        target_date=day,
        collected_at=METER_CUTOVER,
        available_at=METER_CUTOVER,
        raw_payload={"items": []},
        readings=[],
        content_sha256="1" * 64,
    )
    calibration = historical_create(
        schema,
        CalibrationRun,
        plant_id=enabled_plant.pk,
        configuration_id=enabled_configuration.pk,
        binding_id=system.binding.pk,
        requested_by_id=system.admin.pk,
        window_start=METER_START,
        window_end=METER_START + timedelta(days=1),
        cutoff_at=METER_CUTOVER,
    )

    forward()

    assert (
        list(
            EpiasConnection.objects.order_by("pk").values_list(
                "pk",
                "enabled",
                "revision",
                "connected_by_id",
                "reconnect_required",
                "disconnected_by_id",
            )
        )
        == expected_connections
    )
    assert (
        list(
            EpiasConnectionRevision.objects.order_by("pk").values_list(
                "pk", "connection_id", "provider_plant_id", "eic"
            )
        )
        == expected_revisions
    )
    assert PlantEvent.objects.values_list("actor_id", "details").get(pk=held_event.pk) == (
        system.admin.pk,
        hold_details,
    )
    assert CalibrationRun.objects.get(pk=calibration.pk).requested_by_id == system.admin.pk
    assert EpiasSnapshot.objects.values_list("job_id", "target_date", "raw_payload").get(
        pk=stored.pk
    ) == (old_job.pk, day, {"items": []})
    assert PlantConfiguration.objects.values_list("production_start", "eic").get(
        pk=enabled_configuration.pk
    ) == (METER_START, "")
    proposals = live_apps.get_model("metering", "PlantCodeProposal")._default_manager
    assert not proposals.filter(plant_id=enabled_plant.pk).exists()
    queued = proposals.get(plant_id=pending.pk, retired_at__isnull=True)
    assert (queued.eic, queued.outcome) == ("48W0000000001237", "pending")

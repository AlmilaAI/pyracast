from datetime import UTC, date, datetime

import pytest
from django.apps.registry import Apps
from django.db import IntegrityError, connection, transaction
from django.db.models import ProtectedError

from pyracast.db import violated_constraint
from pyracast.hosted_weather.models import HostedRun
from pyracast.plants.models import Plant, PlantMethodFacts
from tests.support.domain import NOW, make_system
from tests.support.migrations import (
    checks,
    forward,
    legacy_system,
    migrate_schema,
    row_values,
)

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = ("plants", "0031_open_blend_v4")


def _seed_legacy_facts(apps: Apps, *, reason: str) -> tuple[int, int, int]:
    system = legacy_system(apps)
    plants = apps.get_model("plants", "Plant")._default_manager
    facts_model = apps.get_model("plants", "PlantMethodFacts")._default_manager
    plant = plants.create(region_id=system.region.pk, name="Legacy plant")
    facts = facts_model.create(
        plant_id=plant.pk,
        revision=1,
        altitude_m=1130.0,
        latitude=system.region.latitude,
        longitude=system.region.longitude,
        history_from=date(2025, 11, 1),
        recorded_at=NOW,
        actor_id=system.admin.pk,
        reason=reason,
    )
    return plant.pk, system.admin.pk, facts.pk


def _seed_hosted_run() -> HostedRun:
    return HostedRun.objects.create(
        model="icon_global",
        kind="fixed_24h",
        first_hour=datetime(2026, 12, 9, 0, 0, tzinfo=UTC),
        hour_count=24,
        latitude="40.00",
        longitude="29.00",
        mode="paid",
        cell_latitude=40.0,
        cell_longitude=29.0,
        elevation_m=1060.0,
        ghi=[100.0] * 24,
        dni=[100.0] * 24,
        dhi=[50.0] * 24,
        temperature_2m=[18.0] * 24,
        wind_speed_10m=[2.0] * 24,
        request={},
        fetched_at=NOW,
        sha256="b" * 64,
    )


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


def test_method_facts_origin_migration_preserves_rows_keeps_default_and_stays_immutable() -> None:
    apps = migrate_schema(PREVIOUS)
    try:
        plant_id, admin_id, facts_id = _seed_legacy_facts(apps, reason="Initial survey")
        facts_model = apps.get_model("plants", "PlantMethodFacts")._default_manager
        before = row_values(facts_model.filter(pk=facts_id))
    finally:
        forward()

    after = row_values(PlantMethodFacts.objects.filter(pk=facts_id))
    origin = after.pop("origin")
    source_run_id = after.pop("source_run_id")
    assert origin == "person"
    assert source_run_id is None
    for key in ("site_location_change_id", "effective_from", "reassessed_for_withdrawal_id"):
        assert after.pop(key) is None
    assert after == before
    assert {"plantmethodfacts_origin_chk", "plantmethodfacts_source_chk"} <= checks(
        "plants_plantmethodfacts"
    )

    # PostgreSQL retains DEFAULT 'person' on origin for revert safety on forward-only schema.
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO plants_plantmethodfacts
                (plant_id, revision, altitude_m, latitude, longitude, history_from,
                 recorded_at, actor_id, reason)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING origin, source_run_id
            """,
            [plant_id, 2, 1140.0, 40.0, 29.0, date(2025, 11, 2), NOW, admin_id, "SQL default test"],
        )
        inserted_origin, inserted_run = cursor.fetchone()
    assert inserted_origin == "person"
    assert inserted_run is None

    # Immutability trigger stays active after the migration.
    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        PlantMethodFacts.objects.filter(pk=facts_id).update(altitude_m=999.0)


def test_method_facts_origin_migration_refuses_whitespace_reason_atomically() -> None:
    apps = migrate_schema(PREVIOUS)
    facts_id = 0
    try:
        _, _, facts_id = _seed_legacy_facts(apps, reason="   ")
        with pytest.raises(ValueError, match="plants_plantmethodfacts"):
            forward()
        facts_model = apps.get_model("plants", "PlantMethodFacts")._default_manager
        assert facts_model.get(pk=facts_id).reason == "   "
    finally:
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM plants_plantmethodfacts WHERE id = %s", [facts_id])
        forward()


def test_method_facts_provenance_constraints_and_run_protection() -> None:
    system = make_system(approved=True)
    plant = Plant.objects.create(region=system.region, name="Plant")
    run = _seed_hosted_run()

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

    # Valid system row protects its referenced HostedRun against ORM and SQL delete.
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


@pytest.mark.parametrize("revision", [None, 1, 3])
def test_site_location_change_backfill_handles_moved_and_unmoved_facts_under_trigger(
    revision: int | None,
) -> None:
    apps = migrate_schema(("plants", "0034_production_import_job"))
    change_id = None
    try:
        plant_id, actor_id, facts_id = _seed_legacy_facts(apps, reason="Site survey")
        region = apps.get_model("plants", "Plant").objects.get(pk=plant_id).region
        if revision:
            change_id = (
                apps.get_model("regions", "RegionLocationChangeRequest")
                .objects.create(
                    region=region,
                    latitude=region.latitude,
                    longitude=region.longitude,
                    timezone=region.timezone,
                    base_revision=revision,
                    status="approved",
                    requested_by_id=actor_id,
                    reviewed_by_id=actor_id,
                    reviewed_at=NOW,
                )
                .pk
            )
    finally:
        forward()
    facts = PlantMethodFacts.objects.get(pk=facts_id)
    assert facts.site_location_change_id == change_id
    from pyracast.method_forecasts.inputs import latest_site_facts

    assert latest_site_facts(plant_id, facts.plant.region) == facts
    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        PlantMethodFacts.objects.filter(pk=facts_id).update(altitude_m=14)

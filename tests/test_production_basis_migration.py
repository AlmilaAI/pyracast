from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from django.db import connection

from pyracast.plants.models import MeasurementBasis
from tests.support.migrations import (
    clear_migration_rows,
    constraints,
    forward,
    migrate,
    migrate_schema,
)

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.usefixtures("leaf")]

PLANTS_BEFORE = ("plants", "0032_method_facts_origin")
PLANTS_TARGET = ("plants", "0033_production_observation_basis_and_import")
BASE_TIME = datetime(2026, 11, 5, 8, 0, tzinfo=UTC)


def _seed_base(hist_apps: Any) -> tuple[Any, Any, Any, Any]:
    tenant = hist_apps.get_model("accounts", "Tenant")._default_manager.create(name="Basis Co")
    member = hist_apps.get_model("auth", "User")._default_manager.create(
        username=f"basis-{uuid4().hex[:8]}"
    )
    region = hist_apps.get_model("regions", "Region")._default_manager.create(
        tenant_id=tenant.pk,
        name="Site",
        latitude=39.0,
        longitude=35.0,
        timezone="Europe/Istanbul",
        status="approved",
        revision=1,
        approved_revision=1,
        approved_at=BASE_TIME,
    )
    plant = hist_apps.get_model("plants", "Plant")._default_manager.create(
        region_id=region.pk,
        name="Plant",
    )
    cfg_mgr = hist_apps.get_model("plants", "PlantConfiguration")._default_manager
    c_net = cfg_mgr.create(
        plant_id=plant.pk,
        region_id=region.pk,
        revision=1,
        region_revision=1,
        latitude=39.0,
        longitude=35.0,
        timezone="Europe/Istanbul",
        production_start=date(2025, 1, 1),
        eic="",
        code_run=0,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        created_by_id=member.pk,
    )
    c_ac = cfg_mgr.create(
        plant_id=plant.pk,
        region_id=region.pk,
        revision=2,
        region_revision=1,
        latitude=39.0,
        longitude=35.0,
        timezone="Europe/Istanbul",
        production_start=date(2025, 1, 1),
        eic="",
        code_run=0,
        measurement_basis=MeasurementBasis.AC_GENERATION,
        created_by_id=member.pk,
    )
    plant.current_configuration_id = c_ac.pk
    plant.save(update_fields=("current_configuration_id",))
    return member, plant, c_net, c_ac


def test_0033_backfills_measurement_basis_and_installs_constraints_and_guards() -> None:
    clear_migration_rows()
    hist_apps = migrate_schema(PLANTS_BEFORE)
    member, plant, c_net, c_ac = _seed_base(hist_apps)
    obs_mgr = hist_apps.get_model("plants", "ProductionObservation")._default_manager
    first = obs_mgr.create(
        plant_id=plant.pk,
        configuration_id=c_net.pk,
        code_run=0,
        starts_at=BASE_TIME,
        ends_at=BASE_TIME + timedelta(hours=1),
        energy_mwh=1.0,
        source="operator",
        recorded_by_id=member.pk,
        is_current=False,
    )
    second = obs_mgr.create(
        plant_id=plant.pk,
        configuration_id=c_net.pk,
        code_run=0,
        starts_at=BASE_TIME,
        ends_at=BASE_TIME + timedelta(hours=1),
        energy_mwh=1.5,
        source="operator",
        recorded_by_id=member.pk,
        supersedes_id=first.pk,
        is_current=True,
    )
    third = obs_mgr.create(
        plant_id=plant.pk,
        configuration_id=c_ac.pk,
        code_run=0,
        starts_at=BASE_TIME + timedelta(hours=1),
        ends_at=BASE_TIME + timedelta(hours=2),
        energy_mwh=2.0,
        source="operator",
        recorded_by_id=member.pk,
        is_current=True,
    )

    after_apps = migrate_schema(PLANTS_TARGET)
    after_obs = after_apps.get_model("plants", "ProductionObservation")._default_manager
    assert dict(after_obs.values_list("pk", "measurement_basis")) == {
        first.pk: MeasurementBasis.NET_EXPORT,
        second.pk: MeasurementBasis.NET_EXPORT,
        third.pk: MeasurementBasis.AC_GENERATION,
    }
    obs_constraints = constraints("plants_productionobservation")
    assert "productionobservation_plant_run_basis_interval_uniq" in obs_constraints
    assert "productionobservation_measurement_basis_chk" in obs_constraints
    assert "productionobservation_import_plant_basis_fk" in obs_constraints
    assert "productionobservation_plant_interval_excl" in obs_constraints
    import_constraints = constraints("plants_productionimport")
    assert "productionimport_id_plant_basis_uniq" in import_constraints
    assert "productionimport_plant_key_uniq" in import_constraints

    # Clean data rolls back cleanly from 0033 to 0032.
    migrate(PLANTS_BEFORE)
    forward()


def test_0033_refuses_corrupted_cross_basis_supersedes_chain() -> None:
    clear_migration_rows()
    hist_apps = migrate_schema(PLANTS_BEFORE)
    member, plant, c_net, c_ac = _seed_base(hist_apps)
    obs_mgr = hist_apps.get_model("plants", "ProductionObservation")._default_manager
    old = obs_mgr.create(
        plant_id=plant.pk,
        configuration_id=c_net.pk,
        code_run=0,
        starts_at=BASE_TIME,
        ends_at=BASE_TIME + timedelta(hours=1),
        energy_mwh=1.0,
        source="operator",
        recorded_by_id=member.pk,
        is_current=False,
    )
    obs_mgr.create(
        plant_id=plant.pk,
        configuration_id=c_ac.pk,
        code_run=0,
        starts_at=BASE_TIME,
        ends_at=BASE_TIME + timedelta(hours=1),
        energy_mwh=2.0,
        source="operator",
        recorded_by_id=member.pk,
        supersedes_id=old.pk,
        is_current=True,
    )

    with pytest.raises(RuntimeError, match="measurement_basis"):
        migrate(PLANTS_TARGET)


def test_0033_reverse_refuses_fifteen_minute_row_or_dual_basis_collision() -> None:
    clear_migration_rows()
    target_apps = migrate_schema(PLANTS_TARGET)
    member, plant, c_net, c_ac = _seed_base(target_apps)
    obs_mgr = target_apps.get_model("plants", "ProductionObservation")._default_manager
    quarter = obs_mgr.create(
        plant_id=plant.pk,
        configuration_id=c_ac.pk,
        code_run=0,
        measurement_basis=MeasurementBasis.AC_GENERATION,
        starts_at=BASE_TIME,
        ends_at=BASE_TIME + timedelta(minutes=15),
        energy_mwh=0.25,
        source="operator",
        recorded_by_id=member.pk,
        is_current=True,
    )
    with pytest.raises(ValueError, match="15"):
        migrate(PLANTS_BEFORE)

    quarter.delete()
    obs_mgr.create(
        plant_id=plant.pk,
        configuration_id=c_net.pk,
        code_run=0,
        measurement_basis=MeasurementBasis.NET_EXPORT,
        starts_at=BASE_TIME,
        ends_at=BASE_TIME + timedelta(hours=1),
        energy_mwh=1.0,
        source="operator",
        recorded_by_id=member.pk,
        is_current=True,
    )
    obs_mgr.create(
        plant_id=plant.pk,
        configuration_id=c_ac.pk,
        code_run=0,
        measurement_basis=MeasurementBasis.AC_GENERATION,
        starts_at=BASE_TIME,
        ends_at=BASE_TIME + timedelta(hours=1),
        energy_mwh=1.1,
        source="operator",
        recorded_by_id=member.pk,
        is_current=True,
    )
    with pytest.raises(ValueError, match="overlapping"):
        migrate(PLANTS_BEFORE)


def test_0033_forward_rehearsal_handles_multi_thousand_observations() -> None:
    clear_migration_rows()
    hist_apps = migrate_schema(PLANTS_BEFORE)
    member, plant, c_net, c_ac = _seed_base(hist_apps)
    obs_model = hist_apps.get_model("plants", "ProductionObservation")
    start = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    obs_model._default_manager.bulk_create(
        [
            obs_model(
                plant_id=plant.pk,
                configuration_id=c_net.pk if index < 1500 else c_ac.pk,
                code_run=0,
                starts_at=start + timedelta(hours=index),
                ends_at=start + timedelta(hours=index + 1),
                energy_mwh=1.0,
                source="operator",
                recorded_by_id=member.pk,
                is_current=True,
            )
            for index in range(3000)
        ]
    )

    after_apps = migrate_schema(PLANTS_TARGET)
    after_obs = after_apps.get_model("plants", "ProductionObservation")._default_manager
    assert after_obs.filter(measurement_basis=MeasurementBasis.NET_EXPORT).count() == 1500
    assert after_obs.filter(measurement_basis=MeasurementBasis.AC_GENERATION).count() == 1500
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT tgenabled FROM pg_trigger "
            "WHERE tgrelid = 'plants_productionobservation'::regclass "
            "AND tgname = 'productionobservation_revision_guard'"
        )
        row = cursor.fetchone()
        assert row is not None
        assert row[0] == "O"

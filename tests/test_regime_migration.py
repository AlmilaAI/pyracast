from datetime import date
from decimal import Decimal
from typing import Any, cast

import pytest
from django.apps.registry import Apps
from django.db import connection
from django.utils import timezone

from pyracast.regions.models import Region
from tests.support.domain import NOW, plant_today
from tests.support.migrations import (
    historical_create,
    legacy_system,
    migrate_schema,
    reset_to_leaf,
)

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = ("plants", "0028_plant_code_run")
TARGET = ("plants", "0029_plant_regime")
NEW_TABLES = (
    "plants_plantregime",
    "plants_plantregimerow",
    "plants_plantconsumptionsite",
    "plants_plantregimeevidence",
    "plants_marketparticipant",
    "plants_balancegroupmembership",
)
NEW_CONSTRAINTS = (
    "plantregimerow_regime_plant_fk",
    "plantconsumptionsite_row_plant_fk",
    "balancegroupmembership_participant_tenant_fk",
)
NEW_TRIGGERS = (
    "plantregime_immutable",
    "plantregimerow_immutable",
    "plantconsumptionsite_immutable",
    "plantconsumptionsite_unlicensed_guard",
    "plantregimeevidence_immutable",
    "balancegroupmembership_identity_guard",
)


def _mgr(apps: Apps, app: str, model: str) -> Any:
    return cast("Any", apps.get_model(app, model))._default_manager


def _existing_tables() -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT tablename FROM pg_tables "
            "WHERE schemaname = current_schema() AND tablename = ANY(%s)",
            [list(NEW_TABLES)],
        )
        return {row[0] for row in cursor.fetchall()}


def _existing_constraints() -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT c.conname
            FROM pg_constraint c
            JOIN pg_namespace ns ON ns.oid = c.connamespace
            WHERE ns.nspname = current_schema() AND c.conname = ANY(%s)
            """,
            [list(NEW_CONSTRAINTS)],
        )
        return {row[0] for row in cursor.fetchall()}


def _existing_triggers() -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT tgname
            FROM pg_trigger t
            JOIN pg_class c ON c.oid = t.tgrelid
            JOIN pg_namespace ns ON ns.oid = c.relnamespace
            WHERE ns.nspname = current_schema() AND NOT t.tgisinternal AND tgname = ANY(%s)
            """,
            [list(NEW_TRIGGERS)],
        )
        return {row[0] for row in cursor.fetchall()}


def test_regime_migration_invents_no_rows_and_reverses_cleanly() -> None:
    apps = migrate_schema(PREVIOUS)
    try:
        system = legacy_system(apps)
        approved_plant = _mgr(apps, "plants", "Plant").create(
            region_id=system.region.pk,
            name="Approved pre-migration plant",
        )
        config = _mgr(apps, "plants", "PlantConfiguration").create(
            plant_id=approved_plant.pk,
            binding_id=system.binding.pk,
            region_id=system.region.pk,
            revision=1,
            region_revision=system.region.revision,
            latitude=39.0,
            longitude=35.0,
            timezone="Europe/Istanbul",
            production_start=plant_today(),
            created_by_id=system.member.pk,
        )
        approved_plant.current_configuration_id = config.pk
        approved_plant.save(update_fields=("current_configuration",))
        _mgr(apps, "regions", "Region").filter(pk=system.region.pk).update(
            status="approved",
            approved_revision=system.region.revision,
            approved_binding_id=system.binding.pk,
            approved_at=NOW,
        )

        pending_region = historical_create(
            apps,
            Region,
            tenant_id=system.tenant.pk,
            name="Pending pre-migration plant",
            latitude=40.0,
            longitude=30.0,
            timezone="Europe/Istanbul",
        )
        pending_plant = _mgr(apps, "plants", "Plant").create(
            region_id=pending_region.pk,
            name="Pending pre-migration plant",
        )
        _mgr(apps, "plants", "PlantSubmission").create(
            plant_id=pending_plant.pk,
            production_start=plant_today(),
            submitted_by_id=system.member.pk,
        )

        # Forward migration adds no rows and keeps existing statuses and approvals unchanged.
        forward = migrate_schema(TARGET)
        assert _existing_tables() == set(NEW_TABLES)
        assert _existing_constraints() == set(NEW_CONSTRAINTS)
        assert _existing_triggers() == set(NEW_TRIGGERS)
        for model_name in (
            "PlantRegime",
            "PlantRegimeRow",
            "PlantConsumptionSite",
            "PlantRegimeEvidence",
            "MarketParticipant",
            "BalanceGroupMembership",
        ):
            assert _mgr(forward, "plants", model_name).count() == 0

        assert _mgr(forward, "regions", "Region").get(pk=system.region.pk).status == "approved"
        assert _mgr(forward, "regions", "Region").get(pk=pending_region.pk).status == "pending"
        assert (
            _mgr(forward, "plants", "Plant").get(pk=approved_plant.pk).current_configuration_id
            == config.pk
        )

        # Populate all 6 tables before reversing.
        regime = _mgr(forward, "plants", "PlantRegime").create(
            plant_id=pending_plant.pk,
            revision=1,
            recorded_at=timezone.now(),
            actor_id=system.member.pk,
            origin="workspace",
        )
        row = _mgr(forward, "plants", "PlantRegimeRow").create(
            regime_id=regime.pk,
            plant_id=pending_plant.pk,
            entry=1,
            first_day=date(2026, 1, 1),
            licence_kind="unlicensed",
            seller="incumbent_supplier",
            grid_level="distribution",
            feeds_consumer_at_connection_point=True,
            field_sources={
                "licence_kind": "declared",
                "seller": "declared",
                "grid_level": "assumed",
                "feeds_consumer_at_connection_point": "declared",
            },
        )
        _mgr(forward, "plants", "PlantConsumptionSite").create(
            regime_row_id=row.pk,
            plant_id=pending_plant.pk,
            position=1,
            name="Factory",
            field_sources={"name": "declared"},
        )
        _mgr(forward, "plants", "PlantRegimeEvidence").create(
            plant_id=pending_plant.pk,
            kind="epdk_licence",
            reference="REF-1",
            note="",
            checked_by_id=system.admin.pk,
            checked_at=timezone.now(),
        )
        participant = _mgr(forward, "plants", "MarketParticipant").create(
            tenant_id=system.tenant.pk,
            organization_id=100,
            name="Workspace Co",
            revision=1,
            field_sources={"organization_id": "declared", "name": "declared"},
            updated_by_id=system.member.pk,
        )
        _mgr(forward, "plants", "BalanceGroupMembership").create(
            participant_id=participant.pk,
            tenant_id=system.tenant.pk,
            starts_on=date(2026, 1, 1),
            ends_before=date(2026, 6, 1),
            group_name="DSG",
            damping_pct=Decimal("4.9000"),
            field_sources={
                "starts_on": "declared",
                "ends_before": "declared",
                "group_name": "declared",
                "damping_pct": "declared",
            },
            recorded_by_id=system.member.pk,
        )

        # Reverse migration drops all six tables, composite FKs and triggers cleanly.
        migrate_schema(PREVIOUS)
        assert _existing_tables() == set()
        assert _existing_constraints() == set()
        assert _existing_triggers() == set()

        # Re-apply forward cleanly.
        reapplied = migrate_schema(TARGET)
        assert _existing_tables() == set(NEW_TABLES)
        assert _mgr(reapplied, "plants", "PlantRegime").count() == 0
    finally:
        reset_to_leaf()

from datetime import date
from typing import Any

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder

from pyracast.accounts.management.commands.migrate import ask_pending_preconditions
from pyracast.plants.models import PlantRegimeRow
from tests.support.domain import NOW
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)

BEFORE = [
    ("contenttypes", "0002_remove_content_type_name"),
    ("plants", "0048_drop_calibration"),
]
AFTER = [("plants", "0049_drop_unread_licence_fields")]
KEPT = {
    "entry": 1,
    "first_day": date(2026, 1, 1),
    "licence_kind": "licensed",
    "licence_power_mwe": 120.0,
    "connection_power_mw": 110.0,
    "seller": "other",
    "seller_other": "Sister company",
    "scheme": "yekdem",
    "scheme_ends_on": date(2034, 12, 31),
    "grid_level": "transmission",
    "field_sources": {"licence_kind": "declared", "seller": "declared"},
}


def test_the_unread_fields_go_only_while_they_are_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()
    try:
        MigrationExecutor(connection).migrate(BEFORE)
        old = MigrationExecutor(connection).loader.project_state(BEFORE).apps

        def add(label: str, **values: Any) -> Any:
            return old.get_model(label)._default_manager.create(**values)

        regime = add(
            "plants.PlantRegime",
            plant_id=plant.pk,
            revision=1,
            recorded_at=NOW,
            actor_id=system.member.pk,
            origin="workspace",
        )
        row = add(
            "plants.PlantRegimeRow",
            regime=regime,
            plant_id=plant.pk,
            has_scheme_addition=False,
            **KEPT,
        )
        company = add(
            "plants.MarketParticipant",
            tenant_id=system.tenant.pk,
            name="Solar Company",
            field_sources={"name": "declared"},
            updated_by_id=system.member.pk,
        )
        old.get_model("contenttypes.ContentType").objects.get_or_create(
            app_label="plants", model="marketparticipant"
        )

        refused = r"lost: has_scheme_addition, MarketParticipant$"
        # A release asks for the plan while the site still serves.
        with pytest.raises(RuntimeError, match=refused):
            call_command("migrate", plan=True, verbosity=0)
        with pytest.raises(RuntimeError, match=refused):
            MigrationExecutor(connection).migrate(AFTER)
        # On an older database an earlier migration may still change these rows.
        ledger = MigrationRecorder(connection)
        ledger.record_unapplied(*BEFORE[1])
        ask_pending_preconditions(connection)
        ledger.record_applied(*BEFORE[1])

        assert old.get_model("plants.PlantRegimeRow").objects.get().has_scheme_addition is False
        company.delete()
        # Recorded rows never change, so the empty one replaces it.
        row.delete()
        add("plants.PlantRegimeRow", regime=regime, plant_id=plant.pk, **KEPT)
        call_command("migrate", plan=True, verbosity=0)
        MigrationExecutor(connection).migrate(AFTER)
    finally:
        MigrationExecutor(connection).migrate(leaves)

    kept = PlantRegimeRow.objects.get()
    assert {name: getattr(kept, name) for name in KEPT} == KEPT
    tables = set(connection.introspection.table_names())
    assert not tables & {
        "plants_balancegroupmembership",
        "plants_marketparticipant",
        "plants_plantconsumptionsite",
    }
    with connection.cursor() as cursor:
        cursor.execute("SELECT model FROM django_content_type WHERE app_label = 'plants'")
        assert not {model for (model,) in cursor.fetchall()} & {
            "balancegroupmembership",
            "marketparticipant",
            "plantconsumptionsite",
        }

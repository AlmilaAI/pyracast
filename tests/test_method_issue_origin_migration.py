from datetime import date, timedelta

import pytest
from django.apps.registry import Apps

from pyracast.plants.models import MethodIssue, PlantCapacity
from tests.support.domain import NOW
from tests.support.migrations import (
    checks,
    forward,
    legacy_system,
    migrate_schema,
    row_values,
)
from tests.support.series_reads import METHOD, local_day

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = ("plants", "0012_published_series")


def _plant_facts(apps: Apps) -> tuple[int, int, int]:
    system = legacy_system(apps)
    plants = apps.get_model("plants", "Plant")._default_manager
    configurations = apps.get_model("plants", "PlantConfiguration")._default_manager
    facts_model = apps.get_model("plants", "PlantMethodFacts")._default_manager
    plant = plants.create(region_id=system.region.pk, name="Dated plant")
    configuration = configurations.create(
        **{
            "plant_id": plant.pk,
            "mounting_type": "tracking",
            "binding_id": system.binding.pk,
            "region_id": system.region.pk,
            "created_by_id": system.member.pk,
            "revision": 1,
            "dc_capacity_mw": 130,
            "export_limit_mw": 100,
        }
    )
    configurations.filter(pk=configuration.pk).update(created_at=NOW)
    plant.current_configuration_id = configuration.pk
    plant.save(update_fields=("current_configuration",))
    facts = facts_model.create(
        **{
            "plant_id": plant.pk,
            "revision": 1,
            "altitude_m": 1000,
            "history_from": date(2025, 11, 1),
            "recorded_at": NOW,
            "actor_id": system.admin.pk,
            "reason": "Record plant history",
            "facts": [{"first_day": "2025-11-01", "dc_mw": 130, "export_limit_mw": 100}],
        }
    )
    return plant.pk, configuration.pk, facts.pk


def test_the_upgrade_preserves_existing_issued_and_failed_rows_as_live() -> None:
    apps = migrate_schema(PREVIOUS)
    try:
        plant_id, configuration_id, facts_id = _plant_facts(apps)
        issues = apps.get_model("plants", "MethodIssue")._default_manager
        common = {
            "plant_id": plant_id,
            "facts_id": facts_id,
            "configuration_id": configuration_id,
            "version": METHOD,
            "slot_at": NOW,
            "cutoff_at": NOW + timedelta(days=1),
            "issued_at": NOW,
            "mode": "paid",
            "inputs": {"digest": "stored"},
            "diagnostics": {"members": ["gfs", "icon_global"]},
        }
        issued = issues.create(
            **common,
            target_date=local_day(1),
            status="issued",
            payloads={"60": {"energy_mwh": 24}},
            steps=[],
            outage_scenarios={},
        )
        failed = issues.create(**common, target_date=local_day(2), status="too_few_members")
        before = {issue.pk: row_values(issues.filter(pk=issue.pk)) for issue in (issued, failed)}
    finally:
        forward()

    for pk, original in before.items():
        after = row_values(MethodIssue.objects.filter(pk=pk))
        assert "origin" in after
        assert after.pop("origin") == "live"
        assert after.pop("reference_at") == original["slot_at"]
        assert after.pop("stages") is None
        assert PlantCapacity.objects.filter(
            pk=after.pop("capacity_id"), plant_id=after["plant_id"], revision=1
        ).exists()
        assert after == original
    assert {"methodissue_origin_chk", "methodissue_retrospective_chk"} <= checks(
        "plants_methodissue"
    )


def test_the_upgrade_backfills_the_reference_and_keeps_issue_rows_immutable() -> None:
    from django.db import IntegrityError, transaction

    previous = ("plants", "0013_method_issue_origin")
    apps = migrate_schema(previous)
    try:
        plant_id, configuration_id, facts_id = _plant_facts(apps)
        old = apps.get_model("plants", "MethodIssue")._default_manager.create(
            plant_id=plant_id,
            facts_id=facts_id,
            configuration_id=configuration_id,
            version=METHOD,
            slot_at=NOW,
            target_date=local_day(1),
            cutoff_at=NOW + timedelta(days=1),
            issued_at=NOW,
            mode="paid",
            inputs={"digest": "stored"},
            status="too_few_members",
        )
    finally:
        forward()
    row = MethodIssue.objects.filter(pk=old.pk)
    assert row.values_list("reference_at", flat=True).get() == NOW
    with pytest.raises(IntegrityError, match="immutable"), transaction.atomic():
        row.update(status="method_error")
    assert row.values_list("status", flat=True).get() == "too_few_members"
    assert "methodissue_reference_chk" in checks("plants_methodissue")

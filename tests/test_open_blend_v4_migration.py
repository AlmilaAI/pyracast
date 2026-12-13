from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

import pytest
from django.apps.registry import Apps
from django.db import IntegrityError, transaction

from tests.support.domain import NOW
from tests.support.migrations import (
    forward,
    leaf_nodes,
    legacy_system,
    migrate,
    migrate_schema,
    reset_to_leaf,
)

pytestmark = pytest.mark.django_db(transaction=True)

PLANTS_PREV = ("plants", "0030_plant_regime")
SLOT = datetime(2026, 12, 13, 5, 40, tzinfo=UTC)
TARGET_DAY = date(2026, 12, 14)


def _model(apps: Apps, app_label: str, model_name: str) -> Any:
    return cast("Any", apps.get_model(app_label, model_name))._default_manager


def _seed_plant(apps: Apps) -> tuple[Any, Any, Any, Any, Any]:
    system = legacy_system(apps)
    plant = _model(apps, "plants", "Plant").create(region_id=system.region.pk, name="Roof plant")
    configuration = _model(apps, "plants", "PlantConfiguration").create(
        plant_id=plant.pk,
        region_id=system.region.pk,
        binding_id=system.binding.pk,
        revision=1,
        region_revision=system.region.revision,
        latitude=system.region.latitude,
        longitude=system.region.longitude,
        timezone=system.region.timezone,
        production_start=date(2025, 11, 1),
        eic="",
        measurement_basis="net_export",
        created_by_id=system.member.pk,
    )
    plant.current_configuration_id = configuration.pk
    plant.save(update_fields=("current_configuration",))
    capacity = _model(apps, "plants", "PlantCapacity").create(
        plant_id=plant.pk,
        revision=1,
        recorded_at=NOW,
        actor_id=system.admin.pk,
        origin="platform",
    )
    facts = _model(apps, "plants", "PlantMethodFacts").create(
        plant_id=plant.pk,
        revision=1,
        altitude_m=1000.0,
        latitude=system.region.latitude,
        longitude=system.region.longitude,
        history_from=date(2025, 11, 1),
        recorded_at=NOW,
        actor_id=system.admin.pk,
        reason="Recorded facts",
    )
    return system, plant, configuration, capacity, facts


def _create_issue(
    apps: Apps,
    plant_id: int,
    configuration_id: int,
    capacity_id: int,
    facts_id: int,
    *,
    version: str,
    target_date: date = TARGET_DAY,
    slot_at: datetime = SLOT,
) -> Any:
    return _model(apps, "plants", "MethodIssue").create(
        plant_id=plant_id,
        configuration_id=configuration_id,
        capacity_id=capacity_id,
        facts_id=facts_id,
        version=version,
        slot_at=slot_at,
        reference_at=slot_at,
        target_date=target_date,
        cutoff_at=slot_at + timedelta(days=1),
        issued_at=slot_at,
        mode="paid",
        origin="live",
        status="issued",
        payloads={"60": {}},
        outage_scenarios={"60": None},
        steps=[{}],
        inputs={},
        diagnostics={},
    )


def _constraint_name(error: IntegrityError) -> str | None:
    return cast(
        str | None, getattr(getattr(error.__cause__, "diag", None), "constraint_name", None)
    )


def test_open_blend_v4_migration_constraints_and_reverse_guard() -> None:
    try:
        migrate(PLANTS_PREV)
        apps = migrate_schema(*leaf_nodes())

        system, plant, configuration, capacity, facts = _seed_plant(apps)

        v2_issue = _create_issue(
            apps,
            plant.pk,
            configuration.pk,
            capacity.pk,
            facts.pk,
            version="open-blend-v2",
            target_date=TARGET_DAY,
        )
        v3_issue = _create_issue(
            apps,
            plant.pk,
            configuration.pk,
            capacity.pk,
            facts.pk,
            version="open-blend-v3",
            target_date=TARGET_DAY + timedelta(days=1),
        )
        v4_issue = _create_issue(
            apps,
            plant.pk,
            configuration.pk,
            capacity.pk,
            facts.pk,
            version="open-blend-v4",
            target_date=TARGET_DAY + timedelta(days=2),
        )
        published_v4 = _model(apps, "plants", "PublishedSeries").create(
            plant_id=plant.pk,
            series="open-blend-v4",
            first_day=TARGET_DAY,
            recorded_at=NOW,
            actor_id=system.admin.pk,
            reason="Publish v4",
        )

        with pytest.raises(IntegrityError) as bad_version, transaction.atomic():
            _create_issue(
                apps,
                plant.pk,
                configuration.pk,
                capacity.pk,
                facts.pk,
                version="open-blend-v9",
                target_date=TARGET_DAY + timedelta(days=3),
            )
        assert _constraint_name(bad_version.value) == "methodissue_version_chk"

        with pytest.raises(IntegrityError) as bad_series, transaction.atomic():
            _model(apps, "plants", "PublishedSeries").create(
                plant_id=plant.pk,
                series="open-blend-v9",
                first_day=TARGET_DAY,
                recorded_at=NOW,
                actor_id=system.admin.pk,
                reason="Invalid series",
            )
        assert _constraint_name(bad_series.value) == "publishedseries_series_chk"

        with pytest.raises(IntegrityError) as duplicate_slot, transaction.atomic():
            _create_issue(
                apps,
                plant.pk,
                configuration.pk,
                capacity.pk,
                facts.pk,
                version="open-blend-v4",
                target_date=TARGET_DAY,
            )
        assert _constraint_name(duplicate_slot.value) == "methodissue_slot_day_uniq"

        published_v4.delete()
        with pytest.raises(RuntimeError, match="open-blend-v4"):
            migrate(PLANTS_PREV)
        v4_issue.delete()

        published_again = _model(apps, "plants", "PublishedSeries").create(
            plant_id=plant.pk,
            series="open-blend-v4",
            first_day=TARGET_DAY,
            recorded_at=NOW,
            actor_id=system.admin.pk,
            reason="Publish v4",
        )
        with pytest.raises(RuntimeError, match="open-blend-v4"):
            migrate(PLANTS_PREV)
        published_again.delete()

        assert v2_issue.pk is not None
        assert v3_issue.pk is not None
        migrate(PLANTS_PREV)
        forward()
    finally:
        reset_to_leaf()

from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

import pytest
from django.apps.registry import Apps
from django.db import IntegrityError, transaction

from tests.support.domain import NOW
from tests.support.migrations import (
    forward,
    legacy_system,
    migrate,
    migrate_schema,
    reset_to_leaf,
)

pytestmark = pytest.mark.django_db(transaction=True)

PLANTS_PREV = ("plants", "0027_capacity_layout")
METHOD_PREV = ("method_forecasts", "0008_unsupported_layout_reasons")
PLANTS_TARGET = ("plants", "0028_open_blend_v3_and_layout_refusals")
METHOD_TARGET = ("method_forecasts", "0009_layout_refusal_reasons")

SLOT = datetime(2026, 12, 3, 5, 40, tzinfo=UTC)
TARGET_DAY = date(2026, 12, 4)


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
    status: str,
    target_date: date = TARGET_DAY,
    slot_at: datetime = SLOT,
) -> Any:
    is_issued = status == "issued"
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
        status=status,
        payloads={"60": {}} if is_issued else None,
        outage_scenarios={"60": None} if is_issued else None,
        steps=[{}] if is_issued else None,
        inputs={},
        diagnostics={},
    )


def test_v3_and_refusal_migrations_apply_and_reverse_cleanly() -> None:
    try:
        migrate(PLANTS_PREV, METHOD_PREV)
        apps = migrate_schema(PLANTS_TARGET, METHOD_TARGET)

        system, plant, configuration, capacity, facts = _seed_plant(apps)

        v2_issue = _create_issue(
            apps,
            plant.pk,
            configuration.pk,
            capacity.pk,
            facts.pk,
            version="open-blend-v2",
            status="issued",
            target_date=TARGET_DAY,
        )
        v3_issue = _create_issue(
            apps,
            plant.pk,
            configuration.pk,
            capacity.pk,
            facts.pk,
            version="open-blend-v3",
            status="issued",
            target_date=TARGET_DAY + timedelta(days=1),
        )
        dir_issue = _create_issue(
            apps,
            plant.pk,
            configuration.pk,
            capacity.pk,
            facts.pk,
            version="open-blend-v3",
            status="undeclared_array_direction",
            target_date=TARGET_DAY + timedelta(days=2),
        )
        ac_issue = _create_issue(
            apps,
            plant.pk,
            configuration.pk,
            capacity.pk,
            facts.pk,
            version="open-blend-v3",
            status="missing_inverter_capacity",
            target_date=TARGET_DAY + timedelta(days=3),
        )
        published = _model(apps, "plants", "PublishedSeries").create(
            plant_id=plant.pk,
            series="open-blend-v3",
            first_day=TARGET_DAY,
            recorded_at=NOW,
            actor_id=system.admin.pk,
            reason="Publish v3",
        )
        retro_request = _model(apps, "method_forecasts", "RetrospectiveRequest").create(
            plant_id=plant.pk,
            capacity_id=capacity.pk,
            facts_id=facts.pk,
            actor_id=system.admin.pk,
            first_day=date(2026, 11, 20),
            last_day=date(2026, 11, 21),
            times=["08:40"],
            created_at=NOW,
            status="finished",
            finished_at=NOW,
        )
        unit_dir = _model(apps, "method_forecasts", "RetrospectiveUnit").create(
            request_id=retro_request.pk,
            target_date=date(2026, 11, 20),
            slot_at=SLOT - timedelta(days=14),
            status="done",
            outcome="not_computed",
            reason="undeclared_array_direction",
            available_at=NOW,
            finished_at=NOW,
        )
        unit_ac = _model(apps, "method_forecasts", "RetrospectiveUnit").create(
            request_id=retro_request.pk,
            target_date=date(2026, 11, 21),
            slot_at=SLOT - timedelta(days=13),
            status="done",
            outcome="not_computed",
            reason="missing_inverter_capacity",
            available_at=NOW,
            finished_at=NOW,
        )

        # PostgreSQL forbids a second version for the same (plant, slot_at, target_date).
        with pytest.raises(IntegrityError) as error, transaction.atomic():
            _create_issue(
                apps,
                plant.pk,
                configuration.pk,
                capacity.pk,
                facts.pk,
                version="open-blend-v3",
                status="issued",
                target_date=TARGET_DAY,
            )
        assert (
            getattr(getattr(error.value.__cause__, "diag", None), "constraint_name", None)
            == "methodissue_slot_day_uniq"
        )

        # Remove new-version and new-status rows; reverse cleanly to predecessor, then forward.
        unit_dir.delete()
        unit_ac.delete()
        published.delete()
        v3_issue.delete()
        dir_issue.delete()
        ac_issue.delete()
        assert v2_issue.pk is not None

        migrate(METHOD_PREV)
        migrate(PLANTS_PREV)
        forward()
    finally:
        reset_to_leaf()


def test_v3_and_refusal_migrations_refuse_reverse_when_new_rows_exist() -> None:
    plants_guard = (
        "Cannot reverse plants/0028 while open-blend-v3 or new layout-refusal rows exist "
        "in MethodIssue or PublishedSeries."
    )
    method_guard = (
        "Cannot reverse method_forecasts/0009 while undeclared_array_direction or "
        "missing_inverter_capacity rows exist in RetrospectiveUnit."
    )
    try:
        migrate(PLANTS_PREV, METHOD_PREV)
        apps = migrate_schema(PLANTS_TARGET, METHOD_TARGET)
        system, plant, configuration, capacity, facts = _seed_plant(apps)

        # 1 & 2. New RetrospectiveUnit reasons block method_forecasts/0009 reverse.
        retro_request = _model(apps, "method_forecasts", "RetrospectiveRequest").create(
            plant_id=plant.pk,
            capacity_id=capacity.pk,
            facts_id=facts.pk,
            actor_id=system.admin.pk,
            first_day=date(2026, 11, 20),
            last_day=date(2026, 11, 21),
            times=["08:40"],
            created_at=NOW,
            status="finished",
            finished_at=NOW,
        )
        for offset, reason in enumerate(
            ("undeclared_array_direction", "missing_inverter_capacity")
        ):
            unit = _model(apps, "method_forecasts", "RetrospectiveUnit").create(
                request_id=retro_request.pk,
                target_date=date(2026, 11, 20) + timedelta(days=offset),
                slot_at=SLOT - timedelta(days=14 - offset),
                status="done",
                outcome="not_computed",
                reason=reason,
                available_at=NOW,
                finished_at=NOW,
            )
            with pytest.raises(RuntimeError, match=method_guard):
                migrate(METHOD_PREV)
            unit.delete()

        # Reverse method_forecasts/0009 once blocking rows are gone, then test plants/0028.
        migrate(METHOD_PREV)

        # 3. MethodIssue(version="open-blend-v3") blocks plants/0028 reverse.
        row = _create_issue(
            apps,
            plant.pk,
            configuration.pk,
            capacity.pk,
            facts.pk,
            version="open-blend-v3",
            status="issued",
        )
        with pytest.raises(RuntimeError, match=plants_guard):
            migrate(PLANTS_PREV)
        row.delete()

        # 4. PublishedSeries(series="open-blend-v3") blocks plants/0028 reverse.
        published = _model(apps, "plants", "PublishedSeries").create(
            plant_id=plant.pk,
            series="open-blend-v3",
            first_day=TARGET_DAY,
            recorded_at=NOW,
            actor_id=system.admin.pk,
            reason="Publish v3",
        )
        with pytest.raises(RuntimeError, match=plants_guard):
            migrate(PLANTS_PREV)
        published.delete()

        # 5 & 6. New MethodIssue statuses block plants/0028 reverse.
        for status in ("undeclared_array_direction", "missing_inverter_capacity"):
            refused = _create_issue(
                apps,
                plant.pk,
                configuration.pk,
                capacity.pk,
                facts.pk,
                version="open-blend-v2",
                status=status,
            )
            with pytest.raises(RuntimeError, match=plants_guard):
                migrate(PLANTS_PREV)
            refused.delete()
    finally:
        reset_to_leaf()

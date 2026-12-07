import json
from datetime import UTC, date, datetime, timedelta
from typing import Any, cast

import pytest
from django.apps.registry import Apps
from django.db import connection
from django.utils import timezone

from pyracast.regions.models import Region
from tests.support.domain import System
from tests.support.migrations import (
    historical_create,
    legacy_system,
    migrate,
    migrate_schema,
    reset_to_leaf,
)
from tests.support.plant_capacity import FIRST, FUTURE, HISTORY, MORNING, SECOND

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = ("plants", "0016_configuration_location")
CAPACITY = ("plants", "0017_plant_capacity")
TARGET = ("plants", "0018_capacity_only_in_list")


def historical(apps: Apps, app: str, name: str) -> Any:
    return cast("Any", apps.get_model(app, name))._default_manager


def configured_plant(apps: Apps) -> tuple[System, Any]:
    system = legacy_system(apps)
    plant = apps.get_model("plants", "Plant")._default_manager.create(
        region_id=system.region.pk,
        name="Tracking plant",
    )
    configuration = historical(apps, "plants", "PlantConfiguration").create(
        plant_id=plant.pk,
        binding_id=system.binding.pk,
        region_id=system.region.pk,
        revision=1,
        region_revision=system.region.revision,
        latitude=39,
        longitude=35,
        timezone="Europe/Istanbul",
        mounting_type="tracking",
        dc_capacity_mw=130.48,
        export_limit_mw=100,
        created_by_id=system.member.pk,
    )
    plant.current_configuration_id = configuration.pk
    plant.save(update_fields=("current_configuration",))
    return system, plant


def facts_revision(
    apps: Apps,
    system: System,
    plant_id: int,
    revision: int,
    periods: list[dict[str, Any]],
) -> Any:
    return historical(apps, "plants", "PlantMethodFacts").create(
        plant_id=plant_id,
        revision=revision,
        recorded_at=MORNING - timedelta(days=5 - revision),
        altitude_m=1000,
        history_from=HISTORY,
        actor_id=system.admin.pk,
        reason="Site history",
        facts=[
            {
                "first_day": row["first_day"],
                "dc_mw": row["dc_capacity_mw"],
                "export_limit_mw": row["export_limit_mw"],
            }
            for row in periods
        ],
    )


def declare_pending(apps: Apps, system: System, *, export: float | None) -> int:
    region = historical_create(
        apps,
        Region,
        tenant_id=system.tenant.pk,
        name="Pending plant",
        latitude=41,
        longitude=28,
        timezone="Europe/Istanbul",
    )
    plant = apps.get_model("plants", "Plant")._default_manager.create(
        region_id=region.pk,
        name=region.name,
    )
    historical(apps, "plants", "PlantSubmission").create(
        plant_id=plant.pk,
        mounting_type="fixed",
        submitted_by_id=system.member.pk,
        dc_capacity_mw=50,
        export_limit_mw=export,
    )
    return plant.pk


def test_upgrade_copies_each_dated_list_and_links_existing_issues_and_declarations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    apps = migrate_schema(PREVIOUS)
    try:
        system, plant = configured_plant(apps)
        revisions = [
            facts_revision(apps, system, plant.pk, number, periods)
            for number, periods in enumerate(
                (
                    [FIRST, SECOND],
                    [FIRST, SECOND, FUTURE],
                    [FIRST, SECOND | {"dc_capacity_mw": 130.5}],
                ),
                start=1,
            )
        ]
        latest = revisions[-1]
        historical(apps, "plants", "PlantConfiguration").filter(
            pk=plant.current_configuration_id
        ).update(dc_capacity_mw=130.5)
        slot = MORNING - timedelta(days=15)
        issue = apps.get_model("plants", "MethodIssue")._default_manager.create(
            plant_id=plant.pk,
            configuration_id=plant.current_configuration_id,
            facts_id=revisions[1].pk,
            version="open-blend-v2",
            slot_at=slot,
            reference_at=slot,
            target_date=date(2026, 11, 26),
            cutoff_at=slot + timedelta(days=1),
            issued_at=slot,
            mode="paid",
            status="issued",
            payloads={},
            outage_scenarios={},
            steps=[],
        )
        request = apps.get_model(
            "method_forecasts", "RetrospectiveRequest"
        )._default_manager.create(
            plant_id=plant.pk,
            facts_id=latest.pk,
            actor_id=system.admin.pk,
            first_day=date(2026, 11, 24),
            last_day=date(2026, 11, 24),
            times=["08:40"],
            created_at=MORNING,
        )
        incident = apps.get_model("incidents", "PlantIncident")._default_manager.create(
            plant_id=plant.pk,
            declared_configuration_id=plant.current_configuration_id,
            kind="panels",
            title="Unavailable panels",
            notes="",
            starts_at=MORNING - timedelta(days=2),
            available_dc_mw=60,
            created_by_id=system.member.pk,
            updated_by_id=system.member.pk,
        )
        apps.get_model("incidents", "IncidentRevision")._default_manager.create(
            incident_id=incident.pk,
            revision=1,
            actor_id=system.member.pk,
            snapshot={"declared_configuration_id": plant.current_configuration_id},
        )
        declared_at = datetime(2026, 12, 9, 22, tzinfo=UTC)
        monkeypatch.setattr(timezone, "now", lambda: declared_at)
        pending_id = declare_pending(apps, system, export=40)
        migrate(TARGET)

        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT capacity.revision, capacity.recorded_at, capacity.actor_id, capacity.origin,
                       row.entry, row.first_day, row.export_limit_mw, row.dc_capacity_mw
                  FROM plants_plantcapacity capacity
                  JOIN plants_plantcapacityrow row ON row.capacity_id = capacity.id
                 WHERE capacity.plant_id = %s
                 ORDER BY capacity.revision, row.first_day
                """,
                [plant.pk],
            )
            assert cursor.fetchall() == [
                (
                    facts.revision,
                    facts.recorded_at,
                    facts.actor_id,
                    "system",
                    entry,
                    date.fromisoformat(row["first_day"]),
                    row["export_limit_mw"],
                    row["dc_mw"],
                )
                for facts in revisions
                for entry, row in enumerate(facts.facts, start=1)
            ]
            cursor.execute(
                """
                SELECT issue_capacity.revision, request_capacity.revision
                  FROM plants_methodissue issue
                  JOIN plants_plantcapacity issue_capacity ON issue_capacity.id = issue.capacity_id
                  CROSS JOIN method_forecasts_retrospectiverequest request
                  JOIN plants_plantcapacity request_capacity
                    ON request_capacity.id = request.capacity_id
                 WHERE issue.id = %s AND request.id = %s
                """,
                [issue.pk, request.pk],
            )
            assert cursor.fetchone() == (2, 3)
            cursor.execute(
                """
                SELECT incident.declared_dc_mw,
                       (revision.snapshot->>'declared_dc_mw')::double precision,
                       jsonb_typeof(revision.snapshot->'declared_dc_mw')
                  FROM incidents_plantincident incident
                  JOIN incidents_incidentrevision revision ON revision.incident_id = incident.id
                 WHERE incident.id = %s
                """,
                [incident.pk],
            )
            assert cursor.fetchone() == (130.5, 130.5, "number")
            cursor.execute(
                """
                SELECT capacity.revision, capacity.recorded_at, capacity.origin, row.entry,
                       row.first_day, row.export_limit_mw, row.dc_capacity_mw
                  FROM plants_plantcapacity capacity
                  JOIN plants_plantcapacityrow row ON row.capacity_id = capacity.id
                 WHERE capacity.plant_id = %s
                """,
                [pending_id],
            )
            assert cursor.fetchall() == [(1, declared_at, "system", 1, date(2026, 12, 10), 40, 50)]
    finally:
        reset_to_leaf()


EARLIER = {"first_day": "2025-06-02", "export_limit_mw": 40.5, "dc_capacity_mw": 52.25}
IN_FORCE = {"first_day": "2026-04-14", "export_limit_mw": 45.5, "dc_capacity_mw": 58.75}


@pytest.mark.parametrize(
    ("export", "panels", "reported"),
    [
        pytest.param(44.5, 57.25, True, id="both-fields"),
        pytest.param(None, 57.25, True, id="no-limit"),
        pytest.param(45.5, 58.75, False, id="equal"),
    ],
)
def test_upgrade_keeps_the_dated_list_and_reports_a_configuration_that_differs(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    export: float | None,
    panels: float,
    reported: bool,
) -> None:
    apps = migrate_schema(PREVIOUS)
    try:
        system, plant = configured_plant(apps)
        historical(apps, "plants", "PlantConfiguration").filter(
            pk=plant.current_configuration_id
        ).update(export_limit_mw=export, dc_capacity_mw=panels)
        revisions = [
            facts_revision(apps, system, plant.pk, 1, [EARLIER]),
            facts_revision(apps, system, plant.pk, 2, [EARLIER, IN_FORCE]),
        ]
        slot = MORNING - timedelta(days=3)
        issued = {
            "payloads": {
                "60": {
                    "limit_mw": 45.5,
                    "configuration": {"dc_capacity_mw": panels, "export_limit_mw": export},
                }
            },
            "steps": [{"start": slot.isoformat(), "power_mw": 12.5}],
            "outage_scenarios": {"60": {"status": "estimated"}},
        }
        issue = apps.get_model("plants", "MethodIssue")._default_manager.create(
            plant_id=plant.pk,
            configuration_id=plant.current_configuration_id,
            facts_id=revisions[1].pk,
            version="open-blend-v2",
            slot_at=slot,
            reference_at=slot,
            target_date=date(2026, 12, 8),
            cutoff_at=slot + timedelta(days=1),
            issued_at=slot,
            mode="paid",
            status="issued",
            **issued,
        )
        incident = apps.get_model("incidents", "PlantIncident")._default_manager.create(
            plant_id=plant.pk,
            declared_configuration_id=plant.current_configuration_id,
            kind="panels",
            title="Unavailable panels",
            notes="",
            starts_at=MORNING - timedelta(days=2),
            available_dc_mw=20,
            created_by_id=system.member.pk,
            updated_by_id=system.member.pk,
        )
        monkeypatch.setattr(timezone, "now", lambda: MORNING)
        capsys.readouterr()
        migrate(TARGET)

        report = (
            f"plants: plant {plant.pk}: configuration {export} MW / {panels} MWp, "
            f"capacity in force 45.5 MW / 58.75 MWp"
        )
        output = capsys.readouterr().out
        assert output.count(f"plant {plant.pk}:") == (1 if reported else 0)
        assert (report in output) is reported
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT capacity.revision, capacity.recorded_at, capacity.actor_id, capacity.origin,
                       row.entry, row.first_day, row.export_limit_mw, row.dc_capacity_mw
                  FROM plants_plantcapacity capacity
                  JOIN plants_plantcapacityrow row ON row.capacity_id = capacity.id
                 WHERE capacity.plant_id = %s
                 ORDER BY capacity.revision, row.first_day
                """,
                [plant.pk],
            )
            assert cursor.fetchall() == [
                (
                    facts.revision,
                    facts.recorded_at,
                    facts.actor_id,
                    "system",
                    entry,
                    date.fromisoformat(row["first_day"]),
                    row["export_limit_mw"],
                    row["dc_mw"],
                )
                for facts in revisions
                for entry, row in enumerate(facts.facts, start=1)
            ]
            cursor.execute(
                """
                SELECT issue.payloads, issue.steps, issue.outage_scenarios, capacity.revision
                  FROM plants_methodissue issue
                  JOIN plants_plantcapacity capacity ON capacity.id = issue.capacity_id
                 WHERE issue.id = %s
                """,
                [issue.pk],
            )
            *frozen, pinned = cursor.fetchone()
            assert [json.loads(value) for value in frozen] == list(issued.values())
            assert pinned == 2
            cursor.execute(
                "SELECT declared_dc_mw FROM incidents_plantincident WHERE id = %s", [incident.pk]
            )
            assert cursor.fetchone() == (panels,)
    finally:
        reset_to_leaf()


@pytest.mark.parametrize(
    ("violation", "rule"),
    [
        ("no facts", "a configuration requires recorded facts"),
        ("no limit", "a submission requires both capacity values"),
        ("equal rows", "latest dated capacity list is invalid"),
        ("pending pair", "a submission awaiting approval declares other capacity values"),
        ("first approval pair", "a submission awaiting approval declares other capacity values"),
    ],
)
def test_upgrade_refuses_inconsistent_plant_data_without_changing_schema(
    monkeypatch: pytest.MonkeyPatch, violation: str, rule: str
) -> None:
    apps = migrate_schema(PREVIOUS)
    try:
        system, plant = configured_plant(apps)
        plant_id = plant.pk
        monkeypatch.setattr(timezone, "now", lambda: MORNING)
        if violation != "no facts":
            first = (
                FIRST
                | {
                    "dc_capacity_mw": SECOND["dc_capacity_mw"],
                    "export_limit_mw": SECOND["export_limit_mw"],
                }
                if violation == "equal rows"
                else FIRST
            )
            facts_revision(apps, system, plant.pk, 1, [first, SECOND])
        if violation == "no limit":
            plant_id = declare_pending(apps, system, export=None)
        if violation == "first approval pair":
            with monkeypatch.context() as declared:
                declared.setattr(timezone, "now", lambda: MORNING - timedelta(days=5))
                plant_id = declare_pending(apps, system, export=40)
            facts_revision(apps, system, plant_id, 1, [EARLIER])
        if violation == "pending pair":
            historical(apps, "plants", "PlantSubmission").create(
                plant_id=plant_id,
                mounting_type="fixed",
                base_configuration_id=plant.current_configuration_id,
                submitted_by_id=system.member.pk,
                dc_capacity_mw=131,
                export_limit_mw=100,
            )
        with pytest.raises(RuntimeError) as refusal:
            migrate(CAPACITY)
        assert str(refusal.value) == f"Capacity cutover refused:\nPlant {plant_id}: {rule}"
        with connection.cursor() as cursor:
            assert "plants_plantcapacity" not in connection.introspection.table_names(cursor)
            assert {
                column.name
                for column in connection.introspection.get_table_description(
                    cursor, "plants_plantconfiguration"
                )
            } >= {"export_limit_mw", "dc_capacity_mw"}
            assert {
                column.name
                for column in connection.introspection.get_table_description(
                    cursor, "plants_plantsubmission"
                )
            } >= {"export_limit_mw", "dc_capacity_mw"}
    finally:
        reset_to_leaf()

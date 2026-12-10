import json
from datetime import timedelta
from typing import Any

import pytest
from django.apps.registry import Apps
from django.db import IntegrityError, connection, transaction
from django.db.migrations.recorder import MigrationRecorder

from pyracast.change_requests.models import IncidentChange
from pyracast.incidents.evidence import pinned_incidents
from pyracast.incidents.models import IncidentRevision, PlantIncident
from tests.support.domain import NOW, System
from tests.support.migrations import (
    forward,
    historical_create,
    legacy_proposal,
    migrate_schema,
    table_columns,
)
from tests.support.plant_operations import make_plant

pytestmark = pytest.mark.django_db(transaction=True)

PREVIOUS = (
    ("incidents", "0008_outage_candidate_retirement"),
    ("change_requests", "0004_schema_naming_convention"),
)
HOUR = timedelta(hours=1)
COUNT_SQL = """
WITH figures AS (
  SELECT 'record' AS source, id, '' AS action, available_dc_mw AS dc,
         available_inverter_mw AS inverter, available_export_mw AS export
  FROM incidents_plantincident
  UNION ALL
  SELECT 'revision', id, '', (snapshot->>'available_dc_mw')::float8,
         (snapshot->>'available_inverter_mw')::float8, (snapshot->>'available_export_mw')::float8
  FROM incidents_incidentrevision
  UNION ALL
  SELECT 'proposal', id, action, available_dc_mw, available_inverter_mw, available_export_mw
  FROM change_requests_incidentchange
), classified AS (
  SELECT source, id, CASE
    WHEN action IN ('resolve', 'cancel') THEN
      CASE WHEN dc IS NULL AND inverter IS NULL AND export IS NULL THEN 'blank' ELSE 'outside' END
    WHEN dc IS NULL AND inverter IS NULL AND export IS NULL THEN 'unknown'
    WHEN dc = 0 THEN 'plant_stopped'
    WHEN inverter = 0 AND dc IS NULL AND (export IS NULL OR export = 0) THEN 'plant_stopped'
    ELSE 'outside' END AS mapping
  FROM figures
)
SELECT source, mapping, count(*) AS rows
FROM classified GROUP BY source, mapping ORDER BY source, mapping
"""
STOPPED = [(0, 0, 0), (0, 50, 80), (None, 0, None), (None, 0, 0)]


class Legacy:
    def __init__(self, schema: Apps, monkeypatch: pytest.MonkeyPatch) -> None:
        self.schema = schema
        self.system: System
        self.system, plant = make_plant(monkeypatch)
        self.plant_id = plant.pk
        assert plant.current_configuration_id is not None
        self.configuration_id = plant.current_configuration_id
        self.hour = 0

    def record(
        self, figures: tuple[float | None, ...], *, cancelled: bool = False, **snapshot: Any
    ) -> Any:
        dc, inverter, export = figures
        start = NOW - timedelta(days=2) + self.hour * HOUR
        self.hour += 2
        incident = historical_create(
            self.schema,
            PlantIncident,
            plant_id=self.plant_id,
            declared_configuration_id=self.configuration_id,
            declared_dc_mw=130,
            kind="inverter",
            title=f"Outage {self.hour}",
            notes="Checked",
            starts_at=start,
            ends_at=start + HOUR,
            available_dc_mw=dc,
            available_inverter_mw=inverter,
            available_export_mw=export,
            cancelled_at=NOW if cancelled else None,
            created_by_id=self.system.member.pk,
            updated_by_id=self.system.member.pk,
        )
        historical_create(
            self.schema,
            IncidentRevision,
            incident_id=incident.pk,
            revision=1,
            actor_id=self.system.member.pk,
            snapshot={
                "kind": "inverter",
                "title": incident.title,
                "notes": "Checked",
                "starts_at": start.isoformat(),
                "ends_at": (start + HOUR).isoformat(),
                "available_dc_mw": dc,
                "available_inverter_mw": inverter,
                "available_export_mw": export,
                "declared_configuration_id": self.configuration_id,
                "declared_dc_mw": 130,
                "cancelled_at": NOW.isoformat() if cancelled else None,
                **snapshot,
            },
        )
        return incident

    def proposal(
        self,
        action: str,
        figures: tuple[float | None, ...],
        target: Any = None,
        **review: object,
    ) -> Any:
        dc, inverter, export = figures
        request = legacy_proposal(
            self.schema,
            self.system,
            self.plant_id,
            self.configuration_id,
            proposer_id=self.system.member.pk,
            kind="incident",
            **review,
        )
        edit = action in ("create", "update")
        return historical_create(
            self.schema,
            IncidentChange,
            request_id=request.pk,
            action=action,
            kind="inverter" if edit else "",
            title="Proposed" if edit else "",
            starts_at=NOW - HOUR if edit else None,
            ends_at=NOW if action == "resolve" else None,
            available_dc_mw=dc,
            available_inverter_mw=inverter,
            available_export_mw=export,
            incident_id=target and target.pk,
            expected_revision=target and 1,
        )


def counted() -> list[list[object]]:
    with connection.cursor() as cursor:
        cursor.execute(COUNT_SQL)
        return [list(row) for row in cursor.fetchall()]


@pytest.mark.usefixtures("leaf")
def test_the_migration_converts_exact_figures_and_reports_the_counts_of_the_production_query(
    pyracast_logs: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy = Legacy(migrate_schema(*PREVIOUS), monkeypatch)
    stopped = [legacy.record(figures) for figures in STOPPED]
    unknown = legacy.record((None, None, None))
    cancelled = legacy.record((0, 0, 0), cancelled=True)
    pending = legacy.proposal("create", (0, None, None))
    resolution = legacy.proposal("resolve", (None, None, None), unknown)
    fields = ("pk", "starts_at", "ends_at", "title", "notes", "revision")
    historical = legacy.schema.get_model("incidents", "PlantIncident")._default_manager
    before = {pk: rest for pk, *rest in historical.values_list(*fields)}
    query = counted()
    assert query == [
        ["proposal", "blank", 1],
        ["proposal", "plant_stopped", 1],
        ["record", "plant_stopped", 5],
        ["record", "unknown", 1],
        ["revision", "plant_stopped", 5],
        ["revision", "unknown", 1],
    ]

    forward()

    [report] = [
        row.getMessage() for row in pyracast_logs.records if "outage_effects" in row.getMessage()
    ]
    reported = json.loads(report.split("counts=", 1)[1])
    assert reported == [[source, mapping, rows] for source, mapping, rows in query]
    effects = dict(PlantIncident.objects.values_list("pk", "effect"))
    assert effects == {
        **{row.pk: "plant_stopped" for row in (*stopped, cancelled)},
        unknown.pk: "unknown",
    }
    assert set(PlantIncident.objects.values_list("available_dc_mw", flat=True)) == {None}
    assert all(row == [] for row in PlantIncident.objects.values_list("stations_out", flat=True))
    after = {pk: rest for pk, *rest in PlantIncident.objects.values_list(*fields)}
    assert after == before
    revisions = list(IncidentRevision.objects.order_by("pk"))
    assert all(
        {"available_inverter_mw", "available_export_mw", "declared_dc_mw"} <= row.snapshot.keys()
        for row in revisions
    )
    evidence = pinned_incidents(legacy.plant_id, [row.pk for row in revisions])
    assert {row.incident_id: (row.effect, row.stations_out) for row in evidence} == {
        pk: (effect, ()) for pk, effect in effects.items()
    }
    assert IncidentChange.objects.get(pk=pending.pk).effect == "plant_stopped"
    resolved = IncidentChange.objects.get(pk=resolution.pk)
    assert (resolved.effect, resolved.stations_out) == ("", [])
    for changes, check in (
        ({"stations_out": [3]}, "plantincident_effect_shape_chk"),
        ({"available_dc_mw": 5}, "plantincident_effect_shape_chk"),
        ({"effect": "reduced_capacity"}, "plantincident_effect_shape_chk"),
        ({"effect": "partly"}, "plantincident_effect_chk"),
    ):
        with pytest.raises(IntegrityError, match=check), transaction.atomic():
            PlantIncident.objects.filter(pk=unknown.pk).update(**changes)
    for change, effect in ((resolution, "unknown"), (pending, "reduced_capacity")):
        with (
            pytest.raises(IntegrityError, match="incidentchange_effect_shape_chk"),
            transaction.atomic(),
        ):
            IncidentChange.objects.filter(pk=change.pk).update(effect=effect)


@pytest.mark.usefixtures("leaf")
@pytest.mark.parametrize(
    "case",
    [
        "export zero only",
        "panels 120",
        "inverter zero beside export 80",
        "revision export 80",
        "rejected proposal inverter 90",
    ],
)
def test_the_migration_refuses_a_row_without_an_exact_effect_and_changes_nothing(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy = Legacy(migrate_schema(*PREVIOUS), monkeypatch)
    legacy.record((0, 0, 0))
    match case:
        case "export zero only":
            outside = ("PlantIncident", legacy.record((None, None, 0)).pk)
        case "panels 120":
            outside = ("PlantIncident", legacy.record((120, None, None)).pk)
        case "inverter zero beside export 80":
            outside = ("PlantIncident", legacy.record((None, 0, 80)).pk)
        case "revision export 80":
            record = legacy.record((None, None, None), available_export_mw=80)
            revision = legacy.schema.get_model(
                "incidents", "IncidentRevision"
            )._default_manager.get(incident_id=record.pk)
            outside = ("IncidentRevision", revision.pk)
        case _:
            outside = (
                "IncidentChange",
                legacy.proposal(
                    "create",
                    (None, 90, None),
                    status="rejected",
                    reviewed_by_id=legacy.system.member.pk,
                    decision_reason="Wrong",
                    closed_at=NOW,
                ).pk,
            )

    with pytest.raises(ValueError, match=rf"{outside[0]} \[{outside[1]}\]"):
        forward()

    applied = MigrationRecorder(connection).applied_migrations()
    assert ("incidents", "0009_outage_effect") not in applied
    assert ("change_requests", "0005_outage_effect") not in applied
    assert "available_export_mw" in table_columns("incidents_plantincident")
    assert "effect" not in table_columns("incidents_plantincident")

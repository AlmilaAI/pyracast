import sys
from collections import defaultdict
from typing import Any, ClassVar

from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

from pyracast import schema_objects
from pyracast.db import fire_deferred_checks, stored_rows

INTEGER_MAX = 2**31 - 1
BIGINT_MAX = 2**63 - 1
MALFORMED = object()


def _identifier(value: object, maximum: int) -> int | None:
    return (
        value
        if isinstance(value, int) and not isinstance(value, bool) and 0 < value <= maximum
        else None
    )


def _code(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _unmatched_events(
    apps: Apps, schema_editor: BaseDatabaseSchemaEditor
) -> list[tuple[int, str | None]]:
    """Connection events without their revision row, typed as 0005 types them."""
    stored = set(
        stored_rows(apps, schema_editor, "metering.EpiasConnectionRevision").values_list(
            "connection__plant_id", "revision", "eic", "provider_plant_id"
        )
    )
    unmatched = []
    for plant_id, details in (
        stored_rows(apps, schema_editor, "plants.PlantEvent")
        .filter(action="epias_connected")
        .values_list("plant_id", "details")
    ):
        identity = details if isinstance(details, dict) else {}
        code = _code(identity.get("eic"))
        key = (
            plant_id,
            _identifier(identity.get("revision"), INTEGER_MAX),
            code,
            _identifier(identity.get("provider_plant_id"), BIGINT_MAX),
        )
        if key not in stored:
            unmatched.append((plant_id, code))
    return unmatched


def _settlement_evidence(
    apps: Apps, schema_editor: BaseDatabaseSchemaEditor, eics: dict[tuple[int, int], str]
) -> dict[tuple[int, int], set[object]]:
    evidence: dict[tuple[int, int], set[object]] = defaultdict(set)
    for connection_id, revision, provider in (
        stored_rows(apps, schema_editor, "metering.EpiasCollectionJob")
        .filter(source_kind="settlement_injection")
        .values_list("connection_id", "connection_revision", "provider_plant")
    ):
        key = (connection_id, revision)
        if key not in eics:
            continue
        identity = provider if isinstance(provider, dict) else {}
        settlement_id = _identifier(identity.get("id"), BIGINT_MAX)
        well_formed = settlement_id is not None and identity.get("eic") == eics[key]
        evidence[key].add(settlement_id if well_formed else MALFORMED)
    return evidence


def _outage_keys(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> set[int]:
    decisions = stored_rows(apps, schema_editor, "incidents.OutageReferenceDecision")
    candidates = stored_rows(apps, schema_editor, "incidents.OutageCandidate")
    keys: set[int] = set(
        decisions.exclude(meter_identity_id=None).values_list("meter_identity_id", flat=True)
    )
    for evidence in candidates.values_list("evidence", flat=True):
        if isinstance(evidence, dict):
            key = _identifier(evidence.get("meter_identity_revision_id"), BIGINT_MAX)
            if key is not None:
                keys.add(key)
    return keys


def record_meter_periods(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """A stored revision continues its predecessor's meter period only where the stored rows
    prove the same meter held without a break; every other case starts its own period, which
    the run guard always accepts. A frozen copy of the rule, never an import of current code."""
    revisions = stored_rows(apps, schema_editor, "metering.EpiasConnectionRevision")
    rows = list(
        revisions.order_by("connection_id", "revision").values(
            "pk",
            "connection_id",
            "connection__plant_id",
            "connection__revision",
            "connection__settlement_plant_id",
            "revision",
            "eic",
            "provider_plant_id",
        )
    )
    eics = {(row["connection_id"], row["revision"]): row["eic"] for row in rows}
    evidence = _settlement_evidence(apps, schema_editor, eics)
    unmatched = _unmatched_events(apps, schema_editor)
    vetoed_plants = {plant_id for plant_id, _ in unmatched}
    vetoed_codes = {code for _, code in unmatched}
    outage_keys = _outage_keys(apps, schema_editor)
    ids_by_code: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for row in rows:
        ids_by_code[row["eic"]].append((row["pk"], row["connection_id"]))

    def reason(previous: dict[str, Any] | None, row: dict[str, Any]) -> str | None:
        if previous is None or previous["revision"] != row["revision"] - 1:
            return "revision gap"
        if previous["pk"] > row["pk"]:
            return "stored out of order"
        if (previous["eic"], previous["provider_plant_id"]) != (
            row["eic"],
            row["provider_plant_id"],
        ):
            return "different meter"
        if any(
            previous["pk"] < pk < row["pk"] and connection_id != row["connection_id"]
            for pk, connection_id in ids_by_code[row["eic"]]
        ):
            return "code held by another connection in between"
        if row["connection__plant_id"] in vetoed_plants or row["eic"] in vetoed_codes:
            return "connection event without a revision"
        before = evidence.get((previous["connection_id"], previous["revision"]), set())
        after = evidence.get((row["connection_id"], row["revision"]), set())
        if not before or not after:
            return "no settlement evidence"
        if len(before) != 1 or len(after) != 1 or MALFORMED in before | after or before != after:
            return "settlement evidence not one id"
        if row["revision"] == row["connection__revision"] and before != {
            row["connection__settlement_plant_id"]
        }:
            return "not the connection's settlement id"
        if row["pk"] in outage_keys:
            return "outage fact keyed to it"
        return None

    revision_of = {row["pk"]: row["revision"] for row in rows}
    starts: dict[int, int] = {}
    joined = kept = 0
    previous: dict[str, Any] | None = None
    for row in rows:
        if previous is not None and previous["connection_id"] != row["connection_id"]:
            previous = None
        start = row["revision"]
        if row["revision"] > 1:
            refusal = reason(previous, row)
            label = (
                f"EPIAS meter periods: connection {row['connection_id']} revision {row['revision']}"
            )
            if refusal is None and previous is not None:
                start = starts[previous["pk"]]
                joined += 1
                sys.stdout.write(f"\n  {label} joined revision {row['revision'] - 1}.")
            else:
                kept += 1
                sys.stdout.write(f"\n  {label} kept apart: {refusal}.")
        starts[row["pk"]] = start
        previous = row
    revisions.update(
        meter_period_start=models.Case(
            *(
                models.When(pk=pk, then=models.Value(start))
                for pk, start in starts.items()
                if start != revision_of[pk]
            ),
            default=models.F("revision"),
            output_field=models.PositiveIntegerField(),
        )
    )
    sys.stdout.write(f"\n  EPIAS meter periods: {joined} joined, {kept} kept apart.\n")
    fire_deferred_checks(schema_editor)


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("metering", "0014_plan_link_continuity"),
        ("incidents", "0008_outage_candidate_retirement"),
        ("plants", "0025_configuration_binding_label"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="epiasconnectionrevision",
            name="meter_period_start",
            field=models.PositiveIntegerField(null=True),
        ),
        migrations.RunPython(record_meter_periods, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="epiasconnectionrevision",
            name="meter_period_start",
            field=models.PositiveIntegerField(),
        ),
        migrations.AddConstraint(
            model_name="epiasconnectionrevision",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    meter_period_start__gte=1, meter_period_start__lte=models.F("revision")
                ),
                name="epiasconnectionrevision_meter_period_start_chk",
            ),
        ),
        *schema_objects.operations("metering", "0015_meter_periods"),
    ]

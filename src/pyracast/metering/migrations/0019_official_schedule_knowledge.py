from collections import defaultdict
from datetime import datetime
from typing import Any, ClassVar

import django.db.models.deletion
from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.utils import timezone

from pyracast import schema_objects
from pyracast.db import fire_deferred_checks, stored_rows

type Timeline = list[tuple[datetime, str, Any]]


def _mapping_history(
    mapping: Any,
    events: list[Any],
    revisions: dict[int, Any],
    cutover: datetime,
    timeline: Timeline,
    adjacent: bool,
) -> None:
    units = [
        {
            "organization_id": unit.organization_id,
            "uevcb_id": unit.uevcb_id,
            "uevcb_eic": unit.uevcb_eic,
        }
        for unit in sorted(mapping.units.all(), key=lambda u: (u.organization_id, u.uevcb_id))
    ]
    started = next((event for event in events if event.action == "plan_link_started"), None)
    end = mapping.ends_before
    uncertain = False
    if started and "ends_before" in started.details:
        end = started.details["ends_before"]
    elif adjacent or any(e.action == "plan_link_ended" for e in events):
        end = None
        uncertain = True
    state = dict(
        mapping_id=mapping.pk,
        verified_units=units,
        pms_plant_id=mapping.pms_plant_id,
        ends_before=end,
        verified_revision_id=mapping.connection_revision_id,
        revoked_at=None,
        vetoed=False,
    )
    timeline.append((mapping.created_at, "state", state.copy()))
    for event in events:
        if event.action == "plan_link_reverified":
            revision = revisions.get(event.details.get("revision"))
            if revision is None:
                uncertain = True
                continue
            state["verified_revision_id"] = revision.pk
        elif event.action == "plan_link_ended" and event.details.get("ends_before"):
            state["ends_before"] = event.details["ends_before"]
        else:
            continue
        timeline.append((event.created_at, "state", state.copy()))
    if mapping.revoked_at:
        state.update(revoked_at=mapping.revoked_at, vetoed=mapping.revoked_by_id is not None)
        timeline.append((mapping.revoked_at, "state", state.copy()))
    if (
        uncertain
        or mapping.catalogue_contradicted_on
        or str(state["ends_before"]) != str(mapping.ends_before)
        or state["verified_revision_id"] != mapping.verified_revision_id
    ):
        state.update(
            ends_before=mapping.ends_before,
            verified_revision_id=mapping.verified_revision_id,
            catalogue_contradicted_on=mapping.catalogue_contradicted_on,
            uncertain_before=cutover,
        )
        timeline.append((cutover, "state", state))


def _legacy_receipt(snapshot: Any, count: int) -> dict[str, Any]:
    # The historical client requested 100 rows for one market day per unit.
    single = count == 1 and len(snapshot.unit_series) <= 1
    return dict(
        mapping_id=snapshot.mapping_id,
        target_date=snapshot.target_date,
        snapshot_id=snapshot.pk,
        completeness="complete",
        outcome="coherent" if single else "withheld",
        proof_kind="single_response" if single else "unproven",
        retrieved_at=snapshot.retrieved_at,
        content_sha256=snapshot.content_sha256,
        unit_evidence=snapshot.unit_series,
    )


def backfill(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    def rows(model: str) -> models.QuerySet[Any]:
        return stored_rows(apps, schema_editor, model)

    cutover = timezone.now()
    for plant in (
        rows("plants.Plant").select_related("current_configuration").order_by("pk").iterator()
    ):
        timeline: Timeline = []
        connection = rows("metering.EpiasConnection").filter(plant_id=plant.pk).first()
        revisions = {
            rev.revision: rev
            for rev in rows("metering.EpiasConnectionRevision")
            .filter(connection__plant_id=plant.pk)
            .order_by("revision")
        }
        plant_events = rows("plants.PlantEvent").filter(plant_id=plant.pk)
        created_on_change = set(
            plant_events.filter(action="plant_code_changed").values_list(
                "details__configuration_id", "details__code"
            )
        )
        uncertain: datetime | None = None
        for config in (
            rows("plants.PlantConfiguration").filter(plant_id=plant.pk).order_by("revision")
        ):
            created = config.created_at
            if config.code_run:
                first = revisions.get(config.code_run)
                boundary = first.connected_at if first else cutover
                if created < boundary:
                    # A code change names a newly created configuration, never an in-place edit.
                    if first is None or (config.pk, first.eic) not in created_on_change:
                        uncertain = max(uncertain or boundary, boundary)
                    created = boundary
            timeline.append((created, "configuration", config))
        for rev in revisions.values():
            timeline.append((rev.connected_at, "meter", rev))
        events: dict[int, list[Any]] = defaultdict(list)
        for event in plant_events.order_by("created_at", "pk"):
            if event.action in ("epias_disconnected", "plant_code_removed"):
                timeline.append((event.created_at, "meter", None))
            if event.action.startswith("plan_link_") and event.details.get("mapping_id"):
                events[event.details["mapping_id"]].append(event)
        mappings = list(
            rows("metering.OfficialScheduleMapping")
            .filter(plant_id=plant.pk)
            .prefetch_related("units")
            .order_by("pk")
        )
        starts = {(m.source, m.starts_on) for m in mappings}
        counts = {m.pk: len(m.units.all()) for m in mappings}
        for mapping in mappings:
            _mapping_history(
                mapping,
                events[mapping.pk],
                revisions,
                cutover,
                timeline,
                (mapping.source, mapping.ends_before) in starts,
            )
        for basis in (
            rows("metering.OfficialScheduleBasis").filter(mapping__plant_id=plant.pk).order_by("pk")
        ):
            timeline.append((basis.confirmed_at, "basis", basis.pk))
        for snapshot in (
            rows("metering.OfficialScheduleSnapshot")
            .filter(mapping__plant_id=plant.pk)
            .order_by("pk")
        ):
            timeline.append(
                (
                    snapshot.retrieved_at,
                    "receipt",
                    _legacy_receipt(snapshot, counts[snapshot.mapping_id]),
                )
            )
        timeline.append((cutover, "cutover", None))
        configuration = meter = None
        for sequence, (stamp, kind, item) in enumerate(sorted(timeline, key=lambda row: row[0]), 1):
            if kind == "configuration":
                configuration = item
            elif kind == "meter":
                meter = item
            elif kind == "cutover":
                configuration = plant.current_configuration
                meter = (
                    revisions.get(connection.revision)
                    if connection and connection.enabled
                    else None
                )
            code = configuration.eic if configuration else None
            if meter:
                code = meter.eic
            if kind == "cutover" and connection and connection.enabled:
                code = connection.eic
            knowledge = rows("metering.ScheduleKnowledge").create(
                plant_id=plant.pk,
                sequence=sequence,
                recorded_at=stamp,
                available_at=stamp,
                configuration_id=configuration.pk if configuration else None,
                enabled_connection_revision_id=meter.pk if meter else None,
                comparison_eic=code,
                basis_id=item if kind == "basis" else None,
                history_uncertain_before=uncertain if kind == "cutover" else None,
            )
            if kind == "state":
                rows("metering.ScheduleState").create(knowledge_id=knowledge.pk, **item)
            elif kind == "receipt":
                rows("metering.ScheduleReceipt").create(knowledge_id=knowledge.pk, **item)
    fire_deferred_checks(schema_editor)


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("metering", "0018_plant_code_proposal"),
        ("plants", "0034_production_import_job"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="ScheduleKnowledge",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("sequence", models.PositiveBigIntegerField()),
                ("recorded_at", models.DateTimeField()),
                ("available_at", models.DateTimeField(null=True)),
                ("comparison_eic", models.CharField(max_length=16, null=True)),
                ("history_uncertain_before", models.DateTimeField(null=True)),
                (
                    "basis",
                    models.OneToOneField(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="knowledge",
                        to="metering.officialschedulebasis",
                    ),
                ),
                (
                    "configuration",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="plants.plantconfiguration",
                    ),
                ),
                (
                    "enabled_connection_revision",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.epiasconnectionrevision",
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="ScheduleReceipt",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("target_date", models.DateField()),
                (
                    "completeness",
                    models.CharField(
                        choices=[("complete", "Complete"), ("incomplete", "Incomplete")],
                        max_length=12,
                    ),
                ),
                (
                    "outcome",
                    models.CharField(
                        choices=[
                            ("coherent", "Coherent"),
                            ("withheld", "Withheld"),
                            ("partial", "Partial"),
                        ],
                        max_length=12,
                    ),
                ),
                (
                    "proof_kind",
                    models.CharField(
                        choices=[
                            ("single_response", "Single Response"),
                            ("attested_edition", "Attested Edition"),
                            ("unproven", "Unproven"),
                        ],
                        max_length=20,
                    ),
                ),
                ("proof_edition", models.CharField(blank=True, default="", max_length=128)),
                ("retrieved_at", models.DateTimeField()),
                ("content_sha256", models.CharField(blank=True, default="", max_length=64)),
                ("unchanged", models.BooleanField(default=False)),
                ("recheck_requested_at", models.DateTimeField(null=True)),
                ("unit_evidence", models.JSONField(default=list)),
                (
                    "knowledge",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="receipts",
                        to="metering.scheduleknowledge",
                    ),
                ),
                (
                    "mapping",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="receipts",
                        to="metering.officialschedulemapping",
                    ),
                ),
                (
                    "snapshot",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="receipts",
                        to="metering.officialschedulesnapshot",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="ScheduleState",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("ends_before", models.DateField(null=True)),
                ("revoked_at", models.DateTimeField(null=True)),
                ("vetoed", models.BooleanField(default=False)),
                ("catalogue_contradicted_on", models.DateField(null=True)),
                ("pms_plant_id", models.PositiveBigIntegerField(null=True)),
                ("verified_units", models.JSONField(default=list)),
                ("uncertain_before", models.DateTimeField(null=True)),
                (
                    "knowledge",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="mapping_states",
                        to="metering.scheduleknowledge",
                    ),
                ),
                (
                    "mapping",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="states",
                        to="metering.officialschedulemapping",
                    ),
                ),
                (
                    "verified_revision",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.epiasconnectionrevision",
                    ),
                ),
            ],
        ),
        migrations.AddIndex(
            model_name="scheduleknowledge",
            index=models.Index(
                fields=["plant", "available_at", "sequence"], name="scheduleknowledge_avail_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="scheduleknowledge",
            index=models.Index(
                condition=models.Q(("available_at__isnull", True)),
                fields=["plant", "sequence"],
                name="scheduleknowledge_pend_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="scheduleknowledge",
            constraint=models.UniqueConstraint(
                fields=("plant", "sequence"), name="scheduleknowledge_plant_seq_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="scheduleknowledge",
            constraint=models.CheckConstraint(
                condition=models.Q(("sequence__gte", 1)), name="scheduleknowledge_sequence_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="scheduleknowledge",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("available_at__isnull", True),
                    ("available_at__gte", models.F("recorded_at")),
                    _connector="OR",
                ),
                name="scheduleknowledge_available_at_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="scheduleknowledge",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("comparison_eic__isnull", True),
                    ("comparison_eic", ""),
                    ("comparison_eic__regex", "^[A-Z0-9-]{16}$"),
                    _connector="OR",
                ),
                name="scheduleknowledge_eic_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="schedulereceipt",
            index=models.Index(
                fields=["mapping", "target_date", "completeness", "retrieved_at"],
                name="schedulereceipt_day_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulereceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(("completeness__in", ["complete", "incomplete"])),
                name="schedulereceipt_completeness_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulereceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(("outcome__in", ["coherent", "withheld", "partial"])),
                name="schedulereceipt_outcome_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulereceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("proof_kind__in", ["single_response", "attested_edition", "unproven"])
                ),
                name="schedulereceipt_proof_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulereceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("completeness", "complete"),
                        ("content_sha256__regex", "^[0-9a-f]{64}$"),
                        models.Q(
                            models.Q(
                                ("outcome", "coherent"),
                                ("proof_kind__in", ("single_response", "attested_edition")),
                                ("snapshot__isnull", False),
                            ),
                            models.Q(("outcome", "withheld"), ("proof_kind", "unproven")),
                            _connector="OR",
                        ),
                    ),
                    models.Q(
                        ("completeness", "incomplete"),
                        ("outcome", "partial"),
                        ("proof_kind", "unproven"),
                        ("snapshot__isnull", True),
                        ("unchanged", False),
                    ),
                    _connector="OR",
                ),
                name="schedulereceipt_evidence_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulereceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("proof_kind", "attested_edition"), ("proof_edition__regex", "\\S")),
                    models.Q(
                        models.Q(("proof_kind", "attested_edition"), _negated=True),
                        ("proof_edition", ""),
                    ),
                    _connector="OR",
                ),
                name="schedulereceipt_edition_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulereceipt",
            constraint=models.UniqueConstraint(
                fields=("knowledge", "mapping", "target_date"),
                name="schedulereceipt_knowledge_day_uniq",
            ),
        ),
        migrations.AddIndex(
            model_name="schedulestate",
            index=models.Index(fields=["mapping", "knowledge"], name="schedulestate_mapping_idx"),
        ),
        migrations.AddConstraint(
            model_name="schedulestate",
            constraint=models.UniqueConstraint(
                fields=("knowledge", "mapping"), name="schedulestate_knowledge_map_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulestate",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("vetoed", False), ("revoked_at__isnull", False), _connector="OR"
                ),
                name="schedulestate_vetoed_chk",
            ),
        ),
        migrations.RunPython(backfill, migrations.RunPython.noop),
        *schema_objects.operations("metering", "0019_official_schedule_knowledge"),
    ]

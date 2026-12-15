from typing import Any, ClassVar

import django.db.models.deletion
import django.db.models.lookups
from django.apps.registry import Apps
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.utils import timezone

import pyracast.db
from pyracast import schema_objects
from pyracast.db import fire_deferred_checks, stored_rows


def _head_evidence(connection: Any) -> tuple[str, int | None, list[dict[str, Any]]]:
    identifier = connection.settlement_plant_id
    if identifier is not None and identifier > 0:
        return "established", identifier, []
    candidates = connection.settlement_candidates
    if (
        isinstance(candidates, list)
        and len(candidates) >= 2
        and all(
            isinstance(row, dict)
            and row.get("directory") == "settlement"
            and type(row.get("id")) is int
            and row["id"] > 0
            and isinstance(row.get("name"), str)
            for row in candidates
        )
    ):
        return (
            "ambiguous",
            None,
            sorted(
                (
                    {"directory": "settlement", "id": row["id"], "name": row["name"]}
                    for row in candidates
                ),
                key=lambda row: row["id"],
            ),
        )
    if candidates != []:
        print(f"EPIAS meter evidence: connection {connection.pk} malformed settlement candidates.")
    return "unknown", None, []


def seed_evidence(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    revisions = list(
        stored_rows(apps, schema_editor, "metering.EpiasConnectionRevision")
        .select_related("connection")
        .order_by("connection_id", "revision")
    )
    heads = {row.connection_id: row for row in revisions}
    known_at = max([timezone.now(), *(row.connected_at for row in revisions)])
    evidence = stored_rows(apps, schema_editor, "metering.EpiasMeterEvidence")
    for row in revisions:
        connection = row.connection
        candidates: list[dict[str, Any]]
        outcome, identifier, candidates = "unknown", None, []
        if row is heads[row.connection_id]:
            if (row.revision, row.eic, row.provider_plant_id) == (
                connection.revision,
                connection.eic,
                connection.provider_plant_id,
            ):
                outcome, identifier, candidates = _head_evidence(connection)
            else:
                print(
                    f"EPIAS meter evidence: connection {connection.pk} "
                    f"head mismatch at revision {row.revision}."
                )
        evidence.create(
            connection_id=connection.pk,
            connection_revision_id=row.pk,
            entry_kind="opening",
            source="migration_seed",
            outcome=outcome,
            settlement_plant_id=identifier,
            settlement_candidates=candidates,
            observed_at=row.connected_at,
            effective_at=row.connected_at,
            known_at=known_at,
        )
    for missing in (
        stored_rows(apps, schema_editor, "metering.EpiasConnection")
        .exclude(pk__in=heads.keys())
        .values_list("pk", flat=True)
    ):
        print(f"EPIAS meter evidence: connection {missing} head mismatch without a revision.")
    fire_deferred_checks(schema_editor)


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("metering", "0018_plant_code_proposal"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="EpiasMeterEvidence",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "entry_kind",
                    models.CharField(
                        choices=[("opening", "Opening"), ("update", "Update")], max_length=16
                    ),
                ),
                (
                    "source",
                    models.CharField(
                        choices=[
                            ("migration_seed", "Migration Seed"),
                            ("activation", "Activation"),
                            ("reconnect", "Reconnect"),
                            ("scheduled_settlement", "Scheduled Settlement"),
                            ("contradiction_resolution", "Contradiction Resolution"),
                        ],
                        max_length=32,
                    ),
                ),
                (
                    "outcome",
                    models.CharField(
                        choices=[
                            ("unknown", "Unknown"),
                            ("established", "Established"),
                            ("absent", "Absent"),
                            ("ambiguous", "Ambiguous"),
                            ("contradicted", "Contradicted"),
                        ],
                        max_length=16,
                    ),
                ),
                ("settlement_plant_id", models.PositiveBigIntegerField(null=True)),
                ("settlement_candidates", models.JSONField(default=list)),
                (
                    "local_replacement_reason",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("realtime_changed", "Realtime Changed"),
                            ("settlement_changed", "Settlement Changed"),
                            ("eic_changed", "Eic Changed"),
                        ],
                        max_length=24,
                    ),
                ),
                ("observed_at", models.DateTimeField()),
                ("effective_at", models.DateTimeField()),
                ("known_at", models.DateTimeField()),
            ],
        ),
        migrations.RemoveConstraint(
            model_name="eicverification",
            name="eicverification_action_chk",
        ),
        migrations.RemoveConstraint(
            model_name="eicverification",
            name="eicverification_identity_chk",
        ),
        migrations.RemoveConstraint(
            model_name="epiascollectionjob",
            name="epiascollectionjob_slot_uniq",
        ),
        migrations.AlterField(
            model_name="eicverification",
            name="action",
            field=models.CharField(
                choices=[
                    ("connect", "Connect"),
                    ("reconnect", "Reconnect"),
                    ("resolve_contradiction", "Resolve contradiction"),
                ],
                max_length=24,
            ),
        ),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status", "superseded"), _negated=True),
                fields=(
                    "connection",
                    "connection_revision",
                    "configuration",
                    "source_kind",
                    "target_date",
                    "scheduled_for",
                ),
                name="epiascollectionjob_slot_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasconnectionrevision",
            constraint=models.UniqueConstraint(
                fields=("id", "connection"), name="epiasconnectionrevision_id_connection_uniq"
            ),
        ),
        migrations.AddField(
            model_name="epiasmeterevidence",
            name="connection",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="metering.epiasconnection"
            ),
        ),
        migrations.AddField(
            model_name="epiasmeterevidence",
            name="connection_revision",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="metering.epiasconnectionrevision"
            ),
        ),
        migrations.AddField(
            model_name="epiasmeterevidence",
            name="operator",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="epiasmeterevidence",
            name="resolves",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="resolved_by",
                to="metering.epiasmeterevidence",
            ),
        ),
        migrations.AddField(
            model_name="eicverification",
            name="contradiction",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="metering.epiasmeterevidence",
            ),
        ),
        migrations.AddConstraint(
            model_name="eicverification",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("action__in", ["connect", "reconnect", "resolve_contradiction"])
                ),
                name="eicverification_action_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="eicverification",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("expected_eic__regex", "^[A-Z0-9-]{16}$"),
                    ("provider_plant_id__gte", 1),
                    models.Q(
                        ("settlement_plant_id__isnull", True),
                        ("settlement_plant_id__gte", 1),
                        _connector="OR",
                    ),
                    models.Q(
                        models.Q(("action", "connect"), ("connection_revision__isnull", True)),
                        models.Q(
                            ("connection_revision__gte", 1), ("connection_revision__isnull", False)
                        ),
                        _connector="OR",
                    ),
                    models.Q(
                        models.Q(
                            ("action", "resolve_contradiction"), ("contradiction__isnull", False)
                        ),
                        models.Q(
                            models.Q(("action", "resolve_contradiction"), _negated=True),
                            ("contradiction__isnull", True),
                        ),
                        _connector="OR",
                    ),
                ),
                name="eicverification_identity_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="epiasmeterevidence",
            index=models.Index(
                fields=["connection_revision", "known_at", "id"], name="epiasmeterevidence_rev_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="epiasmeterevidence",
            index=models.Index(
                fields=["connection", "known_at", "id"], name="epiasmeterevidence_con_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="epiasmeterevidence",
            index=models.Index(
                fields=["connection", "effective_at", "known_at", "id"],
                name="epiasmeterevidence_eff_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="epiasmeterevidence",
            index=models.Index(
                condition=models.Q(("outcome", "contradicted")),
                fields=["connection", "connection_revision", "id"],
                name="epiasmeterevidence_hld_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.UniqueConstraint(
                fields=("id", "connection"), name="epiasmeterevidence_id_connection_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.UniqueConstraint(
                condition=models.Q(("entry_kind", "opening")),
                fields=("connection_revision",),
                name="epiasmeterevidence_opening_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.UniqueConstraint(
                condition=models.Q(("resolves__isnull", False)),
                fields=("resolves",),
                name="epiasmeterevidence_resolves_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("entry_kind__in", ["opening", "update"])),
                name="epiasmeterevidence_entry_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "source__in",
                        [
                            "migration_seed",
                            "activation",
                            "reconnect",
                            "scheduled_settlement",
                            "contradiction_resolution",
                        ],
                    )
                ),
                name="epiasmeterevidence_source_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "outcome__in",
                        ["unknown", "established", "absent", "ambiguous", "contradicted"],
                    )
                ),
                name="epiasmeterevidence_outcome_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "local_replacement_reason__in",
                        ["", "realtime_changed", "settlement_changed", "eic_changed"],
                    )
                ),
                name="epiasmeterevidence_local_replacement_reason_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("settlement_plant_id__isnull", True),
                    ("settlement_plant_id__gte", 1),
                    _connector="OR",
                ),
                name="epiasmeterevidence_settlement_id_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(
                        pyracast.db.JsonType("settlement_candidates"), "array"
                    ),
                    models.Q(
                        pyracast.db.JsonPathExists(
                            "settlement_candidates",
                            models.Value(
                                'strict $[*] ? (@.type() != "object" '
                                '|| @.directory != "settlement" || @.id.type() != "number" '
                                '|| @.id < 1 || @.name.type() != "string")'
                            ),
                        ),
                        _negated=True,
                    ),
                ),
                name="epiasmeterevidence_settlement_candidates_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("outcome", "established"),
                        ("settlement_candidates", []),
                        ("settlement_plant_id__isnull", False),
                    ),
                    models.Q(
                        ("outcome", "unknown"),
                        ("settlement_candidates", []),
                        ("settlement_plant_id__isnull", True),
                    ),
                    models.Q(("outcome", "absent"), ("settlement_candidates", [])),
                    models.Q(
                        ("outcome", "ambiguous"),
                        models.Q(("settlement_candidates", []), _negated=True),
                    ),
                    models.Q(
                        ("entry_kind", "update"),
                        ("outcome", "contradicted"),
                        ("settlement_plant_id__isnull", False),
                        models.Q(("settlement_candidates", []), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="epiasmeterevidence_outcome_shape_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("local_replacement_reason", ""),
                    models.Q(
                        ("entry_kind", "opening"),
                        models.Q(("source", "migration_seed"), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="epiasmeterevidence_replacement_opening_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("effective_at__lte", models.F("known_at")),
                    ("observed_at__lte", models.F("known_at")),
                ),
                name="epiasmeterevidence_times_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasmeterevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("resolves__isnull", True),
                    ("source", "contradiction_resolution"),
                    models.Q(("entry_kind", "opening"), ("source", "activation")),
                    _connector="OR",
                ),
                name="epiasmeterevidence_resolves_source_chk",
            ),
        ),
        migrations.RunPython(seed_evidence, migrations.RunPython.noop),
        *schema_objects.operations("metering", "0021_meter_evidence"),
    ]

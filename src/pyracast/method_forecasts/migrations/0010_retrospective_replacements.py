from typing import ClassVar

import django.db.models.deletion
from django.apps.registry import Apps
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

from pyracast.db import stored_rows

OUTCOMES = [
    ("computed", "Computed"),
    ("replaced", "Replaced"),
    ("already_there", "Already there"),
    ("not_computed", "Not computed"),
]

REFUSALS = [
    ("too_few_members", "Too few members"),
    ("short_meter_history", "Short meter history"),
    ("short_analog_history", "Short analog history"),
    ("missing_hours", "Missing hours"),
    ("no_configuration", "No configuration"),
    ("unsupported_mounting", "Unsupported mounting"),
    ("undeclared_array_direction", "Array direction not declared"),
    ("unsupported_export_limit", "Unsupported export limit"),
    ("missing_inverter_capacity", "Inverter capacity not known"),
    ("unsupported_site_equipment", "Unsupported site equipment"),
    ("facts_incomplete", "Incomplete plant facts"),
    ("method_error", "Method error"),
    ("attempts_exhausted", "Attempts exhausted"),
    ("delivery_protected", "Used by a forecast email"),
    ("superseded_inputs", "Plant records changed"),
    ("invalid_evidence", "Stored outage records invalid"),
]


def refuse_lossy_rollback(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    requests = stored_rows(apps, schema_editor, "method_forecasts.RetrospectiveRequest")
    units = stored_rows(apps, schema_editor, "method_forecasts.RetrospectiveUnit")
    if (
        requests.filter(origin="automatic").exists()
        or units.filter(
            models.Q(replaces_issue_id__isnull=False)
            | models.Q(outcome="replaced")
            | models.Q(reason__in=("delivery_protected", "superseded_inputs", "invalid_evidence"))
        ).exists()
    ):
        raise RuntimeError("Cannot reverse while automatic requests or replacement records exist.")


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("method_forecasts", "0009_layout_refusal_reasons"),
        ("plants", "0034_production_import_job"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="retrospectiveunit",
            name="retrospectiveunit_outcome_chk",
        ),
        migrations.RemoveConstraint(
            model_name="retrospectiveunit",
            name="retrospectiveunit_reason_chk",
        ),
        migrations.AddField(
            model_name="retrospectiverequest",
            name="origin",
            field=models.CharField(
                choices=[("manual", "Manual"), ("automatic", "Automatic")],
                db_default="manual",
                default="manual",
                max_length=9,
            ),
        ),
        migrations.AddField(
            model_name="retrospectiveunit",
            name="replacement_key",
            field=models.CharField(blank=True, db_default="", default="", max_length=64),
        ),
        migrations.AddField(
            model_name="retrospectiveunit",
            name="replaces_issue_id",
            field=models.BigIntegerField(null=True),
        ),
        migrations.AlterField(
            model_name="retrospectiverequest",
            name="actor",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
            ),
        ),
        migrations.AlterField(
            model_name="retrospectiveunit",
            name="outcome",
            field=models.CharField(
                blank=True,
                choices=OUTCOMES,
                default="",
                max_length=13,
            ),
        ),
        migrations.AlterField(
            model_name="retrospectiveunit",
            name="reason",
            field=models.CharField(
                blank=True,
                choices=REFUSALS,
                default="",
                max_length=30,
            ),
        ),
        migrations.AddIndex(
            model_name="retrospectiveunit",
            index=models.Index(
                condition=models.Q(
                    ("outcome", "not_computed"), models.Q(("replacement_key", ""), _negated=True)
                ),
                fields=["replacement_key"],
                name="retrospectiveunit_refused_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="retrospectiverequest",
            constraint=models.CheckConstraint(
                condition=models.Q(("origin__in", ["manual", "automatic"])),
                name="retrospectiverequest_origin_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="retrospectiverequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("actor__isnull", True), ("origin", "manual"), _negated=True),
                    models.Q(("actor__isnull", False), ("origin", "automatic"), _negated=True),
                ),
                name="retrospectiverequest_origin_actor_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="retrospectiveunit",
            constraint=models.CheckConstraint(
                condition=models.Q(("outcome__in", ["", *(value for value, _ in OUTCOMES)])),
                name="retrospectiveunit_outcome_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="retrospectiveunit",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("replacement_key", ""), ("replaces_issue_id__isnull", True)),
                    models.Q(
                        ("replacement_key__regex", "^[0-9a-f]{64}$"),
                        ("replaces_issue_id__gt", 0),
                        ("replaces_issue_id__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="retrospectiveunit_replacement_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="retrospectiveunit",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("outcome", "replaced"), ("replaces_issue_id__isnull", True), _negated=True
                    ),
                    models.Q(
                        ("outcome", "computed"), ("replaces_issue_id__isnull", False), _negated=True
                    ),
                ),
                name="retrospectiveunit_outcome_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="retrospectiveunit",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "reason__in",
                        ["", *(value for value, _ in REFUSALS)],
                    )
                ),
                name="retrospectiveunit_reason_chk",
            ),
        ),
        migrations.RunPython(migrations.RunPython.noop, refuse_lossy_rollback),
    ]

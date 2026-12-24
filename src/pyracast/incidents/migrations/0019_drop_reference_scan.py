from typing import ClassVar

from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.db.migrations.state import StateApps
from django.db.models import Q

from pyracast.db import check_deferred_constraints, forget_content_types, stored_rows
from pyracast.schema_objects import operations


def delete_provider_cards(apps: StateApps, editor: BaseDatabaseSchemaEditor) -> None:
    cards = stored_rows(apps, editor, "incidents.OutageCandidate").filter(
        Q(kind="short_stop") | Q(evidence__reference_source="solcast_estimated_actuals")
    )
    stored_rows(apps, editor, "incidents.OutageCandidateEvidence").filter(
        candidate__in=cards
    ).delete()
    cards.delete()
    forget_content_types(
        apps,
        editor,
        Q(app_label="incidents", model__in=("outagedetectionscan", "outagereferencedecision")),
    )
    check_deferred_constraints(editor)


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("admin", "0003_logentry_add_action_flag_choices"),
        ("incidents", "0018_drop_seasonal_reference_reason"),
        ("plants", "0046_open_blend_v5_shared"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RunPython(delete_provider_cards, migrations.RunPython.noop),
        *operations("incidents", "0019_drop_reference_scan"),
        migrations.RemoveConstraint(
            model_name="outagecandidate",
            name="outagecandidate_kind_chk",
        ),
        migrations.AlterField(
            model_name="outagecandidate",
            name="kind",
            field=models.CharField(
                choices=[
                    ("persistent_derating", "Persistent derating"),
                    ("full_stop", "Full stop"),
                ],
                max_length=24,
            ),
        ),
        migrations.AddConstraint(
            model_name="outagecandidate",
            constraint=models.CheckConstraint(
                condition=models.Q(("kind__in", ["persistent_derating", "full_stop"])),
                name="outagecandidate_kind_chk",
            ),
        ),
        migrations.RemoveConstraint(
            model_name="stopdecision",
            name="stopdecision_verdict_chk",
        ),
        migrations.AlterField(
            model_name="stopdecision",
            name="verdict",
            field=models.CharField(
                choices=[
                    ("asked", "Asked"),
                    ("recorded", "A record or plan covers it"),
                    ("price", "The market price was zero"),
                    ("shared_meter", "A battery or another source feeds the meter"),
                    ("older", "Older and smaller than those asked"),
                    ("light_missing", "Not proven: too few satellites"),
                    ("light_disputed", "Not proven: the satellites disagree"),
                    ("clock_doubted", "Not proven: the readings are shifted"),
                ],
                max_length=16,
            ),
        ),
        migrations.AddConstraint(
            model_name="stopdecision",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "verdict__in",
                        [
                            "asked",
                            "recorded",
                            "price",
                            "shared_meter",
                            "older",
                            "light_missing",
                            "light_disputed",
                            "clock_doubted",
                        ],
                    )
                ),
                name="stopdecision_verdict_chk",
            ),
        ),
        migrations.DeleteModel(name="OutageDetectionScan"),
        migrations.DeleteModel(name="OutageReferenceDecision"),
    ]

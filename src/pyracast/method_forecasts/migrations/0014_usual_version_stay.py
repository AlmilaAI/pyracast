from typing import ClassVar

import django.db.models.deletion
from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation


def keep_the_version_that_serves(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """A plant whose newest live forecast is by `open-blend-v4` stays on it."""
    alias = schema_editor.connection.alias
    newest = (
        apps.get_model("plants", "MethodIssue")
        .objects.using(alias)
        .filter(origin="live", status="issued")
        .order_by("plant_id", "-slot_at", "-target_date")
        .distinct("plant_id")
        .values_list("plant_id", "version")
    )
    stay = apps.get_model("method_forecasts", "UsualVersionStay")
    stay.objects.using(alias).bulk_create(
        stay(plant_id=plant_id) for plant_id, version in newest if version == "open-blend-v4"
    )


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("method_forecasts", "0013_remove_outage_shadow_sample"),
        ("plants", "0045_open_blend_v5_shared"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="UsualVersionStay",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "left_on",
                    models.DateField(
                        db_comment="First morning served by the version for long records.",
                        null=True,
                    ),
                ),
                ("usual_error_mwh", models.FloatField(null=True)),
                ("long_record_error_mwh", models.FloatField(null=True)),
                (
                    "plant",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("left_on__isnull", True),
                                ("long_record_error_mwh__isnull", True),
                                ("usual_error_mwh__isnull", True),
                            ),
                            models.Q(
                                ("left_on__isnull", False),
                                ("long_record_error_mwh__isnull", False),
                                ("long_record_error_mwh__lt", models.F("usual_error_mwh")),
                                ("usual_error_mwh__isnull", False),
                            ),
                            _connector="OR",
                        ),
                        name="usualversionstay_left_chk",
                    )
                ],
            },
        ),
        migrations.RunPython(keep_the_version_that_serves, migrations.RunPython.noop),
    ]

from typing import ClassVar

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast import schema_objects


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("plants", "0010_forecast_issuance_without_native_intervals"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="PlantMethodFacts",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("revision", models.PositiveIntegerField()),
                ("altitude_m", models.FloatField()),
                ("history_from", models.DateField()),
                ("facts", models.JSONField()),
                ("recorded_at", models.DateTimeField()),
                ("reason", models.TextField()),
                (
                    "actor",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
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
            name="MethodIssue",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "version",
                    models.CharField(choices=[("open-blend-v2", "Open Blend v2")], max_length=30),
                ),
                ("slot_at", models.DateTimeField()),
                ("target_date", models.DateField()),
                ("cutoff_at", models.DateTimeField()),
                ("issued_at", models.DateTimeField()),
                (
                    "mode",
                    models.CharField(choices=[("paid", "Paid"), ("free", "Free")], max_length=4),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("issued", "Issued"),
                            ("too_few_members", "Too few members"),
                            ("short_meter_history", "Short meter history"),
                            ("short_analog_history", "Short analog history"),
                            ("missing_hours", "Missing hours"),
                            ("no_configuration", "No configuration"),
                            ("unsupported_mounting", "Unsupported mounting"),
                            ("facts_incomplete", "Incomplete plant facts"),
                            ("method_error", "Method error"),
                            ("attempts_exhausted", "Attempts exhausted"),
                        ],
                        max_length=30,
                    ),
                ),
                ("payloads", models.JSONField(null=True)),
                ("outage_scenarios", models.JSONField(null=True)),
                ("steps", models.JSONField(null=True)),
                ("inputs", models.JSONField(default=dict)),
                ("diagnostics", models.JSONField(default=dict)),
                (
                    "configuration",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="plants.plantconfiguration",
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
                (
                    "facts",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plantmethodfacts"
                    ),
                ),
            ],
        ),
        migrations.AddConstraint(
            model_name="plantmethodfacts",
            constraint=models.UniqueConstraint(
                fields=("plant", "revision"), name="plantmethodfacts_revision_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantmethodfacts",
            constraint=models.UniqueConstraint(
                fields=("id", "plant"), name="plantmethodfacts_id_plant_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.UniqueConstraint(
                fields=("plant", "version", "slot_at", "target_date"),
                name="methodissue_slot_day_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "status__in",
                        [
                            "issued",
                            "too_few_members",
                            "short_meter_history",
                            "short_analog_history",
                            "missing_hours",
                            "no_configuration",
                            "unsupported_mounting",
                            "facts_incomplete",
                            "method_error",
                            "attempts_exhausted",
                        ],
                    )
                ),
                name="methodissue_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(("version__in", ["open-blend-v2"])),
                name="methodissue_version_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(("mode__in", ["paid", "free"])), name="methodissue_mode_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(("issued_at__gte", models.F("slot_at"))),
                name="methodissue_issued_at_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("configuration__isnull", False),
                        ("outage_scenarios__isnull", False),
                        ("payloads__isnull", False),
                        ("status", "issued"),
                        ("steps__isnull", False),
                    ),
                    models.Q(
                        models.Q(("status", "issued"), _negated=True),
                        ("outage_scenarios__isnull", True),
                        ("payloads__isnull", True),
                        ("steps__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="methodissue_payload_chk",
            ),
        ),
        *schema_objects.operations("plants", "0011_shadow_forecast_issues"),
    ]

from typing import ClassVar

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("incidents", "0001_initial"),
        ("plants", "0002_productionobservation_plant_n_distinct"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="PartialLossContradiction",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("starts_at", models.DateTimeField()),
                ("ends_at", models.DateTimeField()),
                ("peak_mw", models.FloatField()),
                ("remaining_cap_mw", models.FloatField()),
                ("recorded_stations_out_count", models.PositiveSmallIntegerField(null=True)),
                ("detected_at", models.DateTimeField()),
                ("resolved_at", models.DateTimeField(null=True)),
                (
                    "resolution",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("dismissed", "Dismissed"),
                            ("state_changed", "Loss state changed"),
                            ("retracted", "Meter evidence retracted"),
                        ],
                        default="",
                        max_length=20,
                    ),
                ),
                (
                    "incident",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="contradictions",
                        to="incidents.plantincident",
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="partial_loss_contradictions",
                        to="plants.plant",
                    ),
                ),
                (
                    "resolved_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "revision",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="contradictions",
                        to="incidents.incidentrevision",
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["plant", "detected_at"], name="partialloss_contr_plant_idx"
                    ),
                    models.Index(
                        fields=["incident", "detected_at"], name="partialloss_contradiction_idx"
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("resolved_at__isnull", True)),
                        fields=("incident",),
                        name="partiallosscontradiction_one_open_uniq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("resolution__in", ["", "dismissed", "state_changed", "retracted"])
                        ),
                        name="partiallosscontradiction_resolution_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("starts_at__lt", models.F("ends_at"))),
                        name="partiallosscontradiction_interval_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("peak_mw__gt", 0),
                            ("peak_mw__lt", float("inf")),
                            ("remaining_cap_mw__gt", 0),
                            ("remaining_cap_mw__lt", float("inf")),
                        ),
                        name="partiallosscontradiction_power_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("recorded_stations_out_count__isnull", True),
                            ("recorded_stations_out_count__gte", 1),
                            _connector="OR",
                        ),
                        name="partiallosscontradiction_stations_count_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("resolution", ""),
                                ("resolved_at__isnull", True),
                                ("resolved_by__isnull", True),
                            ),
                            models.Q(
                                ("resolution", "dismissed"),
                                ("resolved_at__isnull", False),
                                ("resolved_by__isnull", False),
                            ),
                            models.Q(
                                ("resolution__in", ("state_changed", "retracted")),
                                ("resolved_at__isnull", False),
                            ),
                            _connector="OR",
                        ),
                        name="partiallosscontradiction_resolution_state_chk",
                    ),
                ],
            },
        ),
    ]

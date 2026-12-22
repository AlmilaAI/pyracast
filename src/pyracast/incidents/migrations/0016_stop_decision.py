from typing import ClassVar

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("incidents", "0015_planned_stop"),
        ("plants", "0040_plant_next_stop_check_at"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="StopDecision",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("starts_at", models.DateTimeField()),
                ("ends_at", models.DateTimeField()),
                ("still_standing", models.BooleanField()),
                (
                    "verdict",
                    models.CharField(
                        choices=[
                            ("asked", "Asked"),
                            ("recorded", "A record or plan covers it"),
                            ("answered", "A person refused it before"),
                            ("open_question", "Another card asks already"),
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
                ("evidence", models.JSONField()),
                ("engine_version", models.CharField(max_length=20)),
                ("decided_at", models.DateTimeField()),
                ("withdrawn_at", models.DateTimeField(null=True)),
            ],
        ),
        migrations.RemoveConstraint(
            model_name="outagecandidate",
            name="outagecandidate_kind_chk",
        ),
        migrations.AlterField(
            model_name="outagecandidate",
            name="kind",
            field=models.CharField(
                choices=[
                    ("short_stop", "Short stop"),
                    ("persistent_derating", "Persistent derating"),
                    ("full_stop", "Full stop"),
                ],
                max_length=24,
            ),
        ),
        migrations.AddConstraint(
            model_name="outagecandidate",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("kind__in", ["short_stop", "persistent_derating", "full_stop"])
                ),
                name="outagecandidate_kind_chk",
            ),
        ),
        migrations.AddField(
            model_name="stopdecision",
            name="candidate",
            field=models.OneToOneField(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="stop_decision",
                to="incidents.outagecandidate",
            ),
        ),
        migrations.AddField(
            model_name="stopdecision",
            name="plant",
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="plants.plant"),
        ),
        migrations.AddIndex(
            model_name="stopdecision",
            index=models.Index(fields=["plant", "ends_at"], name="stopdecision_plant_idx"),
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
                            "answered",
                            "open_question",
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
        migrations.AddConstraint(
            model_name="stopdecision",
            constraint=models.CheckConstraint(
                condition=models.Q(("starts_at__lt", models.F("ends_at"))),
                name="stopdecision_interval_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="stopdecision",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("candidate__isnull", False), ("verdict", "asked")),
                    models.Q(
                        models.Q(("verdict", "asked"), _negated=True), ("candidate__isnull", True)
                    ),
                    _connector="OR",
                ),
                name="stopdecision_candidate_chk",
            ),
        ),
    ]

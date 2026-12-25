from typing import ClassVar

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    initial = True

    dependencies: ClassVar = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="DispatcherStatus",
            fields=[
                (
                    "phase",
                    models.CharField(
                        choices=[
                            ("method", "Shadow forecasts"),
                            ("reconcile", "Plant preparation"),
                            ("background", "Background work"),
                            ("outage_detection", "Outage detection"),
                            ("notifications", "Notifications"),
                            ("retention", "Retention"),
                            ("metering", "Metering"),
                        ],
                        max_length=20,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("attempted_at", models.DateTimeField()),
                ("succeeded_at", models.DateTimeField(null=True)),
                ("last_error", models.CharField(blank=True, default="", max_length=100)),
                ("duration_ms", models.PositiveIntegerField(null=True)),
                ("published", models.PositiveIntegerField(null=True)),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            (
                                "phase__in",
                                [
                                    "method",
                                    "reconcile",
                                    "background",
                                    "outage_detection",
                                    "notifications",
                                    "retention",
                                    "metering",
                                ],
                            )
                        ),
                        name="dispatcherstatus_phase_chk",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="RestoreHold",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("archive", models.TextField()),
                ("recovery", models.UUIDField(unique=True)),
                ("held_since", models.DateTimeField()),
                ("restored_at", models.DateTimeField()),
                ("archive_last_mail_id", models.PositiveBigIntegerField()),
                ("lifted_at", models.DateTimeField(null=True)),
                ("suppress_through", models.DateTimeField(null=True)),
                (
                    "lifted_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("lifted_at__isnull", True)),
                        fields=("lifted_at",),
                        name="restorehold_one_standing_uniq",
                        nulls_distinct=False,
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("lifted_at__isnull", True),
                                ("lifted_by__isnull", True),
                                ("suppress_through__isnull", True),
                            ),
                            models.Q(
                                ("lifted_at__isnull", False),
                                ("lifted_by__isnull", False),
                                ("suppress_through__isnull", False),
                            ),
                            _connector="OR",
                        ),
                        name="restorehold_lift_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("held_since__lte", models.F("restored_at")),
                            models.Q(
                                ("suppress_through__isnull", True),
                                ("suppress_through__lte", models.F("restored_at")),
                                _connector="OR",
                            ),
                        ),
                        name="restorehold_times_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("archive__regex", "^\\s*$"), _negated=True),
                        name="restorehold_archive_chk",
                    ),
                ],
            },
        ),
    ]

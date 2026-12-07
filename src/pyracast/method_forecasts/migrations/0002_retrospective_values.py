from typing import ClassVar

import django.db.models.deletion
import django.db.models.lookups
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

import pyracast.db
from pyracast import schema_objects


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("method_forecasts", "0001_initial"),
        ("plants", "0013_method_issue_origin"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="RetrospectiveRequest",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("first_day", models.DateField()),
                ("last_day", models.DateField()),
                ("times", models.JSONField()),
                ("created_at", models.DateTimeField()),
                (
                    "status",
                    models.CharField(
                        choices=[("open", "Open"), ("finished", "Finished")],
                        default="open",
                        max_length=8,
                    ),
                ),
                ("finished_at", models.DateTimeField(null=True)),
                (
                    "actor",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
                    ),
                ),
                (
                    "facts",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plantmethodfacts"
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
            name="RetrospectiveUnit",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("target_date", models.DateField()),
                ("slot_at", models.DateTimeField()),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("running", "Running"),
                            ("retry", "Retry"),
                            ("done", "Done"),
                        ],
                        default="pending",
                        max_length=7,
                    ),
                ),
                (
                    "outcome",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("computed", "Computed"),
                            ("already_there", "Already there"),
                            ("not_computed", "Not computed"),
                        ],
                        default="",
                        max_length=13,
                    ),
                ),
                (
                    "reason",
                    models.CharField(
                        blank=True,
                        choices=[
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
                        default="",
                        max_length=30,
                    ),
                ),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                ("available_at", models.DateTimeField()),
                ("finished_at", models.DateTimeField(null=True)),
                (
                    "request",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="units",
                        to="method_forecasts.retrospectiverequest",
                    ),
                ),
            ],
        ),
        migrations.AddConstraint(
            model_name="retrospectiverequest",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status", "open")),
                fields=("plant",),
                name="retrospectiverequest_open_plant_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="retrospectiverequest",
            constraint=models.CheckConstraint(
                condition=models.Q(("first_day__lte", models.F("last_day"))),
                name="retrospectiverequest_days_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="retrospectiverequest",
            constraint=models.CheckConstraint(
                condition=models.Q(("status__in", ["open", "finished"])),
                name="retrospectiverequest_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="retrospectiverequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(pyracast.db.JsonType("times"), "array"),
                    models.Q(
                        pyracast.db.JsonPathExists(
                            "times",
                            models.Value(
                                'strict $[*] ? (@.type() != "string" || '
                                '!(@ like_regex "^([01][0-9]|2[0-3]):[0-5][0-9]$"))'
                            ),
                        ),
                        _negated=True,
                    ),
                ),
                name="retrospectiverequest_times_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="retrospectiverequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("finished_at__isnull", True), ("status", "open")),
                    models.Q(("finished_at__isnull", False), ("status", "finished")),
                    _connector="OR",
                ),
                name="retrospectiverequest_finished_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="retrospectiveunit",
            index=models.Index(fields=["status", "available_at"], name="retrospectiveunit_due_idx"),
        ),
        migrations.AddConstraint(
            model_name="retrospectiveunit",
            constraint=models.UniqueConstraint(
                fields=("request", "slot_at"), name="retrospectiveunit_request_slot_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="retrospectiveunit",
            constraint=models.CheckConstraint(
                condition=models.Q(("status__in", ["pending", "running", "retry", "done"])),
                name="retrospectiveunit_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="retrospectiveunit",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("outcome__in", ["", "computed", "already_there", "not_computed"])
                ),
                name="retrospectiveunit_outcome_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="retrospectiveunit",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("lease_expires_at__isnull", False),
                        ("lease_token__isnull", False),
                        ("status__in", ["running"]),
                    ),
                    models.Q(
                        ("lease_expires_at__isnull", True),
                        ("lease_token__isnull", True),
                        models.Q(("status__in", ["running"]), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="retrospectiveunit_lease_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="retrospectiveunit",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("finished_at__isnull", False),
                        ("status", "done"),
                        models.Q(("outcome", ""), _negated=True),
                    ),
                    models.Q(
                        models.Q(("status", "done"), _negated=True),
                        ("finished_at__isnull", True),
                        ("outcome", ""),
                    ),
                    _connector="OR",
                ),
                name="retrospectiveunit_finished_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="retrospectiveunit",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "reason__in",
                        [
                            "",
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
                name="retrospectiveunit_reason_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="retrospectiveunit",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("outcome", "not_computed"), models.Q(("reason", ""), _negated=True)),
                    models.Q(models.Q(("outcome", "not_computed"), _negated=True), ("reason", "")),
                    _connector="OR",
                ),
                name="retrospectiveunit_refusal_chk",
            ),
        ),
        *schema_objects.operations("method_forecasts", "0002_retrospective_values"),
    ]

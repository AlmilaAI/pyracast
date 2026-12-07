from typing import ClassVar

import django.db.models.deletion
import django.db.models.lookups
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

import pyracast.db
from pyracast import schema_objects


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("method_forecasts", "0003_retrospective_unit_dispatch"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="MethodCheck",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("check_at", models.DateTimeField()),
                ("started_at", models.DateTimeField()),
                ("finished_at", models.DateTimeField()),
                ("runs", models.JSONField()),
                ("issued", models.JSONField()),
                ("late_days", models.JSONField()),
                ("meter_day_complete", models.BooleanField()),
            ],
        ),
        migrations.AddField(
            model_name="methodslotjob",
            name="key_refused",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="methodslotjob",
            name="phase",
            field=models.CharField(
                choices=[("window", "Window"), ("catch_up", "Catch-up")],
                default="window",
                max_length=8,
            ),
        ),
        migrations.AddField(
            model_name="methodslotjob",
            name="requests_blocked_until",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="methodslotjob",
            name="check_retry",
            field=models.JSONField(null=True),
        ),
        migrations.AddConstraint(
            model_name="methodslotjob",
            constraint=models.CheckConstraint(
                condition=pyracast.db.json_shape("check_retry", "object")
                & models.Q(check_retry__has_keys=["check_at", "started_at", "runs", "outcomes"])
                & pyracast.db.json_shape("check_retry__check_at", "string")
                & pyracast.db.json_shape("check_retry__started_at", "string")
                & pyracast.db.json_shape(
                    "check_retry__runs", "array", '$[*] ? (@.type() != "object")'
                )
                & pyracast.db.json_shape("check_retry__outcomes", "object"),
                name="methodslotjob_check_retry_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodslotjob",
            constraint=models.CheckConstraint(
                condition=models.Q(("phase__in", ["window", "catch_up"])),
                name="methodslotjob_phase_chk",
            ),
        ),
        migrations.AddField(
            model_name="methodcheck",
            name="job",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="method_forecasts.methodslotjob"
            ),
        ),
        migrations.AddConstraint(
            model_name="methodcheck",
            constraint=models.UniqueConstraint(
                fields=("job", "check_at"), name="methodcheck_job_check_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="methodcheck",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("check_at__lte", models.F("started_at")),
                    ("started_at__lte", models.F("finished_at")),
                ),
                name="methodcheck_times_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodcheck",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(pyracast.db.JsonType("runs"), "array"),
                    models.Q(
                        pyracast.db.JsonPathExists(
                            "runs", models.Value('$[*] ? (@.type() != "object")')
                        ),
                        _negated=True,
                    ),
                ),
                name="methodcheck_runs_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodcheck",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(pyracast.db.JsonType("issued"), "array"),
                    models.Q(
                        pyracast.db.JsonPathExists(
                            "issued", models.Value('$[*] ? (@.type() != "object")')
                        ),
                        _negated=True,
                    ),
                ),
                name="methodcheck_issued_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodcheck",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(pyracast.db.JsonType("late_days"), "array"),
                    models.Q(
                        pyracast.db.JsonPathExists(
                            "late_days", models.Value('$[*] ? (@.type() != "string")')
                        ),
                        _negated=True,
                    ),
                ),
                name="methodcheck_late_days_chk",
            ),
        ),
        *schema_objects.operations("method_forecasts", "0004_morning_checks"),
    ]

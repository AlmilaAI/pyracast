from typing import ClassVar

import django.db.models.deletion
import django.db.models.lookups
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

import pyracast.db


class Migration(migrations.Migration):
    initial = True

    dependencies: ClassVar = [
        ("hosted_weather", "0001_initial"),
        ("plants", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="MethodSlotJob",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("slot_at", models.DateTimeField()),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("running", "Running"),
                            ("retry", "Retry"),
                            ("succeeded", "Succeeded"),
                            ("no_new_run", "No new run"),
                            ("failed", "Failed"),
                            ("stale", "Stale"),
                        ],
                        default="pending",
                        max_length=10,
                    ),
                ),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                (
                    "phase",
                    models.CharField(
                        choices=[
                            ("window", "Window"),
                            ("catch_up", "Catch-up"),
                            ("shadow", "Shadow"),
                        ],
                        default="window",
                        max_length=8,
                    ),
                ),
                ("requests_blocked_until", models.DateTimeField(null=True)),
                ("key_refused", models.BooleanField(default=False)),
                ("check_retry", models.JSONField(null=True)),
                ("started_check_at", models.DateTimeField(null=True)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                ("available_at", models.DateTimeField()),
                ("last_error", models.CharField(blank=True, default="", max_length=100)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("finished_at", models.DateTimeField(null=True)),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
            ],
        ),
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
                (
                    "job",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="method_forecasts.methodslotjob",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="RetrospectiveRequest",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "origin",
                    models.CharField(
                        choices=[("manual", "Manual"), ("automatic", "Automatic")],
                        db_default="manual",
                        default="manual",
                        max_length=9,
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
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "capacity",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plantcapacity"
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
                (
                    "withdrawal",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="retrospective_requests",
                        to="hosted_weather.hostedrunwithdrawal",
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
                ("replaces_issue_id", models.BigIntegerField(null=True)),
                (
                    "replacement_key",
                    models.CharField(blank=True, db_default="", default="", max_length=64),
                ),
                (
                    "outcome",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("computed", "Computed"),
                            ("replaced", "Replaced"),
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
                ("dispatched_at", models.DateTimeField(null=True)),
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
        migrations.AddIndex(
            model_name="methodslotjob",
            index=models.Index(fields=["status", "available_at"], name="methodslotjob_due_idx"),
        ),
        migrations.AddConstraint(
            model_name="methodslotjob",
            constraint=models.UniqueConstraint(
                fields=("plant", "slot_at"), name="methodslotjob_plant_slot_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="methodslotjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "status__in",
                        [
                            "pending",
                            "running",
                            "retry",
                            "succeeded",
                            "no_new_run",
                            "failed",
                            "stale",
                        ],
                    )
                ),
                name="methodslotjob_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodslotjob",
            constraint=models.CheckConstraint(
                condition=models.Q(("phase__in", ["window", "catch_up", "shadow"])),
                name="methodslotjob_phase_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodslotjob",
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
                name="methodslotjob_lease_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodslotjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(pyracast.db.JsonType("check_retry"), "object"),
                    (
                        "check_retry__has_keys",
                        [
                            "check_at",
                            "started_at",
                            "snapshot_at",
                            "weather_ids",
                            "runs",
                            "outcomes",
                        ],
                    ),
                    django.db.models.lookups.Exact(
                        pyracast.db.JsonType("check_retry__check_at"), "string"
                    ),
                    django.db.models.lookups.Exact(
                        pyracast.db.JsonType("check_retry__started_at"), "string"
                    ),
                    django.db.models.lookups.Exact(
                        pyracast.db.JsonType("check_retry__snapshot_at"), "string"
                    ),
                    django.db.models.lookups.Exact(
                        pyracast.db.JsonType("check_retry__weather_ids"), "array"
                    ),
                    models.Q(
                        pyracast.db.JsonPathExists(
                            "check_retry__weather_ids",
                            models.Value('$[*] ? (@.type() != "number")'),
                        ),
                        _negated=True,
                    ),
                    django.db.models.lookups.Exact(
                        pyracast.db.JsonType("check_retry__runs"), "array"
                    ),
                    models.Q(
                        pyracast.db.JsonPathExists(
                            "check_retry__runs", models.Value('$[*] ? (@.type() != "object")')
                        ),
                        _negated=True,
                    ),
                    django.db.models.lookups.Exact(
                        pyracast.db.JsonType("check_retry__outcomes"), "object"
                    ),
                ),
                name="methodslotjob_check_retry_chk",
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
                condition=models.Q(("origin__in", ["manual", "automatic"])),
                name="retrospectiverequest_origin_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="retrospectiverequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("withdrawal__isnull", True), ("origin", "manual"), _connector="OR"
                ),
                name="retrospectiverequest_withdrawal_origin_chk",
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
            model_name="retrospectiverequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(pyracast.db.JsonType("times"), "array"),
                    models.Q(
                        pyracast.db.JsonPathExists(
                            "times",
                            models.Value(
                                'strict $[*] ? (@.type() != "string" || !(@ like_regex "^([01][0-9]|2[0-3]):[0-5][0-9]$"))'  # noqa: E501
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
                    ("outcome__in", ["", "computed", "replaced", "already_there", "not_computed"])
                ),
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
                    ("dispatched_at__isnull", True),
                    models.Q(("status", "done"), _negated=True),
                    _connector="OR",
                ),
                name="retrospectiveunit_dispatch_chk",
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
                            "undeclared_array_direction",
                            "unsupported_export_limit",
                            "missing_inverter_capacity",
                            "unsupported_site_equipment",
                            "facts_incomplete",
                            "method_error",
                            "attempts_exhausted",
                            "delivery_protected",
                            "superseded_inputs",
                            "invalid_evidence",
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
        migrations.RunSQL(
            [
                """
ALTER TABLE method_forecasts_retrospectiverequest
    ADD CONSTRAINT retrospectiverequest_facts_plant_fk
    FOREIGN KEY (facts_id, plant_id)
    REFERENCES plants_plantmethodfacts (id, plant_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
ALTER TABLE method_forecasts_retrospectiverequest
    ADD CONSTRAINT retrospectiverequest_capacity_plant_fk
    FOREIGN KEY (capacity_id, plant_id)
    REFERENCES plants_plantcapacity (id, plant_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
CREATE FUNCTION refuse_forecasts_methodcheck_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Recorded forecast checks are immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER forecasts_methodcheck_immutable
    BEFORE UPDATE ON method_forecasts_methodcheck
    FOR EACH ROW EXECUTE FUNCTION refuse_forecasts_methodcheck_update()
""",
            ]
        ),
    ]

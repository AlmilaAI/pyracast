from typing import ClassVar

import django.contrib.postgres.fields
import django.db.models.deletion
import django.db.models.lookups
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

import pyracast.db


class Migration(migrations.Migration):
    initial = True

    dependencies: ClassVar = [
        ("accounts", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="Region",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("name", models.CharField(max_length=200)),
                ("latitude", models.FloatField()),
                ("longitude", models.FloatField()),
                ("timezone", models.CharField(max_length=100)),
                ("revision", models.PositiveIntegerField(default=1)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "In review"),
                            ("approved", "Approved"),
                            ("suspended", "Suspended"),
                            ("rejected", "Not approved"),
                        ],
                        default="pending",
                        max_length=20,
                    ),
                ),
                ("approved_revision", models.PositiveIntegerField(null=True)),
                ("approved_at", models.DateTimeField(null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("delivery_ends_at", models.DateTimeField(null=True)),
                ("deleted_at", models.DateTimeField(db_index=True, null=True)),
                ("purge_started_at", models.DateTimeField(null=True)),
                ("purge_warning_sent_at", models.DateTimeField(null=True)),
                ("purge_not_before", models.DateTimeField(null=True)),
                (
                    "purge_plant_ids",
                    django.contrib.postgres.fields.ArrayField(
                        base_field=models.BigIntegerField(), null=True
                    ),
                ),
                (
                    "tenant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="accounts.tenant"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="AuditEvent",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "action",
                    models.CharField(
                        choices=[
                            ("region_created", "Plant sent for approval"),
                            ("region_renamed", "Plant renamed"),
                            ("location_change_requested", "Location change requested"),
                            ("location_change_approved", "Location change approved"),
                            ("location_change_rejected", "Location change rejected"),
                            ("location_change_withdrawn", "Location change withdrawn"),
                            (
                                "location_change_rebased",
                                "Location change request moved to the new revision",
                            ),
                            ("region_approved", "Plant approved"),
                            ("region_rejected", "Plant not approved"),
                            ("region_suspended", "Plant suspended"),
                            ("region_resubmitted", "Plant sent for approval again"),
                            ("region_trashed", "Plant moved to recycle bin"),
                            ("region_restored", "Plant restored"),
                            ("reminder_schedule_updated", "Forecast email updated"),
                            ("delivery_ended", "Forecast delivery turned off"),
                            ("delivery_resumed", "Forecast delivery turned on again"),
                        ],
                        max_length=40,
                    ),
                ),
                ("revision", models.PositiveIntegerField()),
                ("details", models.JSONField(default=dict)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "actor",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
                    ),
                ),
                (
                    "region",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="regions.region"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="RegionLocationChangeRequest",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("base_revision", models.PositiveIntegerField()),
                ("latitude", models.FloatField()),
                ("longitude", models.FloatField()),
                ("timezone", models.CharField(max_length=100)),
                ("reason", models.CharField(blank=True, max_length=1000)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "In review"),
                            ("approved", "Approved"),
                            ("rejected", "Rejected"),
                            ("withdrawn", "Withdrawn"),
                        ],
                        default="pending",
                        max_length=20,
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("reviewed_at", models.DateTimeField(null=True)),
                ("decision_reason", models.CharField(blank=True, default="", max_length=500)),
                (
                    "region",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, to="regions.region"
                    ),
                ),
                (
                    "requested_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="region_location_requests",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "reviewed_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="reviewed_region_location_requests",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
        ),
        migrations.AddConstraint(
            model_name="region",
            constraint=models.UniqueConstraint(
                models.F("tenant"),
                models.Func(
                    models.F("latitude"),
                    output_field=models.DecimalField(decimal_places=6, max_digits=10),
                    template="ROUND((%(expressions)s)::numeric, 6)",
                ),
                models.Func(
                    models.F("longitude"),
                    output_field=models.DecimalField(decimal_places=6, max_digits=10),
                    template="ROUND((%(expressions)s)::numeric, 6)",
                ),
                condition=models.Q(("deleted_at__isnull", True)),
                name="region_tenant_location_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="region",
            constraint=models.CheckConstraint(
                condition=models.Q(("latitude__gte", -90), ("latitude__lte", 90)),
                name="region_latitude_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="region",
            constraint=models.CheckConstraint(
                condition=models.Q(("longitude__gte", -180), ("longitude__lte", 180)),
                name="region_longitude_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="region",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("status__in", ["pending", "approved", "suspended", "rejected"])
                ),
                name="region_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="region",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("status", "approved"), _negated=True),
                    models.Q(("approved_at__isnull", False), ("approved_revision__isnull", False)),
                    _connector="OR",
                ),
                name="region_status_approved_revision_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="region",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("purge_plant_ids__isnull", True), ("purge_started_at__isnull", True)),
                    models.Q(
                        ("purge_plant_ids__isnull", False), ("purge_started_at__isnull", False)
                    ),
                    _connector="OR",
                ),
                name="region_purge_found_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="region",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("purge_not_before__isnull", True),
                    ("deleted_at__isnull", False),
                    _connector="OR",
                ),
                name="region_purge_not_before_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="auditevent",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "action__in",
                        [
                            "region_created",
                            "region_renamed",
                            "location_change_requested",
                            "location_change_approved",
                            "location_change_rejected",
                            "location_change_withdrawn",
                            "location_change_rebased",
                            "region_approved",
                            "region_rejected",
                            "region_suspended",
                            "region_resubmitted",
                            "region_trashed",
                            "region_restored",
                            "reminder_schedule_updated",
                            "delivery_ended",
                            "delivery_resumed",
                        ],
                    )
                ),
                name="auditevent_action_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="auditevent",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(pyracast.db.JsonType("details"), "object")
                ),
                name="auditevent_details_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="regionlocationchangerequest",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status", "pending")),
                fields=("region",),
                name="regionlocationchangerequest_region_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="regionlocationchangerequest",
            constraint=models.CheckConstraint(
                condition=models.Q(("latitude__gte", -90), ("latitude__lte", 90)),
                name="regionlocationchangerequest_latitude_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="regionlocationchangerequest",
            constraint=models.CheckConstraint(
                condition=models.Q(("longitude__gte", -180), ("longitude__lte", 180)),
                name="regionlocationchangerequest_longitude_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="regionlocationchangerequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("decision_reason", ""),
                        ("reviewed_at__isnull", True),
                        ("reviewed_by__isnull", True),
                        ("status", "pending"),
                    ),
                    models.Q(
                        ("decision_reason", ""),
                        ("reviewed_at__isnull", False),
                        ("reviewed_by__isnull", True),
                        ("status", "withdrawn"),
                    ),
                    models.Q(
                        ("reviewed_at__isnull", False),
                        ("reviewed_by__isnull", False),
                        ("status__in", ("approved", "rejected")),
                    ),
                    _connector="OR",
                ),
                name="regionlocationchangerequest_review_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="regionlocationchangerequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("status__in", ["pending", "approved", "rejected", "withdrawn"])
                ),
                name="regionlocationchangerequest_status_chk",
            ),
        ),
    ]

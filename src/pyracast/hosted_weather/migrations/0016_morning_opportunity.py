from typing import ClassVar

import django.db.models.lookups
import django.utils.timezone
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

import pyracast.db
from pyracast import schema_objects


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("hosted_weather", "0015_weather_withdrawals"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="MorningOpportunity",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("latitude", models.DecimalField(decimal_places=2, max_digits=5)),
                ("longitude", models.DecimalField(decimal_places=2, max_digits=5)),
                (
                    "mode",
                    models.CharField(choices=[("paid", "paid"), ("free", "free")], max_length=4),
                ),
                ("feed_contract_sha256", models.CharField(max_length=64)),
                ("timezone", models.CharField(max_length=64)),
                ("reference_at", models.DateTimeField()),
                ("check_at", models.DateTimeField()),
                ("available_at", models.DateTimeField()),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("running", "Running"),
                            ("sealed", "Sealed"),
                            ("superseded", "Superseded"),
                        ],
                        default="pending",
                        max_length=10,
                    ),
                ),
                ("attempts", models.PositiveIntegerField(default=0)),
                ("paid_budget_spent", models.BooleanField(default=False)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                ("started_at", models.DateTimeField(null=True)),
                ("snapshot_at", models.DateTimeField(null=True)),
                ("sealed_at", models.DateTimeField(null=True)),
                ("weather_ids", models.JSONField(null=True)),
                ("runs", models.JSONField(null=True)),
                ("outcomes", models.JSONField(null=True)),
                ("key_refused", models.BooleanField(default=False)),
                ("blocked_until", models.DateTimeField(null=True)),
                ("all_gates_settled", models.BooleanField(null=True)),
            ],
            options={
                "abstract": False,
                "indexes": [
                    models.Index(
                        fields=["status", "available_at"], name="morningopportunity_due_idx"
                    ),
                    models.Index(
                        fields=[
                            "latitude",
                            "longitude",
                            "mode",
                            "feed_contract_sha256",
                            "reference_at",
                        ],
                        name="morningopportunity_ref_idx",
                    ),
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("mode__in", ["paid", "free"])),
                        name="morningopportunity_mode_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("latitude__range", (-90, 90)), ("longitude__range", (-180, 180))
                        ),
                        name="morningopportunity_point_chk",
                    ),
                    models.UniqueConstraint(
                        fields=(
                            "latitude",
                            "longitude",
                            "mode",
                            "feed_contract_sha256",
                            "reference_at",
                            "check_at",
                        ),
                        name="morningopportunity_key_uniq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("status__in", ["pending", "running", "sealed", "superseded"])
                        ),
                        name="morningopportunity_status_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("feed_contract_sha256__regex", "^[0-9a-f]{64}$")),
                        name="morningopportunity_feed_contract_sha256_chk",
                    ),
                    models.CheckConstraint(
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
                        name="morningopportunity_lease_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("available_at", models.F("check_at")),
                            ("check_at__lte", models.F("started_at")),
                            ("reference_at__lte", models.F("check_at")),
                            ("snapshot_at__lte", models.F("sealed_at")),
                            ("started_at__lte", models.F("snapshot_at")),
                        ),
                        name="morningopportunity_times_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("all_gates_settled__isnull", False),
                                ("outcomes__isnull", False),
                                ("runs__isnull", False),
                                ("sealed_at__isnull", False),
                                ("snapshot_at__isnull", False),
                                ("started_at__isnull", False),
                                ("status", "sealed"),
                                ("weather_ids__isnull", False),
                                models.Q(
                                    models.Q(("attempts__gte", 1), ("paid_budget_spent", True)),
                                    models.Q(("attempts", 0), ("paid_budget_spent", False)),
                                    _connector="OR",
                                ),
                            ),
                            models.Q(
                                ("all_gates_settled__isnull", True),
                                ("blocked_until__isnull", True),
                                ("key_refused", False),
                                ("outcomes__isnull", True),
                                ("runs__isnull", True),
                                ("sealed_at__isnull", True),
                                ("snapshot_at__isnull", True),
                                ("weather_ids__isnull", True),
                                models.Q(
                                    models.Q(
                                        ("attempts__gte", 1),
                                        ("paid_budget_spent", True),
                                        ("started_at__isnull", False),
                                        ("status", "running"),
                                    ),
                                    models.Q(
                                        ("attempts", 0),
                                        ("paid_budget_spent", False),
                                        ("started_at__isnull", True),
                                        ("status__in", ["pending", "superseded"]),
                                    ),
                                    _connector="OR",
                                ),
                            ),
                            _connector="OR",
                        ),
                        name="morningopportunity_state_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("status", "sealed"), _negated=True),
                            models.Q(
                                django.db.models.lookups.Exact(
                                    pyracast.db.JsonType("weather_ids"), "array"
                                ),
                                models.Q(
                                    pyracast.db.JsonPathExists(
                                        "weather_ids", models.Value('$[*] ? (@.type() != "number")')
                                    ),
                                    _negated=True,
                                ),
                                django.db.models.lookups.Exact(
                                    pyracast.db.JsonType("runs"), "array"
                                ),
                                models.Q(
                                    pyracast.db.JsonPathExists(
                                        "runs", models.Value('$[*] ? (@.type() != "object")')
                                    ),
                                    _negated=True,
                                ),
                                django.db.models.lookups.Exact(
                                    pyracast.db.JsonType("outcomes"), "object"
                                ),
                            ),
                            _connector="OR",
                        ),
                        name="morningopportunity_json_chk",
                    ),
                ],
            },
        ),
        *schema_objects.operations("hosted_weather", "0016_morning_opportunity"),
    ]

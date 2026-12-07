import datetime
from typing import ClassVar

import django.db.models.deletion
import django.db.models.expressions
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast.schema_objects import operations


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("accounts", "0009_workspace_administrator_names"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="SupportVisit",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("tenant_id", models.PositiveBigIntegerField(db_index=True)),
                ("workspace", models.CharField(max_length=200)),
                ("reason", models.CharField(max_length=200)),
                ("session_digest", models.CharField(max_length=64)),
                ("started_at", models.DateTimeField()),
                ("ends_at", models.DateTimeField()),
                ("closed_at", models.DateTimeField(blank=True, null=True)),
                (
                    "closing",
                    models.CharField(
                        choices=[
                            ("left", "Left"),
                            ("expired", "Expired"),
                            ("replaced", "Replaced"),
                            ("signed_out", "Signed out"),
                            ("revoked", "Rights lost"),
                            ("joined", "Became a member"),
                        ],
                        max_length=10,
                        null=True,
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
                    ),
                ),
            ],
            options={
                "verbose_name": "Support visit",
                "verbose_name_plural": "Support visits",
            },
        ),
        migrations.CreateModel(
            name="SupportRead",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "screen",
                    models.CharField(
                        choices=[
                            ("portfolio", "Plants and settings"),
                            ("forecast", "Forecast"),
                            ("comparison", "Comparison"),
                        ],
                        max_length=10,
                    ),
                ),
                ("site_id", models.PositiveBigIntegerField(null=True)),
                ("read_at", models.DateTimeField()),
                (
                    "visit",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="reads",
                        to="accounts.supportvisit",
                    ),
                ),
            ],
        ),
        migrations.AddConstraint(
            model_name="supportvisit",
            constraint=models.UniqueConstraint(
                condition=models.Q(("closed_at__isnull", True)),
                fields=("user",),
                name="supportvisit_one_open_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="supportvisit",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("ends_at__gt", models.F("started_at")),
                    (
                        "ends_at__lte",
                        django.db.models.expressions.CombinedExpression(
                            models.F("started_at"),
                            "+",
                            models.Value(datetime.timedelta(seconds=1800)),
                        ),
                    ),
                ),
                name="supportvisit_window_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="supportvisit",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("closed_at__isnull", True), ("closing__isnull", True)),
                    models.Q(
                        ("closed_at__gte", models.F("started_at")),
                        ("closed_at__isnull", False),
                        ("closed_at__lte", models.F("ends_at")),
                        ("closing__isnull", False),
                        models.Q(
                            models.Q(("closing", "expired"), _negated=True),
                            ("closed_at", models.F("ends_at")),
                            _connector="OR",
                        ),
                    ),
                    _connector="OR",
                ),
                name="supportvisit_closing_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="supportvisit",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "closing__in",
                        ["left", "expired", "replaced", "signed_out", "revoked", "joined"],
                    )
                ),
                name="supportvisit_closing_reason_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="supportvisit",
            constraint=models.CheckConstraint(
                condition=models.Q(("reason__regex", "^\\s*$"), _negated=True),
                name="supportvisit_reason_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="supportread",
            constraint=models.UniqueConstraint(
                fields=("visit", "screen", "site_id"),
                name="supportread_once_uniq",
                nulls_distinct=False,
            ),
        ),
        migrations.AddConstraint(
            model_name="supportread",
            constraint=models.CheckConstraint(
                condition=models.Q(("screen__in", ["portfolio", "forecast", "comparison"])),
                name="supportread_screen_chk",
            ),
        ),
        *operations("accounts", "0010_support_visits"),
    ]

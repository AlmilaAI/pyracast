from typing import ClassVar

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("accounts", "0015_workspace_designation_and_service_cursors"),
        ("outreach", "0001_initial"),
        ("plants", "0046_open_blend_v5_shared"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="Comparison",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("plant_name", models.CharField(max_length=200)),
                ("first_month", models.DateField()),
                ("last_month", models.DateField()),
                ("public", models.BooleanField()),
                ("statement", models.JSONField()),
                ("table", models.BinaryField()),
                ("table_name", models.CharField(max_length=80)),
                ("created_at", models.DateTimeField()),
            ],
        ),
        migrations.RemoveConstraint(
            model_name="outreachmail",
            name="outreachmail_kind_chk",
        ),
        migrations.RemoveConstraint(
            model_name="outreachmail",
            name="outreachmail_held_back_chk",
        ),
        migrations.AddField(
            model_name="outreachmail",
            name="closing",
            field=models.CharField(blank=True, default="", max_length=300),
        ),
        migrations.AlterField(
            model_name="outreachmail",
            name="held_back",
            field=models.CharField(
                blank=True,
                choices=[
                    ("stopped", "Stopped"),
                    ("refused", "Refused"),
                    ("not_of_the_firm", "Not Of The Firm"),
                    ("plant_gone", "Plant Gone"),
                    ("sender_incomplete", "Sender Incomplete"),
                    ("not_connected", "Not Connected"),
                    ("credential_refused", "Credential Refused"),
                    ("address_rejected", "Address Rejected"),
                    ("daily_limit", "Daily Limit"),
                    ("not_sent", "Not Sent"),
                    ("day_over", "Day Over"),
                    ("restored", "Restored"),
                ],
                default="",
                max_length=18,
            ),
        ),
        migrations.AlterField(
            model_name="outreachmail",
            name="kind",
            field=models.CharField(
                choices=[
                    ("own_text", "Own Text"),
                    ("comparison", "Comparison"),
                    ("table", "Table"),
                ],
                default="own_text",
                max_length=10,
            ),
        ),
        migrations.AddField(
            model_name="comparison",
            name="plant",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.SET_NULL, to="plants.plant"
            ),
        ),
        migrations.AddField(
            model_name="outreachmail",
            name="comparison",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT, to="outreach.comparison"
            ),
        ),
        migrations.AddConstraint(
            model_name="outreachmail",
            constraint=models.CheckConstraint(
                condition=models.Q(("kind__in", ["own_text", "comparison", "table"])),
                name="outreachmail_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outreachmail",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "held_back__in",
                        [
                            "",
                            "stopped",
                            "refused",
                            "not_of_the_firm",
                            "plant_gone",
                            "sender_incomplete",
                            "not_connected",
                            "credential_refused",
                            "address_rejected",
                            "daily_limit",
                            "not_sent",
                            "day_over",
                            "restored",
                        ],
                    )
                ),
                name="outreachmail_held_back_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outreachmail",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("kind", "own_text"), ("comparison__isnull", False), _connector="OR"
                ),
                name="outreachmail_comparison_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="comparison",
            constraint=models.CheckConstraint(
                condition=models.Q(("first_month__lte", models.F("last_month"))),
                name="comparison_period_chk",
            ),
        ),
    ]

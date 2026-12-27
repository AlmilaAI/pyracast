from typing import Any, ClassVar

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar[list[Any]] = [("metering", "0004_market_history_pause")]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.CreateModel(
            name="SystemDirection",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("starts_at", models.DateTimeField()),
                ("publication", models.PositiveSmallIntegerField()),
                (
                    "direction",
                    models.CharField(
                        choices=[
                            ("short", "Short"),
                            ("surplus", "Surplus"),
                            ("balanced", "Balanced"),
                        ],
                        max_length=12,
                    ),
                ),
                ("first_seen_at", models.DateTimeField()),
            ],
        ),
        migrations.RemoveConstraint(
            model_name="directoryrefresh",
            name="directoryrefresh_last_call_chk",
        ),
        migrations.RemoveConstraint(
            model_name="epiascollectionjob",
            name="epiascollectionjob_last_call_chk",
        ),
        migrations.RemoveConstraint(
            model_name="marketaccount",
            name="marketaccount_last_call_chk",
        ),
        migrations.RemoveConstraint(
            model_name="marketprice",
            name="marketprice_series_chk",
        ),
        migrations.RemoveConstraint(
            model_name="marketpricefeed",
            name="marketpricefeed_series_chk",
        ),
        migrations.RemoveConstraint(
            model_name="meterreceipt",
            name="meterreceipt_call_name_chk",
        ),
        migrations.RemoveConstraint(
            model_name="meterrequirement",
            name="meterrequirement_last_call_chk",
        ),
        migrations.RemoveConstraint(
            model_name="schedulediscoveryjob",
            name="schedulediscoveryjob_last_call_chk",
        ),
        migrations.AddField(
            model_name="marketpricefeed",
            name="settled_month",
            field=models.DateField(null=True),
        ),
        migrations.AlterField(
            model_name="directoryrefresh",
            name="last_call",
            field=models.CharField(
                blank=True,
                choices=[
                    ("sign_in", "Sign-in"),
                    ("plant_list", "Plant list"),
                    ("units_by_plant", "Units by plant"),
                    ("units_by_org", "Units by organization"),
                    ("organization_list", "Organization list"),
                    ("unit_check", "Unit check"),
                    ("plan", "Plan"),
                    ("realtime_directory", "Realtime directory"),
                    ("settlement_directory", "Settlement directory"),
                    ("realtime_generation", "Realtime generation"),
                    ("settlement_injection", "Settlement injection"),
                    ("day_ahead_price", "Day-ahead price"),
                    ("system_marginal", "System marginal price"),
                    ("system_direction", "System direction"),
                ],
                default="",
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name="epiascollectionjob",
            name="last_call",
            field=models.CharField(
                blank=True,
                choices=[
                    ("sign_in", "Sign-in"),
                    ("plant_list", "Plant list"),
                    ("units_by_plant", "Units by plant"),
                    ("units_by_org", "Units by organization"),
                    ("organization_list", "Organization list"),
                    ("unit_check", "Unit check"),
                    ("plan", "Plan"),
                    ("realtime_directory", "Realtime directory"),
                    ("settlement_directory", "Settlement directory"),
                    ("realtime_generation", "Realtime generation"),
                    ("settlement_injection", "Settlement injection"),
                    ("day_ahead_price", "Day-ahead price"),
                    ("system_marginal", "System marginal price"),
                    ("system_direction", "System direction"),
                ],
                default="",
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name="marketaccount",
            name="last_call",
            field=models.CharField(
                blank=True,
                choices=[
                    ("sign_in", "Sign-in"),
                    ("plant_list", "Plant list"),
                    ("units_by_plant", "Units by plant"),
                    ("units_by_org", "Units by organization"),
                    ("organization_list", "Organization list"),
                    ("unit_check", "Unit check"),
                    ("plan", "Plan"),
                    ("realtime_directory", "Realtime directory"),
                    ("settlement_directory", "Settlement directory"),
                    ("realtime_generation", "Realtime generation"),
                    ("settlement_injection", "Settlement injection"),
                    ("day_ahead_price", "Day-ahead price"),
                    ("system_marginal", "System marginal price"),
                    ("system_direction", "System direction"),
                ],
                default="",
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name="marketprice",
            name="series",
            field=models.CharField(
                choices=[
                    ("day_ahead", "Day-ahead price"),
                    ("system_marginal", "System marginal price"),
                ],
                max_length=16,
            ),
        ),
        migrations.AlterField(
            model_name="marketpricefeed",
            name="series",
            field=models.CharField(
                choices=[
                    ("day_ahead", "Day-ahead price"),
                    ("system_marginal", "System marginal price"),
                ],
                max_length=16,
            ),
        ),
        migrations.AlterField(
            model_name="meterreceipt",
            name="call_name",
            field=models.CharField(
                blank=True,
                choices=[
                    ("sign_in", "Sign-in"),
                    ("plant_list", "Plant list"),
                    ("units_by_plant", "Units by plant"),
                    ("units_by_org", "Units by organization"),
                    ("organization_list", "Organization list"),
                    ("unit_check", "Unit check"),
                    ("plan", "Plan"),
                    ("realtime_directory", "Realtime directory"),
                    ("settlement_directory", "Settlement directory"),
                    ("realtime_generation", "Realtime generation"),
                    ("settlement_injection", "Settlement injection"),
                    ("day_ahead_price", "Day-ahead price"),
                    ("system_marginal", "System marginal price"),
                    ("system_direction", "System direction"),
                ],
                default="",
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name="meterrequirement",
            name="last_call",
            field=models.CharField(
                blank=True,
                choices=[
                    ("sign_in", "Sign-in"),
                    ("plant_list", "Plant list"),
                    ("units_by_plant", "Units by plant"),
                    ("units_by_org", "Units by organization"),
                    ("organization_list", "Organization list"),
                    ("unit_check", "Unit check"),
                    ("plan", "Plan"),
                    ("realtime_directory", "Realtime directory"),
                    ("settlement_directory", "Settlement directory"),
                    ("realtime_generation", "Realtime generation"),
                    ("settlement_injection", "Settlement injection"),
                    ("day_ahead_price", "Day-ahead price"),
                    ("system_marginal", "System marginal price"),
                    ("system_direction", "System direction"),
                ],
                max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name="schedulediscoveryjob",
            name="last_call",
            field=models.CharField(
                blank=True,
                choices=[
                    ("sign_in", "Sign-in"),
                    ("plant_list", "Plant list"),
                    ("units_by_plant", "Units by plant"),
                    ("units_by_org", "Units by organization"),
                    ("organization_list", "Organization list"),
                    ("unit_check", "Unit check"),
                    ("plan", "Plan"),
                    ("realtime_directory", "Realtime directory"),
                    ("settlement_directory", "Settlement directory"),
                    ("realtime_generation", "Realtime generation"),
                    ("settlement_injection", "Settlement injection"),
                    ("day_ahead_price", "Day-ahead price"),
                    ("system_marginal", "System marginal price"),
                    ("system_direction", "System direction"),
                ],
                default="",
                max_length=20,
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryrefresh",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call__in",
                        [
                            "",
                            "sign_in",
                            "plant_list",
                            "units_by_plant",
                            "units_by_org",
                            "organization_list",
                            "unit_check",
                            "plan",
                            "realtime_directory",
                            "settlement_directory",
                            "realtime_generation",
                            "settlement_injection",
                            "day_ahead_price",
                            "system_marginal",
                            "system_direction",
                        ],
                    )
                ),
                name="directoryrefresh_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call__in",
                        [
                            "",
                            "sign_in",
                            "plant_list",
                            "units_by_plant",
                            "units_by_org",
                            "organization_list",
                            "unit_check",
                            "plan",
                            "realtime_directory",
                            "settlement_directory",
                            "realtime_generation",
                            "settlement_injection",
                            "day_ahead_price",
                            "system_marginal",
                            "system_direction",
                        ],
                    )
                ),
                name="epiascollectionjob_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="marketaccount",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call__in",
                        [
                            "",
                            "sign_in",
                            "plant_list",
                            "units_by_plant",
                            "units_by_org",
                            "organization_list",
                            "unit_check",
                            "plan",
                            "realtime_directory",
                            "settlement_directory",
                            "realtime_generation",
                            "settlement_injection",
                            "day_ahead_price",
                            "system_marginal",
                            "system_direction",
                        ],
                    )
                ),
                name="marketaccount_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="marketprice",
            constraint=models.CheckConstraint(
                condition=models.Q(("series__in", ["day_ahead", "system_marginal"])),
                name="marketprice_series_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="marketpricefeed",
            constraint=models.CheckConstraint(
                condition=models.Q(("series__in", ["day_ahead", "system_marginal"])),
                name="marketpricefeed_series_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="marketpricefeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("settled_month__isnull", True),
                    models.Q(("series", "system_marginal"), ("settled_month__day", 1)),
                    _connector="OR",
                ),
                name="marketpricefeed_settled_month_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterreceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "call_name__in",
                        [
                            "",
                            "sign_in",
                            "plant_list",
                            "units_by_plant",
                            "units_by_org",
                            "organization_list",
                            "unit_check",
                            "plan",
                            "realtime_directory",
                            "settlement_directory",
                            "realtime_generation",
                            "settlement_injection",
                            "day_ahead_price",
                            "system_marginal",
                            "system_direction",
                        ],
                    )
                ),
                name="meterreceipt_call_name_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequirement",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call__in",
                        [
                            "",
                            "sign_in",
                            "plant_list",
                            "units_by_plant",
                            "units_by_org",
                            "organization_list",
                            "unit_check",
                            "plan",
                            "realtime_directory",
                            "settlement_directory",
                            "realtime_generation",
                            "settlement_injection",
                            "day_ahead_price",
                            "system_marginal",
                            "system_direction",
                        ],
                    )
                ),
                name="meterrequirement_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulediscoveryjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call__in",
                        [
                            "",
                            "sign_in",
                            "plant_list",
                            "units_by_plant",
                            "units_by_org",
                            "organization_list",
                            "unit_check",
                            "plan",
                            "realtime_directory",
                            "settlement_directory",
                            "realtime_generation",
                            "settlement_injection",
                            "day_ahead_price",
                            "system_marginal",
                            "system_direction",
                        ],
                    )
                ),
                name="schedulediscoveryjob_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="systemdirection",
            constraint=models.CheckConstraint(
                condition=models.Q(("direction__in", ["short", "surplus", "balanced"])),
                name="systemdirection_direction_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="systemdirection",
            constraint=models.UniqueConstraint(
                fields=("starts_at", "publication"), name="systemdirection_publication_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="systemdirection",
            constraint=models.CheckConstraint(
                condition=models.Q(("publication__gte", 1)), name="systemdirection_publication_chk"
            ),
        ),
    ]

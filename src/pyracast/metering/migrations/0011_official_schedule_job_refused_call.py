from typing import ClassVar

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("metering", "0010_officialschedulejob_automatic_returns"),
    ]

    operations: ClassVar = [
        migrations.AddField(
            model_name="officialschedulejob",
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
                ],
                db_default="",
                default="",
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="officialschedulejob",
            name="last_call_status",
            field=models.CharField(blank=True, db_default="", default="", max_length=12),
        ),
        migrations.AddConstraint(
            model_name="officialschedulejob",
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
                        ],
                    )
                ),
                name="officialschedulejob_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialschedulejob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call_status__regex",
                        "^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$",
                    )
                ),
                name="officialschedulejob_last_call_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialschedulejob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("last_call", ""), ("last_call_status", "")),
                    models.Q(
                        models.Q(("last_call", ""), _negated=True),
                        models.Q(("last_call_status", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="officialschedulejob_last_call_pair_chk",
            ),
        ),
    ]

from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("hosted_weather", "0016_morning_opportunity"),
        ("plants", "0035_site_facts_validity_and_withdrawal_impacts"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="methodissue",
            name="methodissue_origin_chk",
        ),
        migrations.RemoveConstraint(
            model_name="methodissue",
            name="methodissue_retrospective_chk",
        ),
        migrations.RemoveConstraint(
            model_name="methodissue",
            name="methodissue_slot_day_uniq",
        ),
        migrations.RemoveConstraint(
            model_name="withdrawalissueimpact",
            name="withdrawalissueimpact_issue_origin_chk",
        ),
        migrations.AlterField(
            model_name="methodissue",
            name="origin",
            field=models.CharField(
                choices=[
                    ("live", "Live"),
                    ("retrospective", "Retrospective"),
                    ("shadow", "Shadow"),
                ],
                default="live",
                max_length=13,
            ),
        ),
        migrations.AlterField(
            model_name="withdrawalissueimpact",
            name="issue_origin",
            field=models.CharField(
                choices=[
                    ("live", "Live"),
                    ("retrospective", "Retrospective"),
                    ("shadow", "Shadow"),
                ],
                max_length=13,
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.UniqueConstraint(
                condition=models.Q(("origin__in", ("live", "retrospective"))),
                fields=("plant", "slot_at", "target_date"),
                name="methodissue_slot_day_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.UniqueConstraint(
                condition=models.Q(("origin", "shadow")),
                fields=("plant", "slot_at", "target_date"),
                name="methodissue_shadow_slot_day_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(("origin__in", ["live", "retrospective", "shadow"])),
                name="methodissue_origin_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("origin__in", ("live", "shadow")),
                    models.Q(("issued_at__gte", models.F("cutoff_at")), ("status", "issued")),
                    _connector="OR",
                ),
                name="methodissue_retrospective_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="withdrawalissueimpact",
            constraint=models.CheckConstraint(
                condition=models.Q(("issue_origin__in", ["live", "retrospective", "shadow"])),
                name="withdrawalissueimpact_issue_origin_chk",
            ),
        ),
    ]

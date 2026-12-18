from typing import ClassVar

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast.schema_objects import operations


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("hosted_weather", "0015_weather_withdrawals"),
        ("plants", "0034_production_import_job"),
        ("regions", "0013_region_purge_not_before"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="PlantFactsValidity",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("confirmed_at", models.DateTimeField()),
            ],
        ),
        migrations.CreateModel(
            name="WithdrawalIssueImpact",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("recorded_issue_id", models.BigIntegerField()),
                (
                    "issue_origin",
                    models.CharField(
                        choices=[("live", "Live"), ("retrospective", "Retrospective")],
                        max_length=13,
                    ),
                ),
                ("target_date", models.DateField()),
                ("slot_at", models.DateTimeField()),
                (
                    "mail_status",
                    models.CharField(
                        choices=[("sent", "Sent"), ("pending", "Pending"), ("none", "None")],
                        max_length=8,
                    ),
                ),
                (
                    "usage_kind",
                    models.CharField(
                        choices=[
                            ("target_weather", "Target"),
                            ("history_weather", "History"),
                            ("facts_source", "Facts"),
                            ("multiple", "Multiple"),
                        ],
                        max_length=16,
                    ),
                ),
            ],
        ),
        migrations.AddField(
            model_name="plantmethodfacts",
            name="effective_from",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="plantmethodfacts",
            name="reassessed_for_withdrawal",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="reassessed_facts",
                to="hosted_weather.hostedrunwithdrawal",
            ),
        ),
        migrations.AddField(
            model_name="plantmethodfacts",
            name="site_location_change",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="method_facts",
                to="regions.regionlocationchangerequest",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantmethodfacts",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("effective_from__isnull", True),
                        ("reassessed_for_withdrawal__isnull", True),
                    ),
                    models.Q(
                        ("effective_from__isnull", False),
                        ("origin", "system"),
                        ("reassessed_for_withdrawal__isnull", False),
                        models.Q(
                            ("source_run", models.F("reassessed_for_withdrawal")), _negated=True
                        ),
                    ),
                    _connector="OR",
                ),
                name="plantmethodfacts_withdrawal_scope_chk",
            ),
        ),
        migrations.AddField(
            model_name="plantfactsvalidity",
            name="facts",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="validities",
                to="plants.plantmethodfacts",
            ),
        ),
        migrations.AddField(
            model_name="plantfactsvalidity",
            name="plant",
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="plants.plant"),
        ),
        migrations.AddField(
            model_name="plantfactsvalidity",
            name="source_run",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="hosted_weather.hostedrun"
            ),
        ),
        migrations.AddField(
            model_name="plantfactsvalidity",
            name="withdrawal",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="hosted_weather.hostedrunwithdrawal"
            ),
        ),
        migrations.AddField(
            model_name="withdrawalissueimpact",
            name="plant",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="withdrawal_impacts",
                to="plants.plant",
            ),
        ),
        migrations.AddField(
            model_name="withdrawalissueimpact",
            name="withdrawal",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="issue_impacts",
                to="hosted_weather.hostedrunwithdrawal",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantfactsvalidity",
            constraint=models.UniqueConstraint(
                fields=("facts", "withdrawal"), name="plantfactsvalidity_facts_withdrawal_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantfactsvalidity",
            constraint=models.CheckConstraint(
                condition=models.Q(("source_run", models.F("withdrawal")), _negated=True),
                name="plantfactsvalidity_distinct_run_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="withdrawalissueimpact",
            constraint=models.CheckConstraint(
                condition=models.Q(("issue_origin__in", ["live", "retrospective"])),
                name="withdrawalissueimpact_issue_origin_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="withdrawalissueimpact",
            constraint=models.CheckConstraint(
                condition=models.Q(("mail_status__in", ["sent", "pending", "none"])),
                name="withdrawalissueimpact_mail_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="withdrawalissueimpact",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "usage_kind__in",
                        ["target_weather", "history_weather", "facts_source", "multiple"],
                    )
                ),
                name="withdrawalissueimpact_usage_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="withdrawalissueimpact",
            constraint=models.CheckConstraint(
                condition=models.Q(("recorded_issue_id__gt", 0)),
                name="withdrawalissueimpact_issue_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="withdrawalissueimpact",
            constraint=models.UniqueConstraint(
                fields=("withdrawal", "recorded_issue_id"),
                name="withdrawalissueimpact_withdrawal_issue_uniq",
            ),
        ),
        migrations.RunSQL(
            """
            ALTER TABLE plants_plantmethodfacts DISABLE TRIGGER plantmethodfacts_immutable;
            UPDATE plants_plantmethodfacts f
               SET site_location_change_id = (
                   SELECT c.id FROM regions_regionlocationchangerequest c
                   JOIN plants_plant p ON p.region_id = c.region_id
                   WHERE p.id = f.plant_id AND c.status = 'approved'
                     AND c.reviewed_at <= f.recorded_at
                     AND (c.latitude, c.longitude) = (f.latitude, f.longitude)
                   ORDER BY c.id DESC LIMIT 1
               );
            SET CONSTRAINTS ALL IMMEDIATE;
            ALTER TABLE plants_plantmethodfacts ENABLE TRIGGER plantmethodfacts_immutable;
            """,
            migrations.RunSQL.noop,
        ),
        *operations("plants", "0035_site_facts_validity_and_withdrawal_impacts"),
    ]

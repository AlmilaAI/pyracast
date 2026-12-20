from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

USAGES = (
    ("history_entry", "Entry"),
    ("history_repair", "Repair"),
    ("history_forward", "Forward"),
    ("morning", "Morning"),
    ("satellite", "Satellite"),
    ("satellite_backfill", "Satellite Backfill"),
    ("diagnostic", "Diagnostic"),
)
USAGE_VALUES = [value for value, _ in USAGES]


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("hosted_weather", "0016_morning_opportunity"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="weatherreceipt",
            name="weatherreceipt_usage_class_chk",
        ),
        migrations.RemoveConstraint(
            model_name="weatherreceipt",
            name="weatherreceipt_site_scoped_chk",
        ),
        migrations.RemoveConstraint(
            model_name="weatherusage",
            name="weatherusage_usage_class_chk",
        ),
        migrations.AlterField(
            model_name="weatherreceipt",
            name="usage_class",
            field=models.CharField(choices=USAGES, max_length=20),
        ),
        migrations.AlterField(
            model_name="weatherusage",
            name="usage_class",
            field=models.CharField(choices=USAGES, max_length=20),
        ),
        migrations.AddConstraint(
            model_name="weatherreceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(usage_class__in=USAGE_VALUES),
                name="weatherreceipt_usage_class_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherreceipt",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(site_scoped=False)
                    & ~models.Q(usage_class__in=("satellite", "satellite_backfill"))
                    & ~models.Q(endpoint="satellite")
                )
                | (
                    models.Q(
                        attempt__isnull=True,
                        charge_bucket="",
                        debit_month__isnull=True,
                        endpoint="satellite",
                        exchange_kind="satellite",
                        point_latitude__isnull=True,
                        point_longitude__isnull=True,
                        point_mode="",
                        site_scoped=True,
                    )
                    & (
                        models.Q(purpose="outage_scan", usage_class="satellite")
                        | models.Q(purpose="outage_backfill", usage_class="satellite_backfill")
                    )
                    & (
                        models.Q(status__in=("reserved", "armed"))
                        | models.Q(
                            armed_at__isnull=True,
                            expires_at__isnull=True,
                            processing_released_at__isnull=True,
                            refunded_at__isnull=True,
                            reserved_at__isnull=True,
                            settled_at__isnull=True,
                            weight_reconciled_at__isnull=True,
                        )
                    )
                ),
                name="weatherreceipt_site_scoped_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherusage",
            constraint=models.CheckConstraint(
                condition=models.Q(usage_class__in=USAGE_VALUES),
                name="weatherusage_usage_class_chk",
            ),
        ),
    ]

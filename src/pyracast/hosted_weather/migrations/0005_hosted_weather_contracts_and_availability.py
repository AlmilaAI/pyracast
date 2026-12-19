from typing import ClassVar

import django.db.models.deletion
import django.db.models.functions.comparison
import django.db.models.lookups
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast import schema_objects


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("hosted_weather", "0004_weather_history_rechecks"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="HostedRunAvailability",
            fields=[
                (
                    "run",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.DO_NOTHING,
                        primary_key=True,
                        related_name="availability",
                        serialize=False,
                        to="hosted_weather.hostedrun",
                    ),
                ),
                ("available_at", models.DateTimeField(db_index=True)),
            ],
        ),
        migrations.CreateModel(
            name="HostedRunEvidence",
            fields=[
                (
                    "run",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.DO_NOTHING,
                        primary_key=True,
                        related_name="evidence",
                        serialize=False,
                        to="hosted_weather.hostedrun",
                    ),
                ),
                ("contract_version", models.PositiveSmallIntegerField()),
                ("contract_sha256", models.CharField(db_index=True, max_length=64)),
                ("contract", models.JSONField()),
                ("domain_evidence", models.JSONField()),
                ("provenance_sha256", models.CharField(max_length=64)),
                ("received_at", models.DateTimeField(null=True)),
                ("legacy", models.BooleanField(default=False)),
                ("ghi_mask", models.CharField(max_length=18)),
                ("dni_mask", models.CharField(max_length=18)),
                ("dhi_mask", models.CharField(max_length=18)),
                ("temperature_2m_mask", models.CharField(max_length=18)),
                ("wind_speed_10m_mask", models.CharField(max_length=18)),
            ],
        ),
        migrations.RemoveConstraint(
            model_name="hostedrunrecheck",
            name="hostedrunrecheck_key_uniq",
        ),
        migrations.AddField(
            model_name="hostedrunrecheck",
            name="contract_sha256",
            field=models.CharField(max_length=64, null=True),
        ),
        migrations.AddIndex(
            model_name="hostedrun",
            index=models.Index(
                fields=["latitude", "longitude", "mode", "first_hour"],
                name="hostedrun_point_mode_hour_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunrecheck",
            constraint=models.CheckConstraint(
                condition=models.Q(("contract_sha256__regex", "^[0-9a-f]{64}$")),
                name="hostedrunrecheck_contract_sha256_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunrecheck",
            constraint=models.UniqueConstraint(
                fields=(
                    "latitude",
                    "longitude",
                    "mode",
                    "model",
                    "kind",
                    "first_hour",
                    "contract_sha256",
                ),
                name="hostedrunrecheck_key_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("contract_sha256__regex", "^[0-9a-f]{64}$")),
                name="hostedrunevidence_contract_sha256_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("provenance_sha256__regex", "^[0-9a-f]{64}$")),
                name="hostedrunevidence_provenance_sha256_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("contract_version__gte", 1)),
                name="hostedrunevidence_version_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("legacy", True), ("received_at__isnull", True)),
                    models.Q(("legacy", False), ("received_at__isnull", False)),
                    _connector="OR",
                ),
                name="hostedrunevidence_receipt_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.IContains(
                        django.db.models.functions.comparison.Cast("contract", models.TextField()),
                        "apikey",
                    ),
                    _negated=True,
                ),
                name="hostedrunevidence_contract_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.IContains(
                        django.db.models.functions.comparison.Cast(
                            "domain_evidence", models.TextField()
                        ),
                        "apikey",
                    ),
                    _negated=True,
                ),
                name="hostedrunevidence_domain_evidence_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("ghi_mask__regex", "^([0-9a-f]{6}|[0-9a-f]{18})$")),
                name="hostedrunevidence_ghi_mask_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("dni_mask__regex", "^([0-9a-f]{6}|[0-9a-f]{18})$")),
                name="hostedrunevidence_dni_mask_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("dhi_mask__regex", "^([0-9a-f]{6}|[0-9a-f]{18})$")),
                name="hostedrunevidence_dhi_mask_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("temperature_2m_mask__regex", "^([0-9a-f]{6}|[0-9a-f]{18})$")),
                name="hostedrunevidence_temperature_2m_mask_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("wind_speed_10m_mask__regex", "^([0-9a-f]{6}|[0-9a-f]{18})$")),
                name="hostedrunevidence_wind_speed_10m_mask_chk",
            ),
        ),
        *schema_objects.operations(
            "hosted_weather", "0005_hosted_weather_contracts_and_availability"
        ),
        migrations.AlterField(
            model_name="hostedrunrecheck",
            name="contract_sha256",
            field=models.CharField(max_length=64),
        ),
    ]

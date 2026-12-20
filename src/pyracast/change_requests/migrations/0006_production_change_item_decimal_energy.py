from decimal import Decimal
from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("change_requests", "0005_outage_effect"),
        ("plants", "0037_production_observation_decimal_energy"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="productionchangeitem",
            name="productionchangeitem_energy_mwh_chk",
        ),
        migrations.RemoveConstraint(
            model_name="productionchangeitem",
            name="productionchangeitem_baseline_energy_mwh_chk",
        ),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    # PostgreSQL double::numeric truncates to 15 significant digits; casting via
                    # text with extra_float_digits > 0 emits float8out's shortest exact decimal
                    # (matching repr/Decimal ingestion) regardless of session defaults.
                    sql=[
                        "SET LOCAL extra_float_digits = 3",
                        (
                            'ALTER TABLE "change_requests_productionchangeitem" '
                            'ALTER COLUMN "energy_mwh" TYPE numeric(15, 6) '
                            'USING round(("energy_mwh"::text)::numeric, 6), '
                            'ALTER COLUMN "baseline_energy_mwh" TYPE numeric(15, 6) '
                            'USING round(("baseline_energy_mwh"::text)::numeric, 6)'
                        ),
                    ],
                    reverse_sql=(
                        'ALTER TABLE "change_requests_productionchangeitem" '
                        'ALTER COLUMN "energy_mwh" TYPE double precision '
                        'USING "energy_mwh"::double precision, '
                        'ALTER COLUMN "baseline_energy_mwh" TYPE double precision '
                        'USING "baseline_energy_mwh"::double precision'
                    ),
                ),
            ],
            state_operations=[
                migrations.AlterField(
                    model_name="productionchangeitem",
                    name="energy_mwh",
                    field=models.DecimalField(decimal_places=6, max_digits=15),
                ),
                migrations.AlterField(
                    model_name="productionchangeitem",
                    name="baseline_energy_mwh",
                    field=models.DecimalField(decimal_places=6, max_digits=15, null=True),
                ),
            ],
        ),
        migrations.AddConstraint(
            model_name="productionchangeitem",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("energy_mwh__gte", 0), ("energy_mwh__lt", Decimal("1000000000"))
                ),
                name="productionchangeitem_energy_mwh_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionchangeitem",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("baseline_energy_mwh__isnull", True),
                    models.Q(
                        ("baseline_energy_mwh__gte", 0),
                        ("baseline_energy_mwh__lt", Decimal("1000000000")),
                    ),
                    _connector="OR",
                ),
                name="productionchangeitem_baseline_energy_mwh_chk",
            ),
        ),
    ]

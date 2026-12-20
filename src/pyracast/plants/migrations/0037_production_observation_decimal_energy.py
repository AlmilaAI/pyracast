from decimal import Decimal
from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("plants", "0036_shadow_method_issues"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="productionobservation",
            name="productionobservation_energy_mwh_chk",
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
                            'ALTER TABLE "plants_productionobservation" '
                            'ALTER COLUMN "energy_mwh" TYPE numeric(15, 6) '
                            'USING round(("energy_mwh"::text)::numeric, 6)'
                        ),
                    ],
                    reverse_sql=(
                        'ALTER TABLE "plants_productionobservation" '
                        'ALTER COLUMN "energy_mwh" TYPE double precision '
                        'USING "energy_mwh"::double precision'
                    ),
                ),
            ],
            state_operations=[
                migrations.AlterField(
                    model_name="productionobservation",
                    name="energy_mwh",
                    field=models.DecimalField(decimal_places=6, max_digits=15),
                ),
            ],
        ),
        migrations.AddConstraint(
            model_name="productionobservation",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("energy_mwh__gte", 0), ("energy_mwh__lt", Decimal("1000000000"))
                ),
                name="productionobservation_energy_mwh_chk",
            ),
        ),
    ]

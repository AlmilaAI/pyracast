from typing import ClassVar

from django.db import migrations


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("plants", "0001_initial"),
    ]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        # Until many plants report production, PostgreSQL assumes every plant owns the whole
        # table and scans it per listed plant instead of using the index.
        migrations.RunSQL(
            sql=[
                (
                    "ALTER TABLE plants_productionobservation"
                    " ALTER COLUMN plant_id SET (n_distinct = 200)"
                ),
                "ANALYZE plants_productionobservation",
            ],
            reverse_sql=[
                (
                    "ALTER TABLE plants_productionobservation"
                    " ALTER COLUMN plant_id RESET (n_distinct)"
                ),
                "ANALYZE plants_productionobservation",
            ],
        ),
    ]

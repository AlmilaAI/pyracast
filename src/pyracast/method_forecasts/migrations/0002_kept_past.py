from typing import ClassVar

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("method_forecasts", "0001_initial"),
        ("plants", "0002_productionobservation_plant_n_distinct"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="KeptPast",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("target_date", models.DateField()),
                ("members", models.BinaryField()),
                ("prepared_at", models.DateTimeField(null=True)),
                ("last_read", models.DateField(null=True)),
                ("build", models.BinaryField(default=bytes)),
                ("inputs", models.BinaryField(default=bytes)),
                ("selection", models.BinaryField(default=bytes)),
                ("body", models.BinaryField(default=bytes)),
                ("due_at", models.DateTimeField(null=True)),
                ("dispatched_at", models.DateTimeField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                (
                    "plant",
                    models.ForeignKey(
                        db_constraint=False,
                        on_delete=django.db.models.deletion.DO_NOTHING,
                        to="plants.plant",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("plant", "target_date", "members"), name="keptpast_day_members_uniq"
                    )
                ],
            },
        ),
        migrations.RunSQL(
            "ALTER TABLE method_forecasts_keptpast SET UNLOGGED;"
            "ALTER TABLE method_forecasts_keptpast ADD CONSTRAINT keptpast_plant_fk "
            "FOREIGN KEY (plant_id) REFERENCES plants_plant(id) ON DELETE CASCADE"
        ),
    ]

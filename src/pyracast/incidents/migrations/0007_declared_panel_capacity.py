from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("incidents", "0006_outage_reference_selection"),
        ("plants", "0017_plant_capacity"),
    ]
    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="plantincident", name="declared_dc_mw", field=models.FloatField(null=True)
        ),
        migrations.RunSQL(
            [
                """UPDATE incidents_plantincident AS incident
                   SET declared_dc_mw = configuration.dc_capacity_mw
                  FROM plants_plantconfiguration AS configuration
                 WHERE configuration.id = incident.declared_configuration_id""",
                """UPDATE incidents_incidentrevision AS revision
                   SET snapshot = jsonb_set(
                       revision.snapshot, '{declared_dc_mw}', to_jsonb(configuration.dc_capacity_mw)
                   )
                  FROM plants_plantconfiguration AS configuration
                 WHERE configuration.id =
                       (revision.snapshot->>'declared_configuration_id')::bigint""",
                "SET CONSTRAINTS ALL IMMEDIATE",
            ],
            migrations.RunSQL.noop,
        ),
        migrations.AlterField(
            model_name="plantincident", name="declared_dc_mw", field=models.FloatField()
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.CheckConstraint(
                condition=models.Q(declared_dc_mw__gt=0, declared_dc_mw__lt=float("inf")),
                name="plantincident_declared_dc_mw_chk",
            ),
        ),
    ]

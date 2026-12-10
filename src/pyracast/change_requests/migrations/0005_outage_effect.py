from typing import ClassVar

import django.contrib.postgres.fields
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

WHOLE_PLANT = ("plant_stopped", "unknown")
EDITS = ("create", "update")
EFFECTS = [
    ("plant_stopped", "Plant stopped"),
    ("stations_out", "Inverter stations out"),
    ("reduced_capacity", "Less panel capacity in service"),
    ("unknown", "Effect unknown"),
]


class Migration(migrations.Migration):
    """`incidents` 0009 refused every proposal outside the exact mapping, so the update below
    meets only blank resolutions and cancellations, unknown effects and stops."""

    dependencies: ClassVar = [
        ("change_requests", "0004_schema_naming_convention"),
        ("incidents", "0009_outage_effect"),
    ]
    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="incidentchange",
            name="effect",
            field=models.CharField(blank=True, choices=EFFECTS, max_length=20, default=""),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="incidentchange",
            name="stations_out",
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.PositiveSmallIntegerField(), default=list, size=None
            ),
        ),
        migrations.RunSQL(
            [
                """UPDATE change_requests_incidentchange
                   SET effect = CASE
                         WHEN action IN ('resolve', 'cancel') THEN ''
                         WHEN available_dc_mw IS NULL AND available_inverter_mw IS NULL
                              AND available_export_mw IS NULL THEN 'unknown'
                         ELSE 'plant_stopped' END,
                       available_dc_mw = NULL""",
                "SET CONSTRAINTS ALL IMMEDIATE",
            ],
            migrations.RunSQL.noop,
        ),
        migrations.RemoveConstraint(
            model_name="incidentchange", name="incidentchange_available_dc_mw_chk"
        ),
        migrations.RemoveConstraint(
            model_name="incidentchange", name="incidentchange_available_inverter_mw_chk"
        ),
        migrations.RemoveConstraint(
            model_name="incidentchange", name="incidentchange_available_export_mw_chk"
        ),
        migrations.RemoveField(model_name="incidentchange", name="available_inverter_mw"),
        migrations.RemoveField(model_name="incidentchange", name="available_export_mw"),
        migrations.AddConstraint(
            model_name="incidentchange",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    effect__in=["", "plant_stopped", "stations_out", "reduced_capacity", "unknown"]
                ),
                name="incidentchange_effect_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="incidentchange",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    action__in=("resolve", "cancel"),
                    effect="",
                    stations_out=[],
                    available_dc_mw__isnull=True,
                )
                | models.Q(action__in=EDITS)
                & (
                    (
                        models.Q(effect="stations_out")
                        & ~models.Q(stations_out=[])
                        & models.Q(available_dc_mw__isnull=True)
                    )
                    | models.Q(
                        models.Q(stations_out=[]),
                        effect="reduced_capacity",
                        available_dc_mw__isnull=False,
                        available_dc_mw__gt=0,
                        available_dc_mw__lt=float("inf"),
                    )
                    | models.Q(
                        models.Q(stations_out=[]),
                        models.Q(available_dc_mw__isnull=True),
                        effect__in=WHOLE_PLANT,
                    )
                ),
                name="incidentchange_effect_shape_chk",
            ),
        ),
    ]

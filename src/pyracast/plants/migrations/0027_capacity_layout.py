from decimal import Decimal
from typing import Any, ClassVar

import django.db.models.deletion
from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

import pyracast.db
from pyracast.schema_objects import operations

METHOD_ISSUE_STATUSES = [
    ("issued", "Issued"),
    ("too_few_members", "Too few members"),
    ("short_meter_history", "Short meter history"),
    ("short_analog_history", "Short analog history"),
    ("missing_hours", "Missing hours"),
    ("no_configuration", "No configuration"),
    ("unsupported_mounting", "Unsupported mounting"),
    ("unsupported_export_limit", "Unsupported export limit"),
    ("unsupported_site_equipment", "Unsupported site equipment"),
    ("facts_incomplete", "Incomplete plant facts"),
    ("method_error", "Method error"),
    ("attempts_exhausted", "Attempts exhausted"),
]
METHOD_ISSUE_STATUS_VALUES = [value for value, _ in METHOD_ISSUE_STATUSES]

ARRAY_PLACEMENTS = [("ground", "Ground"), ("roof", "Roof")]
MOUNT_KINDS = [
    ("fixed", "Fixed"),
    ("single_axis", "Single-axis tracker"),
    ("dual_axis", "Dual-axis tracker"),
    ("other", "Other"),
]
THERMAL_CLASSES = [
    ("freestanding", "Freestanding"),
    ("semi_integrated", "Semi-integrated"),
    ("insulated", "Insulated"),
]
STORAGE_COUPLINGS = [("ac", "AC-coupled"), ("dc", "DC-coupled")]
MOUNTING_TYPES = [("fixed", "Fixed"), ("tracking", "Single-axis tracking")]

ROW_PROVENANCE_FIELDS = (
    "dc_capacity_mw",
    "export_limit_mw",
    "inverter_capacity_mw",
    "inverter_station_count",
    "storage_present",
    "storage_power_mw",
    "storage_energy_mwh",
    "storage_coupling",
    "storage_charges_from_grid",
    "storage_in_licence",
    "storage_in_market_unit",
    "other_generation_present",
    "other_generation_kind",
    "other_generation_power_mw",
    "other_generation_in_licence",
    "other_generation_in_market_unit",
)
ARRAY_PROVENANCE_FIELDS = (
    "dc_share",
    "placement",
    "mount",
    "tilt",
    "azimuth",
    "axis_azimuth",
    "gcr",
    "max_angle",
    "backtrack",
    "other_description",
    "bifacial",
    "bifaciality",
    "gamma_pdc",
    "thermal_class",
)
STATION_PROVENANCE_FIELDS = (
    "name",
    "ac_capacity_mw",
    "inverter_make",
)


def _provenance_breach(fields: tuple[str, ...]) -> str:
    allowed = " || ".join(f'@.key == "{field}"' for field in fields)
    return (
        f"strict $.keyvalue() ? (!({allowed}) "
        '|| @.value.type() != "string" '
        '|| (@.value != "assumed" && @.value != "derived"))'
    )


def _assumed_array_kwargs(mounting_type: str) -> dict[str, Any]:
    if mounting_type == "tracking":
        return {
            "dc_share": Decimal("1.000000"),
            "placement": "ground",
            "mount": "single_axis",
            "tilt": None,
            "azimuth": None,
            "axis_azimuth": 180.0,
            "gcr": 0.45,
            "max_angle": 55.0,
            "backtrack": True,
            "other_description": "",
            "bifacial": None,
            "bifaciality": None,
            "gamma_pdc": -0.0035,
            "thermal_class": "freestanding",
            "provenance": {
                "placement": "assumed",
                "axis_azimuth": "assumed",
                "gcr": "assumed",
                "max_angle": "assumed",
                "backtrack": "assumed",
                "gamma_pdc": "assumed",
                "thermal_class": "assumed",
            },
        }
    if mounting_type == "fixed":
        return {
            "dc_share": Decimal("1.000000"),
            "placement": "ground",
            "mount": "fixed",
            "tilt": 30.0,
            "azimuth": 180.0,
            "axis_azimuth": None,
            "gcr": None,
            "max_angle": None,
            "backtrack": None,
            "other_description": "",
            "bifacial": None,
            "bifaciality": None,
            "gamma_pdc": -0.0035,
            "thermal_class": "freestanding",
            "provenance": {
                "placement": "assumed",
                "tilt": "assumed",
                "azimuth": "assumed",
                "gamma_pdc": "assumed",
                "thermal_class": "assumed",
            },
        }
    raise RuntimeError(f"Unexpected mounting_type during layout backfill: {mounting_type!r}")


def backfill_layout(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    alias = schema_editor.connection.alias
    plant_model: Any = apps.get_model("plants", "Plant")
    submission_model: Any = apps.get_model("plants", "PlantSubmission")
    row_model: Any = apps.get_model("plants", "PlantCapacityRow")
    array_model: Any = apps.get_model("plants", "PlantCapacityArray")
    station_model: Any = apps.get_model("plants", "PlantCapacityStation")

    plants = (
        plant_model._default_manager.using(alias)
        .filter(capacity_revisions__isnull=False)
        .distinct()
        .select_related("current_configuration")
        .order_by("pk")
    )
    arrays_to_create: list[Any] = []
    stations_to_create: list[Any] = []
    for plant in plants:
        cfg = plant.current_configuration
        if cfg is not None:
            mounting_type = cfg.mounting_type
            inverter_ac = cfg.inverter_capacity_mw
        else:
            submission = (
                submission_model._default_manager.using(alias).filter(plant_id=plant.pk).first()
            )
            if submission is None:
                raise RuntimeError(
                    f"Plant {plant.pk} has capacity rows without configuration or submission."
                )
            mounting_type = submission.mounting_type
            inverter_ac = submission.inverter_capacity_mw

        array_fields = _assumed_array_kwargs(mounting_type)
        plant_rows = list(
            row_model._default_manager.using(alias)
            .filter(capacity__plant_id=plant.pk)
            .order_by("pk")
        )
        if inverter_ac is not None:
            row_model._default_manager.using(alias).filter(
                pk__in=[row.pk for row in plant_rows]
            ).update(inverter_capacity_mw=inverter_ac)
        for row in plant_rows:
            arrays_to_create.append(array_model(row_id=row.pk, position=1, **array_fields))
            if row.inverter_station_count is not None:
                for number in range(1, row.inverter_station_count + 1):
                    stations_to_create.append(station_model(row_id=row.pk, number=number))

    if arrays_to_create:
        array_model._default_manager.using(alias).bulk_create(arrays_to_create)
    if stations_to_create:
        station_model._default_manager.using(alias).bulk_create(stations_to_create)


def restore_configuration_mounting_and_ac(
    apps: Apps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    alias = schema_editor.connection.alias
    plant_model: Any = apps.get_model("plants", "Plant")
    config_model: Any = apps.get_model("plants", "PlantConfiguration")
    submission_model: Any = apps.get_model("plants", "PlantSubmission")
    capacity_model: Any = apps.get_model("plants", "PlantCapacity")
    row_model: Any = apps.get_model("plants", "PlantCapacityRow")
    array_model: Any = apps.get_model("plants", "PlantCapacityArray")

    for plant in plant_model._default_manager.using(alias).order_by("pk"):
        latest = (
            capacity_model._default_manager.using(alias)
            .filter(plant_id=plant.pk)
            .order_by("-revision")
            .first()
        )
        mounting_type = "fixed"
        inverter_ac: float | None = None
        if latest is not None:
            latest_row = (
                row_model._default_manager.using(alias)
                .filter(capacity_id=latest.pk)
                .order_by("-first_day")
                .first()
            )
            if latest_row is not None:
                inverter_ac = latest_row.inverter_capacity_mw
                mounts = list(
                    array_model._default_manager.using(alias)
                    .filter(row_id=latest_row.pk)
                    .values_list("mount", flat=True)
                )
                if mounts == ["single_axis"]:
                    mounting_type = "tracking"
        config_model._default_manager.using(alias).filter(plant_id=plant.pk).update(
            mounting_type=mounting_type, inverter_capacity_mw=inverter_ac
        )
        submission_model._default_manager.using(alias).filter(plant_id=plant.pk).update(
            mounting_type=mounting_type, inverter_capacity_mw=inverter_ac
        )


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("plants", "0026_capacity_row_station_count"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="methodissue",
            name="methodissue_status_chk",
        ),
        migrations.AlterField(
            model_name="methodissue",
            name="status",
            field=models.CharField(choices=METHOD_ISSUE_STATUSES, max_length=30),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(status__in=METHOD_ISSUE_STATUS_VALUES),
                name="methodissue_status_chk",
            ),
        ),
        migrations.RemoveConstraint(
            model_name="plantcapacityrow",
            name="plantcapacityrow_export_limit_mw_chk",
        ),
        migrations.AlterField(
            model_name="plantcapacityrow",
            name="export_limit_mw",
            field=models.FloatField(null=True),
        ),
        migrations.AddField(
            model_name="plantcapacityrow",
            name="inverter_capacity_mw",
            field=models.FloatField(null=True),
        ),
        migrations.AddField(
            model_name="plantcapacityrow",
            name="storage_present",
            field=models.BooleanField(null=True),
        ),
        migrations.AddField(
            model_name="plantcapacityrow",
            name="storage_power_mw",
            field=models.FloatField(null=True),
        ),
        migrations.AddField(
            model_name="plantcapacityrow",
            name="storage_energy_mwh",
            field=models.FloatField(null=True),
        ),
        migrations.AddField(
            model_name="plantcapacityrow",
            name="storage_coupling",
            field=models.CharField(choices=STORAGE_COUPLINGS, max_length=10, null=True),
        ),
        migrations.AddField(
            model_name="plantcapacityrow",
            name="storage_charges_from_grid",
            field=models.BooleanField(null=True),
        ),
        migrations.AddField(
            model_name="plantcapacityrow",
            name="storage_in_licence",
            field=models.BooleanField(null=True),
        ),
        migrations.AddField(
            model_name="plantcapacityrow",
            name="storage_in_market_unit",
            field=models.BooleanField(null=True),
        ),
        migrations.AddField(
            model_name="plantcapacityrow",
            name="other_generation_present",
            field=models.BooleanField(null=True),
        ),
        migrations.AddField(
            model_name="plantcapacityrow",
            name="other_generation_kind",
            field=models.CharField(blank=True, default="", max_length=120),
        ),
        migrations.AddField(
            model_name="plantcapacityrow",
            name="other_generation_power_mw",
            field=models.FloatField(null=True),
        ),
        migrations.AddField(
            model_name="plantcapacityrow",
            name="other_generation_in_licence",
            field=models.BooleanField(null=True),
        ),
        migrations.AddField(
            model_name="plantcapacityrow",
            name="other_generation_in_market_unit",
            field=models.BooleanField(null=True),
        ),
        migrations.AddField(
            model_name="plantcapacityrow",
            name="provenance",
            field=models.JSONField(default=dict),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=models.Q(export_limit_mw__isnull=True)
                | models.Q(export_limit_mw__gte=0, export_limit_mw__lt=float("inf")),
                name="plantcapacityrow_export_limit_mw_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=models.Q(inverter_capacity_mw__isnull=True)
                | models.Q(inverter_capacity_mw__gt=0, inverter_capacity_mw__lt=float("inf")),
                name="plantcapacityrow_inverter_capacity_mw_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=models.Q(storage_power_mw__isnull=True)
                | models.Q(storage_power_mw__gt=0, storage_power_mw__lt=float("inf")),
                name="plantcapacityrow_storage_power_mw_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=models.Q(storage_energy_mwh__isnull=True)
                | models.Q(storage_energy_mwh__gt=0, storage_energy_mwh__lt=float("inf")),
                name="plantcapacityrow_storage_energy_mwh_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=models.Q(storage_coupling__in=["ac", "dc"]),
                name="plantcapacityrow_storage_coupling_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=models.Q(storage_present=True, storage_present__isnull=False)
                | models.Q(
                    storage_charges_from_grid__isnull=True,
                    storage_coupling__isnull=True,
                    storage_energy_mwh__isnull=True,
                    storage_in_licence__isnull=True,
                    storage_in_market_unit__isnull=True,
                    storage_power_mw__isnull=True,
                ),
                name="plantcapacityrow_storage_details_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=models.Q(other_generation_power_mw__isnull=True)
                | models.Q(
                    other_generation_power_mw__gt=0, other_generation_power_mw__lt=float("inf")
                ),
                name="plantcapacityrow_other_generation_power_mw_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    other_generation_present=True, other_generation_present__isnull=False
                )
                | models.Q(
                    other_generation_in_licence__isnull=True,
                    other_generation_in_market_unit__isnull=True,
                    other_generation_kind="",
                    other_generation_power_mw__isnull=True,
                ),
                name="plantcapacityrow_other_generation_details_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=pyracast.db.json_shape(
                    "provenance", "object", _provenance_breach(ROW_PROVENANCE_FIELDS)
                ),
                name="plantcapacityrow_provenance_chk",
            ),
        ),
        migrations.CreateModel(
            name="PlantCapacityArray",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("position", models.PositiveSmallIntegerField()),
                ("dc_share", models.DecimalField(decimal_places=6, max_digits=7)),
                ("placement", models.CharField(choices=ARRAY_PLACEMENTS, max_length=10)),
                ("mount", models.CharField(choices=MOUNT_KINDS, max_length=20)),
                ("tilt", models.FloatField(null=True)),
                ("azimuth", models.FloatField(null=True)),
                ("axis_azimuth", models.FloatField(null=True)),
                ("gcr", models.FloatField(null=True)),
                ("max_angle", models.FloatField(null=True)),
                ("backtrack", models.BooleanField(null=True)),
                ("other_description", models.CharField(blank=True, default="", max_length=300)),
                ("bifacial", models.BooleanField(null=True)),
                ("bifaciality", models.FloatField(null=True)),
                ("gamma_pdc", models.FloatField(null=True)),
                (
                    "thermal_class",
                    models.CharField(choices=THERMAL_CLASSES, max_length=20, null=True),
                ),
                ("provenance", models.JSONField(default=dict)),
                (
                    "row",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="arrays",
                        to="plants.plantcapacityrow",
                    ),
                ),
            ],
            options={
                "ordering": ("position",),
                "constraints": [
                    models.UniqueConstraint(
                        fields=("row", "position"), name="plantcapacityarray_position_uniq"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(position__gte=1),
                        name="plantcapacityarray_position_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(dc_share__gt=Decimal("0"), dc_share__lte=Decimal("1")),
                        name="plantcapacityarray_dc_share_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(placement__in=["ground", "roof"]),
                        name="plantcapacityarray_placement_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            mount__in=["fixed", "single_axis", "dual_axis", "other"]
                        ),
                        name="plantcapacityarray_mount_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            thermal_class__in=["freestanding", "semi_integrated", "insulated"]
                        ),
                        name="plantcapacityarray_thermal_class_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            axis_azimuth__isnull=True,
                            azimuth__gte=0,
                            azimuth__isnull=False,
                            azimuth__lt=360,
                            backtrack__isnull=True,
                            gcr__isnull=True,
                            max_angle__isnull=True,
                            mount="fixed",
                            other_description="",
                            tilt__gte=0,
                            tilt__isnull=False,
                            tilt__lte=90,
                        )
                        | models.Q(
                            axis_azimuth__gte=0,
                            axis_azimuth__isnull=False,
                            axis_azimuth__lt=360,
                            azimuth__isnull=True,
                            backtrack__isnull=False,
                            gcr__gt=0,
                            gcr__isnull=False,
                            gcr__lte=1,
                            max_angle__gt=0,
                            max_angle__isnull=False,
                            max_angle__lte=90,
                            mount="single_axis",
                            other_description="",
                            tilt__isnull=True,
                        )
                        | models.Q(
                            axis_azimuth__isnull=True,
                            azimuth__isnull=True,
                            backtrack__isnull=True,
                            gcr__isnull=True,
                            max_angle__isnull=True,
                            mount="dual_axis",
                            other_description="",
                            tilt__isnull=True,
                        )
                        | (
                            models.Q(
                                axis_azimuth__isnull=True,
                                azimuth__isnull=True,
                                backtrack__isnull=True,
                                gcr__isnull=True,
                                max_angle__isnull=True,
                                mount="other",
                                tilt__isnull=True,
                            )
                            & ~models.Q(other_description__regex=r"^\s*$")
                        ),
                        name="plantcapacityarray_mount_fields_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(bifaciality__isnull=True)
                        | models.Q(
                            bifacial=True,
                            bifacial__isnull=False,
                            bifaciality__gt=0,
                            bifaciality__lte=1,
                        ),
                        name="plantcapacityarray_bifaciality_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(gamma_pdc__isnull=True)
                        | models.Q(gamma_pdc__gte=-0.01, gamma_pdc__lt=0),
                        name="plantcapacityarray_gamma_pdc_chk",
                    ),
                    models.CheckConstraint(
                        condition=pyracast.db.json_shape(
                            "provenance", "object", _provenance_breach(ARRAY_PROVENANCE_FIELDS)
                        ),
                        name="plantcapacityarray_provenance_chk",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="PlantCapacityStation",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("number", models.PositiveSmallIntegerField()),
                ("name", models.CharField(blank=True, default="", max_length=120)),
                ("ac_capacity_mw", models.FloatField(null=True)),
                ("inverter_make", models.CharField(blank=True, default="", max_length=120)),
                ("provenance", models.JSONField(default=dict)),
                (
                    "row",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="stations",
                        to="plants.plantcapacityrow",
                    ),
                ),
            ],
            options={
                "ordering": ("number",),
                "constraints": [
                    models.UniqueConstraint(
                        fields=("row", "number"), name="plantcapacitystation_number_uniq"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(number__gte=1, number__lte=100),
                        name="plantcapacitystation_number_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(ac_capacity_mw__isnull=True)
                        | models.Q(ac_capacity_mw__gt=0, ac_capacity_mw__lt=float("inf")),
                        name="plantcapacitystation_ac_capacity_mw_chk",
                    ),
                    models.CheckConstraint(
                        condition=pyracast.db.json_shape(
                            "provenance", "object", _provenance_breach(STATION_PROVENANCE_FIELDS)
                        ),
                        name="plantcapacitystation_provenance_chk",
                    ),
                ],
            },
        ),
        migrations.RemoveConstraint(
            model_name="plantsubmission",
            name="plantsubmission_mounting_type_chk",
        ),
        migrations.RemoveConstraint(
            model_name="plantsubmission",
            name="plantsubmission_inverter_capacity_mw_chk",
        ),
        migrations.RemoveConstraint(
            model_name="plantconfiguration",
            name="plantconfiguration_mounting_type_chk",
        ),
        migrations.RemoveConstraint(
            model_name="plantconfiguration",
            name="plantconfiguration_inverter_capacity_mw_chk",
        ),
        migrations.AlterField(
            model_name="plantsubmission",
            name="mounting_type",
            field=models.CharField(choices=MOUNTING_TYPES, max_length=10, null=True),
        ),
        migrations.AlterField(
            model_name="plantconfiguration",
            name="mounting_type",
            field=models.CharField(
                choices=MOUNTING_TYPES, max_length=10, null=True, verbose_name="Mounting"
            ),
        ),
        migrations.RunSQL(
            "ALTER TABLE plants_plantcapacityrow DISABLE TRIGGER plantcapacityrow_immutable",
            [
                "SET CONSTRAINTS ALL IMMEDIATE",
                "ALTER TABLE plants_plantcapacityrow ENABLE TRIGGER plantcapacityrow_immutable",
            ],
        ),
        migrations.RunPython(backfill_layout, restore_configuration_mounting_and_ac),
        migrations.RunSQL(
            [
                "SET CONSTRAINTS ALL IMMEDIATE",
                "ALTER TABLE plants_plantcapacityrow ENABLE TRIGGER plantcapacityrow_immutable",
            ],
            [
                "SET CONSTRAINTS ALL IMMEDIATE",
                "ALTER TABLE plants_plantcapacityrow DISABLE TRIGGER plantcapacityrow_immutable",
            ],
        ),
        migrations.RemoveField(
            model_name="plantconfiguration",
            name="mounting_type",
        ),
        migrations.RemoveField(
            model_name="plantconfiguration",
            name="inverter_capacity_mw",
        ),
        migrations.RemoveField(
            model_name="plantsubmission",
            name="mounting_type",
        ),
        migrations.RemoveField(
            model_name="plantsubmission",
            name="inverter_capacity_mw",
        ),
        *operations("plants", "0027_capacity_layout"),
    ]

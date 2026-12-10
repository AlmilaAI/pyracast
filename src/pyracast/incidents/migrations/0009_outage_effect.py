import json
import logging
from collections import Counter
from typing import Any, ClassVar

import django.contrib.postgres.fields
from django.apps.registry import Apps
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import RangeBoundary, RangeOperators
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

from pyracast.plants.models import TsTzRange

logger = logging.getLogger("pyracast.incidents.migrations")

WHOLE_PLANT = ("plant_stopped", "unknown")
FIGURES = ("available_dc_mw", "available_inverter_mw", "available_export_mw")
type Figures = tuple[float | None, float | None, float | None]


def record_effect(dc: float | None, inverter: float | None, export: float | None) -> str | None:
    """Only exact meanings convert; None refuses the row. An export-only zero is not a stop: a
    plant feeding its own site still generates."""
    if dc is None and inverter is None and export is None:
        return "unknown"
    if dc == 0 or (inverter == 0 and dc is None and export in (None, 0)):
        return "plant_stopped"
    return None


def proposal_effect(action: str, *figures: float | None) -> str | None:
    if action in ("resolve", "cancel"):
        return "" if all(value is None for value in figures) else None
    return record_effect(*figures)


def _snapshot_figures(snapshot: dict[str, Any]) -> Figures:
    dc, inverter, export = (snapshot.get(name) for name in FIGURES)
    return dc, inverter, export


def convert_outages(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    incidents = apps.get_model("incidents", "PlantIncident")._default_manager
    revisions = apps.get_model("incidents", "IncidentRevision")._default_manager
    proposals = apps.get_model("change_requests", "IncidentChange")._default_manager
    records = {
        pk: record_effect(*figures) for pk, *figures in incidents.values_list("pk", *FIGURES)
    }
    snapshots = dict(revisions.values_list("pk", "snapshot"))
    converted = {pk: record_effect(*_snapshot_figures(value)) for pk, value in snapshots.items()}
    changes = {
        pk: proposal_effect(action, *figures)
        for pk, action, *figures in proposals.values_list("pk", "action", *FIGURES)
    }
    outside = {
        model: sorted(pk for pk, effect in effects.items() if effect is None)
        for model, effects in (
            ("PlantIncident", records),
            ("IncidentRevision", converted),
            ("IncidentChange", changes),
        )
    }
    if any(outside.values()):
        listed = "; ".join(f"{model} {ids}" for model, ids in outside.items() if ids)
        raise ValueError(f"Outage records without an exact effect: {listed}.")
    counts = Counter(
        [("record", effect) for effect in records.values()]
        + [("revision", effect) for effect in converted.values()]
        + [("proposal", effect or "blank") for effect in changes.values()]
    )
    logger.info(
        "outage_effects_converted counts=%s",
        json.dumps(sorted([*key, count] for key, count in counts.items())),
    )
    for effect in WHOLE_PLANT:
        incidents.filter(pk__in=[pk for pk, value in records.items() if value == effect]).update(
            effect=effect, available_dc_mw=None
        )
    for pk, snapshot in snapshots.items():
        revisions.filter(pk=pk).update(
            snapshot={**snapshot, "effect": converted[pk], "stations_out": []}
        )


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("incidents", "0008_outage_candidate_retirement"),
        ("change_requests", "0004_schema_naming_convention"),
    ]
    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="plantincident",
            name="effect",
            field=models.CharField(max_length=20, null=True),
        ),
        migrations.AddField(
            model_name="plantincident",
            name="stations_out",
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.PositiveSmallIntegerField(), default=list, size=None
            ),
        ),
        migrations.RunPython(convert_outages, migrations.RunPython.noop),
        migrations.RemoveConstraint(
            model_name="plantincident", name="plantincident_declared_dc_mw_chk"
        ),
        migrations.RemoveConstraint(
            model_name="plantincident", name="plantincident_available_dc_mw_chk"
        ),
        migrations.RemoveConstraint(
            model_name="plantincident", name="plantincident_available_inverter_mw_chk"
        ),
        migrations.RemoveConstraint(
            model_name="plantincident", name="plantincident_available_export_mw_chk"
        ),
        migrations.RemoveConstraint(
            model_name="plantincident", name="plantincident_plant_interval_excl"
        ),
        migrations.RemoveField(model_name="plantincident", name="declared_dc_mw"),
        migrations.RemoveField(model_name="plantincident", name="available_inverter_mw"),
        migrations.RemoveField(model_name="plantincident", name="available_export_mw"),
        migrations.AlterField(
            model_name="plantincident",
            name="effect",
            field=models.CharField(
                choices=[
                    ("plant_stopped", "Plant stopped"),
                    ("stations_out", "Inverter stations out"),
                    ("reduced_capacity", "Less panel capacity in service"),
                    ("unknown", "Effect unknown"),
                ],
                max_length=20,
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=ExclusionConstraint(
                condition=models.Q(cancelled_at__isnull=True, effect__in=WHOLE_PLANT),
                expressions=(
                    ("plant", RangeOperators.EQUAL),
                    (TsTzRange("starts_at", "ends_at", RangeBoundary()), RangeOperators.OVERLAPS),
                ),
                name="plantincident_plant_interval_excl",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    effect__in=["plant_stopped", "stations_out", "reduced_capacity", "unknown"]
                ),
                name="plantincident_effect_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.CheckConstraint(
                condition=(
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
                ),
                name="plantincident_effect_shape_chk",
            ),
        ),
    ]

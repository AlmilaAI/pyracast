from collections.abc import Sequence
from math import isfinite

from django.db.models import Exists, OuterRef, Q, QuerySet

from pyracast.forecast_method.contract import THERMAL_CLASS_COEFFICIENTS
from pyracast.forecast_method.method import (
    OPEN_BLEND_V2,
    OPEN_BLEND_V2_MOUNT,
    OPEN_BLEND_V2_TRACKER,
)
from pyracast.plants.capacity import (
    SHARE_ONE,
    CapacityArray,
    Row,
    assumed_array_for_mounting,
    details,
    plant_capacity,
    with_latest_capacity,
)
from pyracast.plants.models import (
    MeasurementBasis,
    MethodIssueStatus,
    MountingType,
    MountKind,
    Plant,
    PlantCapacity,
    PlantCapacityArray,
    PlantCapacityRow,
)

__all__ = [
    "array_matches_open_blend_v2",
    "assumed_array_for_mounting",
    "canonical_layout_rows",
    "is_single_fixed_array",
    "layout_refusal",
    "method_cap_mw",
    "method_serves_plant",
    "method_serves_rows",
    "plant_version",
    "served_plant_ids",
    "simple_assumed_mounting",
    "single_axis_for_reference",
    "unserved_plant_ids",
    "unserved_plants",
    "unserved_region_ids",
]

_OPEN_BLEND_V2_THERMAL_CLASSES = tuple(
    name
    for name, coefficients in THERMAL_CLASS_COEFFICIENTS.items()
    if coefficients == (OPEN_BLEND_V2_TRACKER.u_c, OPEN_BLEND_V2_TRACKER.u_v)
)


def array_matches_open_blend_v2(array: CapacityArray) -> bool:
    mount = OPEN_BLEND_V2_MOUNT
    thermal = (
        THERMAL_CLASS_COEFFICIENTS.get(array.thermal_class)
        if array.thermal_class is not None
        else None
    )
    return (
        array.dc_share == SHARE_ONE
        and array.mount == MountKind.SINGLE_AXIS
        and array.axis_azimuth == mount.axis_azimuth
        and array.gcr == mount.gcr
        and array.max_angle == mount.max_angle
        and array.backtrack is mount.backtrack
        and array.gamma_pdc == OPEN_BLEND_V2_TRACKER.gamma_pdc
        and thermal == (OPEN_BLEND_V2_TRACKER.u_c, OPEN_BLEND_V2_TRACKER.u_v)
    )


def plant_version(rows: Sequence[Row]) -> str:
    return OPEN_BLEND_V2


def method_cap_mw(row: Row, measurement_basis: MeasurementBasis | str) -> float:
    MeasurementBasis(measurement_basis)
    limit = row.export_limit_mw
    if limit is None or not isfinite(limit) or limit <= 0:
        raise ValueError(f"Forecast method requires a positive export limit on {row.first_day}.")
    return limit


def layout_refusal(
    rows: Sequence[Row], measurement_basis: MeasurementBasis | str
) -> MethodIssueStatus | None:
    MeasurementBasis(measurement_basis)
    if not rows:
        return MethodIssueStatus.FACTS_INCOMPLETE
    if any(len(row.arrays) != 1 or not array_matches_open_blend_v2(row.arrays[0]) for row in rows):
        return MethodIssueStatus.UNSUPPORTED_MOUNTING
    if any(row.export_limit_mw is None or row.export_limit_mw <= 0 for row in rows):
        return MethodIssueStatus.UNSUPPORTED_EXPORT_LIMIT
    if any(row.storage.present is True or row.other_generation.present is True for row in rows):
        return MethodIssueStatus.UNSUPPORTED_SITE_EQUIPMENT
    return None


def method_serves_rows(rows: Sequence[Row], measurement_basis: MeasurementBasis | str) -> bool:
    return layout_refusal(rows, measurement_basis) is None


def method_serves_plant(plant: Plant) -> bool:
    configuration = plant.current_configuration
    if configuration is None:
        return False
    try:
        _, rows = plant_capacity(plant)
    except PlantCapacity.DoesNotExist:
        return False
    return method_serves_rows(rows, configuration.measurement_basis)


def single_axis_for_reference(rows: Sequence[Row]) -> bool:
    return bool(rows) and all(
        len(row.arrays) == 1 and row.arrays[0].mount == MountKind.SINGLE_AXIS for row in rows
    )


def is_single_fixed_array(rows: Sequence[Row]) -> bool:
    return bool(rows) and all(
        len(row.arrays) == 1 and row.arrays[0].mount == MountKind.FIXED for row in rows
    )


def simple_assumed_mounting(rows: Sequence[Row]) -> MountingType | None:
    if not rows:
        return None
    tracking = (assumed_array_for_mounting(MountingType.TRACKING),)
    if all(row.arrays == tracking for row in rows):
        return MountingType.TRACKING
    fixed = (assumed_array_for_mounting(MountingType.FIXED),)
    if all(row.arrays == fixed for row in rows):
        return MountingType.FIXED
    return None


def canonical_layout_rows(rows: Sequence[Row]) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    for row in rows:
        full = details(row)
        result.append(
            {
                "first_day": full["first_day"],
                "inverter_capacity_mw": full["inverter_capacity_mw"],
                "arrays": full["arrays"],
                "stations": full["stations"],
                "storage": full["storage"],
                "other_generation": full["other_generation"],
                "provenance": full["provenance"],
            }
        )
    return result


def served_plant_ids(plants: QuerySet[Plant]) -> list[int]:
    return [
        plant.pk
        for plant in with_latest_capacity(plants.select_related("current_configuration"))
        if method_serves_plant(plant)
    ]


def unserved_plants(plants: QuerySet[Plant]) -> QuerySet[Plant]:
    served_array = PlantCapacityArray.objects.filter(
        row_id=OuterRef("pk"),
        dc_share=SHARE_ONE,
        mount=MountKind.SINGLE_AXIS,
        axis_azimuth=OPEN_BLEND_V2_MOUNT.axis_azimuth,
        gcr=OPEN_BLEND_V2_MOUNT.gcr,
        max_angle=OPEN_BLEND_V2_MOUNT.max_angle,
        backtrack=OPEN_BLEND_V2_MOUNT.backtrack,
        gamma_pdc=OPEN_BLEND_V2_TRACKER.gamma_pdc,
        thermal_class__in=_OPEN_BLEND_V2_THERMAL_CLASSES,
    )
    unserved_row = PlantCapacityRow.objects.filter(capacity_id=OuterRef("pk")).filter(
        Q(export_limit_mw__isnull=True)
        | Q(export_limit_mw__lte=0)
        | Q(storage_present=True)
        | Q(other_generation_present=True)
        | ~Exists(served_array)
    )
    any_row = PlantCapacityRow.objects.filter(capacity_id=OuterRef("pk"))
    newer_capacity = PlantCapacity.objects.filter(
        plant_id=OuterRef("plant_id"), revision__gt=OuterRef("revision")
    )
    unserved_latest = PlantCapacity.objects.filter(plant_id=OuterRef("pk")).filter(
        ~Exists(newer_capacity) & (~Exists(any_row) | Exists(unserved_row))
    )
    return plants.filter(Exists(unserved_latest))


def unserved_plant_ids(plants: QuerySet[Plant]) -> list[int]:
    return list(unserved_plants(plants).values_list("pk", flat=True))


def unserved_region_ids(plants: QuerySet[Plant]) -> list[int]:
    return list(unserved_plants(plants).values_list("region_id", flat=True))

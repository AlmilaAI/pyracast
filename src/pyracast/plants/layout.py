from collections.abc import Sequence

from django.db.models import QuerySet

from pyracast.forecast_method.contract import THERMAL_CLASS_COEFFICIENTS, SingleAxisMount
from pyracast.forecast_method.method import OPEN_BLEND_V2_TRACKER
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
    MethodIssueStatus,
    MountingType,
    MountKind,
    Plant,
    PlantCapacity,
)

__all__ = [
    "array_matches_open_blend_v2",
    "assumed_array_for_mounting",
    "canonical_layout_rows",
    "is_single_fixed_array",
    "layout_refusal",
    "method_serves_plant",
    "method_serves_rows",
    "served_plant_ids",
    "simple_assumed_mounting",
    "single_axis_for_reference",
    "unserved_plant_ids",
    "unserved_region_ids",
]


def array_matches_open_blend_v2(array: CapacityArray) -> bool:
    mount = OPEN_BLEND_V2_TRACKER.mount
    if not isinstance(mount, SingleAxisMount):
        return False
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


def layout_refusal(rows: Sequence[Row]) -> MethodIssueStatus | None:
    if not rows:
        return MethodIssueStatus.FACTS_INCOMPLETE
    if any(len(row.arrays) != 1 or not array_matches_open_blend_v2(row.arrays[0]) for row in rows):
        return MethodIssueStatus.UNSUPPORTED_MOUNTING
    if any(row.export_limit_mw is None or row.export_limit_mw <= 0 for row in rows):
        return MethodIssueStatus.UNSUPPORTED_EXPORT_LIMIT
    if any(row.storage.present is True or row.other_generation.present is True for row in rows):
        return MethodIssueStatus.UNSUPPORTED_SITE_EQUIPMENT
    return None


def method_serves_rows(rows: Sequence[Row]) -> bool:
    return layout_refusal(rows) is None


def method_serves_plant(plant: Plant) -> bool:
    try:
        _, rows = plant_capacity(plant)
    except PlantCapacity.DoesNotExist:
        return False
    return method_serves_rows(rows)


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
    return [plant.pk for plant in with_latest_capacity(plants) if method_serves_plant(plant)]


def unserved_plant_ids(plants: QuerySet[Plant]) -> list[int]:
    result: list[int] = []
    for plant in with_latest_capacity(plants):
        try:
            _, rows = plant_capacity(plant)
        except PlantCapacity.DoesNotExist:
            continue
        if layout_refusal(rows) is not None:
            result.append(plant.pk)
    return result


def unserved_region_ids(plants: QuerySet[Plant]) -> list[int]:
    result: list[int] = []
    for plant in with_latest_capacity(plants):
        try:
            _, rows = plant_capacity(plant)
        except PlantCapacity.DoesNotExist:
            continue
        if layout_refusal(rows) is not None:
            result.append(plant.region_id)
    return result

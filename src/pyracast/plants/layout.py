from collections.abc import Sequence
from dataclasses import dataclass
from itertools import groupby
from math import isfinite

from django.db.models import Exists, F, OuterRef, Q, QuerySet, Subquery
from django.utils.translation import gettext as _

from pyracast.forecast_method.contract import (
    THERMAL_CLASS_COEFFICIENTS,
    DatedLayout,
    FixedMount,
    PanelArray,
    SingleAxisMount,
)
from pyracast.forecast_method.method import choose_version
from pyracast.plants.capacity import (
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
    StorageCoupling,
)

__all__ = [
    "LAYOUT_REFUSALS",
    "LayoutFilters",
    "assumed_array_for_mounting",
    "canonical_layout_rows",
    "dated_layouts",
    "dated_layouts_if_computable",
    "layout_all_refusals",
    "layout_filters",
    "layout_refusal",
    "layout_refusal_reasons",
    "method_cap_mw",
    "method_serves_plant",
    "method_serves_rows",
    "plant_layout_refusal",
    "plant_version",
    "served_plant_ids",
    "simple_assumed_mounting",
    "single_axis_for_reference",
    "unserved_plant_ids",
    "unserved_plants",
    "unserved_region_ids",
    "with_latest_capacity_id",
]

LAYOUT_REFUSALS: tuple[MethodIssueStatus, ...] = (
    MethodIssueStatus.UNSUPPORTED_MOUNTING,
    MethodIssueStatus.UNDECLARED_ARRAY_DIRECTION,
    MethodIssueStatus.UNSUPPORTED_EXPORT_LIMIT,
    MethodIssueStatus.MISSING_INVERTER_CAPACITY,
    MethodIssueStatus.UNSUPPORTED_SITE_EQUIPMENT,
)


def _panel_array(array: CapacityArray) -> PanelArray:
    mount: FixedMount | SingleAxisMount
    if array.mount == MountKind.FIXED:
        if array.tilt is None or array.azimuth is None:
            raise ValueError("Fixed array requires tilt and azimuth.")
        mount = FixedMount(tilt=array.tilt, azimuth=array.azimuth)
    elif array.mount == MountKind.SINGLE_AXIS:
        if (
            array.axis_azimuth is None
            or array.gcr is None
            or array.max_angle is None
            or array.backtrack is None
        ):
            raise ValueError(
                "Single-axis array requires axis azimuth, GCR, max angle and backtrack."
            )
        mount = SingleAxisMount(
            axis_azimuth=array.axis_azimuth,
            gcr=array.gcr,
            max_angle=array.max_angle,
            backtrack=array.backtrack,
        )
    else:
        raise ValueError(f"Unsupported mount kind for forecast method: {array.mount}.")
    if array.gamma_pdc is None:
        raise ValueError("Array requires gamma_pdc.")
    if array.thermal_class is None or array.thermal_class not in THERMAL_CLASS_COEFFICIENTS:
        raise ValueError("Array requires a known thermal_class.")
    u_c, u_v = THERMAL_CLASS_COEFFICIENTS[array.thermal_class]
    return PanelArray(
        dc_share=float(array.dc_share),
        mount=mount,
        gamma_pdc=array.gamma_pdc,
        u_c=u_c,
        u_v=u_v,
    )


def dated_layouts(rows: Sequence[Row]) -> tuple[DatedLayout, ...]:
    if not rows:
        raise ValueError("Forecast method requires at least one capacity row.")
    built = [
        DatedLayout(row.first_day, tuple(_panel_array(array) for array in row.arrays))
        for row in rows
    ]
    return tuple(next(run) for _, run in groupby(built, key=lambda layout: layout.arrays))


def dated_layouts_if_computable(rows: Sequence[Row]) -> tuple[DatedLayout, ...]:
    if not rows:
        return ()
    try:
        return dated_layouts(rows)
    except ValueError:
        return ()


def plant_version(rows: Sequence[Row]) -> str:
    return choose_version(dated_layouts_if_computable(rows))


def _positive_finite(value: float | None) -> bool:
    return value is not None and isfinite(value) and value > 0


def method_cap_mw(row: Row, measurement_basis: MeasurementBasis | str) -> float:
    basis = MeasurementBasis(measurement_basis)
    if basis == MeasurementBasis.NET_EXPORT:
        export_limit = row.export_limit_mw
        if export_limit is None or not isfinite(export_limit) or export_limit <= 0:
            raise ValueError(
                f"Forecast method requires a positive export limit on {row.first_day}."
            )
        inverter_capacity = row.inverter_capacity_mw
        if inverter_capacity is not None:
            if not isfinite(inverter_capacity) or inverter_capacity <= 0:
                raise ValueError(
                    f"Forecast method requires a positive inverter capacity on {row.first_day}."
                )
            return min(export_limit, inverter_capacity)
        return export_limit
    inverter_capacity = row.inverter_capacity_mw
    if inverter_capacity is None or not isfinite(inverter_capacity) or inverter_capacity <= 0:
        raise ValueError(
            f"Forecast method requires a positive inverter capacity on {row.first_day}."
        )
    export_limit = row.export_limit_mw
    if export_limit is not None and (
        not isfinite(export_limit) or export_limit < inverter_capacity
    ):
        raise ValueError(f"Export limit is below inverter capacity on {row.first_day}.")
    return inverter_capacity


def _array_geometry_incomplete(array: CapacityArray) -> bool:
    if array.gamma_pdc is None or array.thermal_class not in THERMAL_CLASS_COEFFICIENTS:
        return True
    if array.mount == MountKind.FIXED:
        return array.tilt is None or array.azimuth is None
    return (
        array.axis_azimuth is None
        or array.gcr is None
        or array.max_angle is None
        or array.backtrack is None
    )


def layout_refusal(
    rows: Sequence[Row], measurement_basis: MeasurementBasis | str
) -> MethodIssueStatus | None:
    basis = MeasurementBasis(measurement_basis)
    if not rows or any(not row.arrays for row in rows):
        return MethodIssueStatus.FACTS_INCOMPLETE
    for row in rows:
        for array in row.arrays:
            if array.mount in (MountKind.DUAL_AXIS, MountKind.OTHER):
                return MethodIssueStatus.UNSUPPORTED_MOUNTING
    for row in rows:
        for array in row.arrays:
            if array.mount == MountKind.FIXED and (
                array.azimuth is None or array.provenance.get("azimuth") == "assumed"
            ):
                return MethodIssueStatus.UNDECLARED_ARRAY_DIRECTION
    for row in rows:
        for array in row.arrays:
            if _array_geometry_incomplete(array):
                return MethodIssueStatus.FACTS_INCOMPLETE
    if basis == MeasurementBasis.NET_EXPORT:
        if any(not _positive_finite(row.export_limit_mw) for row in rows):
            return MethodIssueStatus.UNSUPPORTED_EXPORT_LIMIT
        if any(
            row.inverter_capacity_mw is not None and not _positive_finite(row.inverter_capacity_mw)
            for row in rows
        ):
            return MethodIssueStatus.FACTS_INCOMPLETE
    else:
        if any(not _positive_finite(row.inverter_capacity_mw) for row in rows):
            return MethodIssueStatus.MISSING_INVERTER_CAPACITY
        if any(
            row.export_limit_mw is not None
            and (
                not isfinite(row.export_limit_mw)
                or row.inverter_capacity_mw is None
                or row.export_limit_mw < row.inverter_capacity_mw
            )
            for row in rows
        ):
            return MethodIssueStatus.UNSUPPORTED_EXPORT_LIMIT
    if basis == MeasurementBasis.NET_EXPORT:
        if any(row.storage.present is True or row.other_generation.present is True for row in rows):
            return MethodIssueStatus.UNSUPPORTED_SITE_EQUIPMENT
    else:
        if any(
            row.storage.present is True and row.storage.coupling != StorageCoupling.AC
            for row in rows
        ):
            return MethodIssueStatus.UNSUPPORTED_SITE_EQUIPMENT
    return None


def layout_all_refusals(
    rows: Sequence[Row], measurement_basis: MeasurementBasis | str
) -> tuple[MethodIssueStatus, ...]:
    """Every customer-facing layout refusal that applies simultaneously to ``rows``."""
    basis = MeasurementBasis(measurement_basis)
    if not rows or any(not row.arrays for row in rows):
        return ()
    reasons: list[MethodIssueStatus] = []
    if any(
        array.mount in (MountKind.DUAL_AXIS, MountKind.OTHER)
        for row in rows
        for array in row.arrays
    ):
        reasons.append(MethodIssueStatus.UNSUPPORTED_MOUNTING)
    if any(
        array.mount == MountKind.FIXED
        and (array.azimuth is None or array.provenance.get("azimuth") == "assumed")
        for row in rows
        for array in row.arrays
    ):
        reasons.append(MethodIssueStatus.UNDECLARED_ARRAY_DIRECTION)
    if basis == MeasurementBasis.NET_EXPORT:
        if any(not _positive_finite(row.export_limit_mw) for row in rows):
            reasons.append(MethodIssueStatus.UNSUPPORTED_EXPORT_LIMIT)
        if any(row.storage.present is True or row.other_generation.present is True for row in rows):
            reasons.append(MethodIssueStatus.UNSUPPORTED_SITE_EQUIPMENT)
    else:
        if any(not _positive_finite(row.inverter_capacity_mw) for row in rows):
            reasons.append(MethodIssueStatus.MISSING_INVERTER_CAPACITY)
        if any(
            row.export_limit_mw is not None
            and (
                not isfinite(row.export_limit_mw)
                or (
                    row.inverter_capacity_mw is not None
                    and row.export_limit_mw < row.inverter_capacity_mw
                )
                or (row.inverter_capacity_mw is None and row.export_limit_mw <= 0)
            )
            for row in rows
        ):
            reasons.append(MethodIssueStatus.UNSUPPORTED_EXPORT_LIMIT)
        if any(
            row.storage.present is True and row.storage.coupling != StorageCoupling.AC
            for row in rows
        ):
            reasons.append(MethodIssueStatus.UNSUPPORTED_SITE_EQUIPMENT)
    return tuple(reasons)


@dataclass(frozen=True)
class LayoutFilters:
    computable: Q
    refusal: Q


def with_latest_capacity_id(plants: QuerySet[Plant]) -> QuerySet[Plant]:
    latest = (
        PlantCapacity.objects.filter(plant_id=OuterRef("pk")).order_by("-revision").values("pk")[:1]
    )
    return plants.alias(latest_capacity_id=Subquery(latest))


def layout_filters() -> LayoutFilters:
    """SQL predicates equivalent to ``layout_refusal`` on a Plant queryset aliased with
    ``with_latest_capacity_id``."""
    latest_rows = PlantCapacityRow.objects.filter(capacity_id=OuterRef("latest_capacity_id"))
    latest_arrays = PlantCapacityArray.objects.filter(
        row__capacity_id=OuterRef("latest_capacity_id")
    )
    missing_rows = (
        Q(latest_capacity_id__isnull=True)
        | ~Q(Exists(latest_rows))
        | Q(Exists(latest_rows.filter(arrays__isnull=True)))
    )
    unsupported_mount = Q(
        Exists(latest_arrays.filter(mount__in=(MountKind.DUAL_AXIS, MountKind.OTHER)))
    )
    undeclared_direction = Q(
        Exists(
            latest_arrays.filter(mount=MountKind.FIXED).filter(
                Q(azimuth__isnull=True) | Q(provenance__azimuth="assumed")
            )
        )
    )
    incomplete_geometry = Q(
        Exists(
            latest_arrays.filter(
                Q(gamma_pdc__isnull=True)
                | Q(thermal_class__isnull=True)
                | ~Q(thermal_class__in=THERMAL_CLASS_COEFFICIENTS)
                | Q(mount=MountKind.FIXED, tilt__isnull=True)
                | Q(mount=MountKind.FIXED, azimuth__isnull=True)
                | Q(mount=MountKind.SINGLE_AXIS, axis_azimuth__isnull=True)
                | Q(mount=MountKind.SINGLE_AXIS, gcr__isnull=True)
                | Q(mount=MountKind.SINGLE_AXIS, max_angle__isnull=True)
                | Q(mount=MountKind.SINGLE_AXIS, backtrack__isnull=True)
                | Q(mount__isnull=True)
                | ~Q(mount__in=(MountKind.FIXED, MountKind.SINGLE_AXIS))
            )
        )
    )
    net_export = Q(current_configuration__measurement_basis=MeasurementBasis.NET_EXPORT)
    ac_generation = Q(current_configuration__measurement_basis=MeasurementBasis.AC_GENERATION)
    net_bad_inverter = net_export & Q(
        Exists(latest_rows.filter(inverter_capacity_mw__isnull=False, inverter_capacity_mw__lte=0))
    )
    net_cap_refusal = net_export & Q(
        Exists(latest_rows.filter(Q(export_limit_mw__isnull=True) | Q(export_limit_mw__lte=0)))
    )
    net_equipment_refusal = (
        net_export
        & ~net_bad_inverter
        & Q(Exists(latest_rows.filter(Q(storage_present=True) | Q(other_generation_present=True))))
    )
    ac_cap_or_equipment_refusal = ac_generation & (
        Q(
            Exists(
                latest_rows.filter(
                    Q(inverter_capacity_mw__isnull=True) | Q(inverter_capacity_mw__lte=0)
                )
            )
        )
        | Q(
            Exists(
                latest_rows.filter(
                    export_limit_mw__isnull=False,
                    inverter_capacity_mw__isnull=False,
                    export_limit_mw__lt=F("inverter_capacity_mw"),
                )
            )
        )
        | Q(
            Exists(
                latest_rows.filter(
                    Q(storage_present=True)
                    & (Q(storage_coupling__isnull=True) | ~Q(storage_coupling=StorageCoupling.AC))
                )
            )
        )
    )
    cap_or_equipment_refusal = net_cap_refusal | net_equipment_refusal | ac_cap_or_equipment_refusal
    base = Q(current_configuration__isnull=False) & ~missing_rows
    refusal = base & (
        unsupported_mount | undeclared_direction | (~incomplete_geometry & cap_or_equipment_refusal)
    )
    computable = (
        base
        & ~unsupported_mount
        & ~undeclared_direction
        & ~incomplete_geometry
        & ~net_bad_inverter
        & ~cap_or_equipment_refusal
    )
    return LayoutFilters(computable=computable, refusal=refusal)


def layout_refusal_reasons(
    rows: Sequence[Row], measurement_basis: MeasurementBasis | str
) -> tuple[str, ...]:
    basis = MeasurementBasis(measurement_basis)
    refusal = layout_refusal(rows, basis)
    if refusal is None or refusal not in LAYOUT_REFUSALS:
        return ()
    if refusal == MethodIssueStatus.UNSUPPORTED_MOUNTING:
        reasons: list[str] = []
        for row in rows:
            for array in row.arrays:
                if array.mount == MountKind.DUAL_AXIS:
                    reasons.append(_("Dual-axis tracker is not modelled yet."))
                elif array.mount == MountKind.OTHER:
                    if array.other_description:
                        reasons.append(
                            _("Mount not modelled: %(description)s")
                            % {"description": array.other_description}
                        )
                    else:
                        reasons.append(_("Mounting type not supported."))
        return tuple(dict.fromkeys(reasons))
    if refusal == MethodIssueStatus.UNDECLARED_ARRAY_DIRECTION:
        return (_("Fixed array direction is assumed. Declare the direction the panels face."),)
    if refusal == MethodIssueStatus.UNSUPPORTED_EXPORT_LIMIT:
        if basis == MeasurementBasis.NET_EXPORT:
            return (_("Export limit is zero or not known."),)
        return (_("Export limit is below declared inverter capacity."),)
    if refusal == MethodIssueStatus.MISSING_INVERTER_CAPACITY:
        return (_("Inverter capacity is not known for this inverter-output meter."),)
    equipment_reasons: list[str] = []
    if basis == MeasurementBasis.NET_EXPORT:
        if any(row.storage.present is True for row in rows):
            equipment_reasons.append(_("Storage is behind the measured meter."))
        if any(row.other_generation.present is True for row in rows):
            equipment_reasons.append(_("Other generation shares the net-export meter."))
    else:
        equipment_reasons.append(_("Storage is behind the measured meter."))
    return tuple(dict.fromkeys(equipment_reasons))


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


def plant_layout_refusal(plant: Plant) -> MethodIssueStatus | None:
    configuration = plant.current_configuration
    if configuration is None:
        return None
    try:
        _, rows = plant_capacity(plant)
    except PlantCapacity.DoesNotExist:
        return None
    refused = layout_refusal(rows, configuration.measurement_basis)
    return refused if refused in LAYOUT_REFUSALS else None


def single_axis_for_reference(rows: Sequence[Row]) -> bool:
    return bool(rows) and all(
        len(row.arrays) == 1 and row.arrays[0].mount == MountKind.SINGLE_AXIS for row in rows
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
    refused_ids = [
        plant.pk
        for plant in with_latest_capacity(plants.select_related("current_configuration"))
        if plant_layout_refusal(plant) is not None
    ]
    return plants.filter(pk__in=refused_ids)


def unserved_plant_ids(plants: QuerySet[Plant]) -> list[int]:
    return list(unserved_plants(plants).values_list("pk", flat=True))


def unserved_region_ids(plants: QuerySet[Plant]) -> list[int]:
    return list(unserved_plants(plants).values_list("region_id", flat=True))

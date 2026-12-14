from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from math import isfinite

from django.db import models
from django.utils.translation import gettext_lazy as _

from pyracast.errors import DomainError, ErrorCode
from pyracast.forecast_method.method import OPEN_BLEND_V2_MOUNT, OPEN_BLEND_V2_TRACKER
from pyracast.plants.capacity import (
    ARRAY_SHARES_SUM,
    EARLIER_DAY,
    POSITIVE_CAPACITY,
    SHARE_ONE,
    SHARE_QUANTUM,
    CapacityArray,
    OtherGenerationSpec,
    Row,
    StorageSpec,
)
from pyracast.plants.layout import LAYOUT_REFUSALS, layout_all_refusals, layout_refusal
from pyracast.plants.models import (
    ArrayPlacement,
    LicenceKind,
    MeasurementBasis,
    MethodIssueStatus,
    MountKind,
    SellerKind,
    ThermalClass,
    ValueSource,
)
from pyracast.plants.parameters import without_negative_zero
from pyracast.plants.regime import (
    LICENSED_ONLY_FIELD,
    LICENSED_SELLER_ERROR,
    LICENSED_SELLERS,
    OTHER_SELLER_ONLY_FIELD,
    SELLER_OTHER_REQUIRED,
    default_unlicensed_grid_level,
)

DEFAULT_ROOF_TILT = 10.0
DEFAULT_GAMMA_PDC = OPEN_BLEND_V2_TRACKER.gamma_pdc
SHARE_HALF = Decimal("0.500000")
HIGH_DC_WARNING_MW = 1000.0

CHOOSE_ONE = _("Choose one.")
WRITE_ONE_SENTENCE = _("Write one sentence.")
DIRECTION_NOT_APPLICABLE = _("Panel direction applies only to roof or fixed ground arrays.")
MOUNT_OTHER_NOT_APPLICABLE = _(
    "A mounting description applies only when mounting is Something else."
)
SELLER_UNLICENSED_FORBIDDEN = _("Seller is derived automatically for an unlicensed plant.")
SURPLUS_OWN_SITE_ONLY = _(
    "This question applies only when the plant's own site uses the energy first."
)
OVERRIDES_NOT_ALLOWED = _("Technical assumptions for this mounting are maintained by Pyracast.")
OVERRIDE_FIELD_INVALID = _("Enter a valid array override.")


class MountCard(models.TextChoices):
    ROOF = "roof", _("On a roof")
    GROUND_FIXED = "ground_fixed", _("On land, fixed")
    TRACKER = "tracker", _("On land, sun-tracking")
    OTHER = "other", _("Something else")


class PanelDirection(models.TextChoices):
    SOUTH = "south", _("South")
    SOUTH_EAST = "south_east", _("South-east")
    SOUTH_WEST = "south_west", _("South-west")
    EAST = "east", _("East")
    WEST = "west", _("West")
    NORTH_EAST = "north_east", _("North-east")
    NORTH_WEST = "north_west", _("North-west")
    NORTH = "north", _("North")
    EAST_WEST = "east_west", _("East and west (both)")
    SEVERAL_DIRECTIONS = "several_directions", _("Several directions")
    NOT_SURE = "not_sure", _("Not sure")


class RegistrationLicenceChoice(models.TextChoices):
    LICENSED = "licensed", _("Licensed")
    UNLICENSED_OWN_SITE = (
        "unlicensed_own_site",
        _("Unlicensed, its own site uses the energy first"),
    )
    UNLICENSED_ALL_GRID = (
        "unlicensed_all_grid",
        _("Unlicensed, all its energy goes to the grid"),
    )


class SurplusToGrid(models.TextChoices):
    YES = "yes", _("Yes")
    NO = "no", _("No")
    NOT_SURE = "not_sure", _("Not sure")


class SiteEquipmentChoice(models.TextChoices):
    NONE = "none", _("No")
    STORAGE = "storage", _("A battery")
    OTHER_GENERATION = "other_generation", _("Other generation")
    BOTH = "both", _("Both")


class RegistrationNotKnown(models.TextChoices):
    EXPORT_LIMIT = "export_limit", _("Grid export limit")
    INVERTER_CAPACITY = "inverter_capacity", _("Inverter power (AC)")
    MARKET_CODE = "market_code", _("Market (EIC) code")


class RegistrationWarning(models.TextChoices):
    DC_CAPACITY_HIGH = "dc_capacity_high", _("Panel power is over 1,000 MWp.")
    EXPORT_LIMIT_ABOVE_PANELS = (
        "export_limit_above_panels",
        _("The power in the licence or connection agreement is above the panel power."),
    )


DIRECTION_AZIMUTH: Mapping[str, float] = {
    PanelDirection.NORTH: 0.0,
    PanelDirection.NORTH_EAST: 45.0,
    PanelDirection.EAST: 90.0,
    PanelDirection.SOUTH_EAST: 135.0,
    PanelDirection.SOUTH: 180.0,
    PanelDirection.SOUTH_WEST: 225.0,
    PanelDirection.WEST: 270.0,
    PanelDirection.NORTH_WEST: 315.0,
}

SOUTHERN_OR_UNDECLARED_DIRECTIONS = frozenset(
    {
        PanelDirection.SOUTH,
        PanelDirection.SOUTH_EAST,
        PanelDirection.SOUTH_WEST,
        PanelDirection.NOT_SURE,
        PanelDirection.SEVERAL_DIRECTIONS,
    }
)

UNDECLARED_DIRECTIONS = frozenset({PanelDirection.NOT_SURE, PanelDirection.SEVERAL_DIRECTIONS})


@dataclass(frozen=True)
class ArrayOverride:
    position: int
    dc_share: Decimal | None = None
    placement: str | None = None
    tilt: float | None = None
    azimuth: float | None = None
    gamma_pdc: float | None = None
    thermal_class: str | None = None


@dataclass(frozen=True)
class RegistrationAnswers:
    name: str
    mount_card: str
    licence_choice: str
    dc_capacity_mw: float
    production_start: date
    site_equipment: str
    direction: str | None = None
    mount_other: str | None = None
    seller: str | None = None
    seller_other: str | None = None
    eic: str = ""
    permitted_power_mw: float | None = None
    surplus_to_grid: str | None = None
    array_overrides: tuple[ArrayOverride, ...] = ()


@dataclass(frozen=True)
class BuiltRegistration:
    candidate_row: Row
    measurement_basis: str
    measurement_basis_source: str
    arrays: tuple[CapacityArray, ...]
    dc_capacity_mw: float
    inverter_capacity_mw: float | None
    inverter_capacity_source: str | None
    export_limit_mw: float | None
    export_limit_source: str | None
    row_provenance: Mapping[str, str] = field(default_factory=dict)
    storage_present: bool = False
    other_generation_present: bool = False
    licence_kind: str = LicenceKind.LICENSED
    consumer_at_point: bool | None = None
    seller: str = SellerKind.SELF
    seller_source: str = ValueSource.DECLARED
    seller_other: str | None = None
    grid_level: str | None = None
    grid_level_source: str | None = None
    eic: str = ""
    forecast_unavailable_reason: MethodIssueStatus | None = None
    forecast_unavailable_reasons: tuple[MethodIssueStatus, ...] = ()
    not_known: tuple[RegistrationNotKnown, ...] = ()
    warnings: tuple[RegistrationWarning, ...] = ()


def equipment_presence(choice: str) -> tuple[bool, bool]:
    if choice == SiteEquipmentChoice.NONE:
        return False, False
    if choice == SiteEquipmentChoice.STORAGE:
        return True, False
    if choice == SiteEquipmentChoice.OTHER_GENERATION:
        return False, True
    if choice == SiteEquipmentChoice.BOTH:
        return True, True
    raise DomainError(ErrorCode.INVALID_REQUEST, CHOOSE_ONE, field="site_equipment")


def optimal_ground_tilt(latitude: float) -> float:
    """Northern-hemisphere Jacobson-Jadhav (2018) cubic optimal tilt rounded to whole degrees."""
    if not isfinite(latitude) or not (0.0 <= latitude <= 90.0):
        raise DomainError(ErrorCode.INVALID_REQUEST, field="latitude")
    phi = float(latitude)
    tilt = 1.3793 + phi * (1.2011 + phi * (-0.014404 + 0.000080509 * phi))
    clamped = min(90.0, max(0.0, tilt))
    return float(round(clamped))


def _fixed_arrays(
    *,
    direction: str,
    placement: str,
    tilt: float,
    thermal_class: str,
) -> tuple[CapacityArray, ...]:
    if direction == PanelDirection.EAST_WEST:
        return tuple(
            CapacityArray(
                dc_share=SHARE_HALF,
                placement=placement,
                mount=MountKind.FIXED,
                tilt=tilt,
                azimuth=azimuth,
                gamma_pdc=DEFAULT_GAMMA_PDC,
                thermal_class=thermal_class,
                provenance={
                    "dc_share": "assumed",
                    "tilt": "assumed",
                    "gamma_pdc": "assumed",
                    "thermal_class": "assumed",
                },
            )
            for azimuth in (90.0, 270.0)
        )
    undeclared = direction in UNDECLARED_DIRECTIONS
    azimuth = 180.0 if undeclared else DIRECTION_AZIMUTH[direction]
    provenance = {
        "tilt": "assumed",
        "gamma_pdc": "assumed",
        "thermal_class": "assumed",
    }
    if undeclared:
        provenance["azimuth"] = "assumed"
    return (
        CapacityArray(
            dc_share=SHARE_ONE,
            placement=placement,
            mount=MountKind.FIXED,
            tilt=tilt,
            azimuth=azimuth,
            gamma_pdc=DEFAULT_GAMMA_PDC,
            thermal_class=thermal_class,
            provenance=provenance,
        ),
    )


def prefill_roof(direction: str, latitude: float) -> tuple[CapacityArray, ...]:
    del latitude
    if direction not in PanelDirection.values:
        raise DomainError(ErrorCode.INVALID_REQUEST, CHOOSE_ONE, field="direction")
    return _fixed_arrays(
        direction=direction,
        placement=ArrayPlacement.ROOF,
        tilt=DEFAULT_ROOF_TILT,
        thermal_class=ThermalClass.SEMI_INTEGRATED,
    )


def prefill_ground_fixed(direction: str, latitude: float) -> tuple[CapacityArray, ...]:
    if direction not in PanelDirection.values:
        raise DomainError(ErrorCode.INVALID_REQUEST, CHOOSE_ONE, field="direction")
    tilt = (
        optimal_ground_tilt(latitude)
        if direction in SOUTHERN_OR_UNDECLARED_DIRECTIONS
        else DEFAULT_ROOF_TILT
    )
    return _fixed_arrays(
        direction=direction,
        placement=ArrayPlacement.GROUND,
        tilt=tilt,
        thermal_class=ThermalClass.FREESTANDING,
    )


def prefill_tracker(latitude: float) -> tuple[CapacityArray, ...]:
    del latitude
    mount = OPEN_BLEND_V2_MOUNT
    return (
        CapacityArray(
            dc_share=SHARE_ONE,
            placement=ArrayPlacement.GROUND,
            mount=MountKind.SINGLE_AXIS,
            axis_azimuth=mount.axis_azimuth,
            gcr=mount.gcr,
            max_angle=mount.max_angle,
            backtrack=mount.backtrack,
            gamma_pdc=DEFAULT_GAMMA_PDC,
            thermal_class=ThermalClass.FREESTANDING,
            provenance={
                "placement": "assumed",
                "axis_azimuth": "assumed",
                "gcr": "assumed",
                "max_angle": "assumed",
                "backtrack": "assumed",
                "gamma_pdc": "assumed",
                "thermal_class": "assumed",
            },
        ),
    )


def prefill_other(description: str) -> tuple[CapacityArray, ...]:
    cleaned = description.strip()
    if not cleaned:
        raise DomainError(ErrorCode.INVALID_REQUEST, WRITE_ONE_SENTENCE, field="mount_other")
    return (
        CapacityArray(
            dc_share=SHARE_ONE,
            placement=ArrayPlacement.GROUND,
            mount=MountKind.OTHER,
            other_description=cleaned,
            provenance={"placement": "assumed"},
        ),
    )


def apply_array_overrides(
    arrays: Sequence[CapacityArray],
    overrides: Sequence[ArrayOverride],
) -> tuple[CapacityArray, ...]:
    if not overrides:
        return tuple(arrays)
    result = list(arrays)
    seen: set[int] = set()
    for override in overrides:
        if override.position in seen or not (1 <= override.position <= len(result)):
            raise DomainError(
                ErrorCode.INVALID_REQUEST, OVERRIDE_FIELD_INVALID, field="array_overrides"
            )
        seen.add(override.position)
        current = result[override.position - 1]
        if current.mount != MountKind.FIXED:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, OVERRIDES_NOT_ALLOWED, field="array_overrides"
            )
        provenance = dict(current.provenance)
        dc_share = current.dc_share
        placement = current.placement
        tilt = current.tilt
        azimuth = current.azimuth
        gamma_pdc = current.gamma_pdc
        thermal_class = current.thermal_class
        if override.dc_share is not None:
            share = Decimal(override.dc_share).quantize(SHARE_QUANTUM)
            if not (Decimal("0") < share <= SHARE_ONE):
                raise DomainError(
                    ErrorCode.INVALID_REQUEST, ARRAY_SHARES_SUM, field="array_overrides"
                )
            dc_share = share
            provenance.pop("dc_share", None)
        if override.placement is not None:
            if override.placement not in ArrayPlacement.values:
                raise DomainError(
                    ErrorCode.INVALID_REQUEST, OVERRIDE_FIELD_INVALID, field="array_overrides"
                )
            placement = override.placement
            provenance.pop("placement", None)
        if override.tilt is not None:
            if (
                isinstance(override.tilt, bool)
                or not isfinite(override.tilt)
                or not (0.0 <= override.tilt <= 90.0)
            ):
                raise DomainError(
                    ErrorCode.INVALID_REQUEST, OVERRIDE_FIELD_INVALID, field="array_overrides"
                )
            tilt = float(override.tilt)
            provenance.pop("tilt", None)
        if override.azimuth is not None:
            if (
                isinstance(override.azimuth, bool)
                or not isfinite(override.azimuth)
                or not (0.0 <= override.azimuth < 360.0)
            ):
                raise DomainError(
                    ErrorCode.INVALID_REQUEST, OVERRIDE_FIELD_INVALID, field="array_overrides"
                )
            azimuth = float(override.azimuth)
            provenance.pop("azimuth", None)
        if override.gamma_pdc is not None:
            if (
                isinstance(override.gamma_pdc, bool)
                or not isfinite(override.gamma_pdc)
                or not (-0.01 <= override.gamma_pdc < 0.0)
            ):
                raise DomainError(
                    ErrorCode.INVALID_REQUEST, OVERRIDE_FIELD_INVALID, field="array_overrides"
                )
            gamma_pdc = float(override.gamma_pdc)
            provenance.pop("gamma_pdc", None)
        if override.thermal_class is not None:
            if override.thermal_class not in ThermalClass.values:
                raise DomainError(
                    ErrorCode.INVALID_REQUEST, OVERRIDE_FIELD_INVALID, field="array_overrides"
                )
            thermal_class = override.thermal_class
            provenance.pop("thermal_class", None)
        result[override.position - 1] = replace(
            current,
            dc_share=dc_share,
            placement=placement,
            tilt=tilt,
            azimuth=azimuth,
            gamma_pdc=gamma_pdc,
            thermal_class=thermal_class,
            provenance=provenance,
        )

    if sum((a.dc_share for a in result), Decimal(0)) != SHARE_ONE:
        raise DomainError(ErrorCode.INVALID_REQUEST, ARRAY_SHARES_SUM, field="array_overrides")
    return tuple(result)


def _check_positive_float(value: float, field_name: str) -> float:
    if isinstance(value, bool) or not isfinite(value) or value <= 0:
        raise DomainError(ErrorCode.INVALID_REQUEST, POSITIVE_CAPACITY, field=field_name)
    return float(without_negative_zero(value))


def build_registration(
    answers: RegistrationAnswers,
    *,
    latitude: float,
    today: date,
) -> BuiltRegistration:
    if answers.mount_card not in MountCard.values:
        raise DomainError(ErrorCode.INVALID_REQUEST, CHOOSE_ONE, field="mount_card")
    if answers.licence_choice not in RegistrationLicenceChoice.values:
        raise DomainError(ErrorCode.INVALID_REQUEST, CHOOSE_ONE, field="licence_choice")

    dc_mw = _check_positive_float(answers.dc_capacity_mw, "dc_capacity_mw")
    permitted_mw: float | None = None
    if answers.permitted_power_mw is not None:
        permitted_mw = _check_positive_float(answers.permitted_power_mw, "permitted_power_mw")

    if answers.production_start > today:
        raise DomainError(ErrorCode.INVALID_REQUEST, EARLIER_DAY, field="production_start")

    storage_present, other_generation_present = equipment_presence(answers.site_equipment)

    cleaned_mount_other = (answers.mount_other or "").strip()
    if answers.mount_card in (MountCard.ROOF, MountCard.GROUND_FIXED):
        if not answers.direction:
            raise DomainError(ErrorCode.INVALID_REQUEST, CHOOSE_ONE, field="direction")
        if cleaned_mount_other:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, MOUNT_OTHER_NOT_APPLICABLE, field="mount_other"
            )
        base_arrays = (
            prefill_roof(answers.direction, latitude)
            if answers.mount_card == MountCard.ROOF
            else prefill_ground_fixed(answers.direction, latitude)
        )
    elif answers.mount_card == MountCard.TRACKER:
        if answers.direction is not None:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, DIRECTION_NOT_APPLICABLE, field="direction"
            )
        if cleaned_mount_other:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, MOUNT_OTHER_NOT_APPLICABLE, field="mount_other"
            )
        if answers.array_overrides:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, OVERRIDES_NOT_ALLOWED, field="array_overrides"
            )
        base_arrays = prefill_tracker(latitude)
    else:
        if answers.direction is not None:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, DIRECTION_NOT_APPLICABLE, field="direction"
            )
        if answers.array_overrides:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, OVERRIDES_NOT_ALLOWED, field="array_overrides"
            )
        base_arrays = prefill_other(cleaned_mount_other)

    arrays = apply_array_overrides(base_arrays, answers.array_overrides)

    cleaned_eic = answers.eic.strip()
    cleaned_seller_other = (answers.seller_other or "").strip() or None

    if answers.licence_choice == RegistrationLicenceChoice.LICENSED:
        if answers.surplus_to_grid is not None:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, SURPLUS_OWN_SITE_ONLY, field="surplus_to_grid"
            )
        if answers.seller not in LICENSED_SELLERS:
            raise DomainError(ErrorCode.INVALID_REQUEST, LICENSED_SELLER_ERROR, field="seller")
        if answers.seller == SellerKind.OTHER and cleaned_seller_other is None:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, SELLER_OTHER_REQUIRED, field="seller_other"
            )
        if answers.seller != SellerKind.OTHER and cleaned_seller_other is not None:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, OTHER_SELLER_ONLY_FIELD, field="seller_other"
            )
        licence_kind = LicenceKind.LICENSED
        consumer_at_point: bool | None = None
        seller = answers.seller
        seller_source = ValueSource.DECLARED
        seller_other = cleaned_seller_other
        grid_level: str | None = None
        grid_level_source: str | None = None
        measurement_basis = MeasurementBasis.NET_EXPORT
        inverter_capacity_mw: float | None = None
        inverter_capacity_source: str | None = None
        export_limit_mw: float | None = permitted_mw
        export_limit_source: str | None = ValueSource.DECLARED if permitted_mw is not None else None
        row_provenance: dict[str, str] = {}
    else:
        if answers.seller is not None:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, SELLER_UNLICENSED_FORBIDDEN, field="seller"
            )
        if cleaned_seller_other is not None:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, SELLER_UNLICENSED_FORBIDDEN, field="seller_other"
            )
        if cleaned_eic:
            raise DomainError(ErrorCode.INVALID_REQUEST, LICENSED_ONLY_FIELD, field="eic")
        licence_kind = LicenceKind.UNLICENSED
        seller_other = None
        grid_level, grid_level_source = default_unlicensed_grid_level()
        seller_source = ValueSource.ASSUMED
        row_provenance = {}

        if answers.licence_choice == RegistrationLicenceChoice.UNLICENSED_ALL_GRID:
            if answers.surplus_to_grid is not None:
                raise DomainError(
                    ErrorCode.INVALID_REQUEST, SURPLUS_OWN_SITE_ONLY, field="surplus_to_grid"
                )
            consumer_at_point = False
            seller = SellerKind.INCUMBENT_SUPPLIER
            measurement_basis = MeasurementBasis.NET_EXPORT
            inverter_capacity_mw = None
            inverter_capacity_source = None
            export_limit_mw = permitted_mw
            export_limit_source = ValueSource.DECLARED if permitted_mw is not None else None
        else:
            if answers.surplus_to_grid not in SurplusToGrid.values:
                raise DomainError(ErrorCode.INVALID_REQUEST, CHOOSE_ONE, field="surplus_to_grid")
            consumer_at_point = True
            measurement_basis = MeasurementBasis.AC_GENERATION
            inverter_capacity_mw = permitted_mw
            if permitted_mw is not None:
                inverter_capacity_source = ValueSource.ASSUMED
                row_provenance["inverter_capacity_mw"] = "assumed"
            else:
                inverter_capacity_source = None
            if answers.surplus_to_grid == SurplusToGrid.YES:
                export_limit_mw = permitted_mw
                if permitted_mw is not None:
                    export_limit_source = ValueSource.ASSUMED
                    row_provenance["export_limit_mw"] = "assumed"
                else:
                    export_limit_source = None
                seller = SellerKind.INCUMBENT_SUPPLIER
            elif answers.surplus_to_grid == SurplusToGrid.NO:
                export_limit_mw = 0.0
                export_limit_source = ValueSource.DECLARED
                seller = SellerKind.NONE
            else:
                export_limit_mw = None
                export_limit_source = None
                seller = SellerKind.INCUMBENT_SUPPLIER

    candidate_row = Row(
        entry=1,
        first_day=answers.production_start,
        export_limit_mw=export_limit_mw,
        dc_capacity_mw=dc_mw,
        inverter_capacity_mw=inverter_capacity_mw,
        arrays=arrays,
        storage=StorageSpec(present=storage_present),
        other_generation=OtherGenerationSpec(present=other_generation_present),
        provenance=row_provenance,
    )
    refused = layout_refusal([candidate_row], measurement_basis)
    forecast_unavailable_reason = refused if refused in LAYOUT_REFUSALS else None
    forecast_unavailable_reasons = layout_all_refusals([candidate_row], measurement_basis)

    not_known: list[RegistrationNotKnown] = []
    if (
        answers.licence_choice == RegistrationLicenceChoice.UNLICENSED_OWN_SITE
        and inverter_capacity_mw is None
    ):
        not_known.append(RegistrationNotKnown.INVERTER_CAPACITY)
    if export_limit_mw is None:
        not_known.append(RegistrationNotKnown.EXPORT_LIMIT)
    if answers.licence_choice == RegistrationLicenceChoice.LICENSED and not cleaned_eic:
        not_known.append(RegistrationNotKnown.MARKET_CODE)

    warnings: list[RegistrationWarning] = []
    if dc_mw > HIGH_DC_WARNING_MW:
        warnings.append(RegistrationWarning.DC_CAPACITY_HIGH)
    if permitted_mw is not None and permitted_mw > dc_mw:
        warnings.append(RegistrationWarning.EXPORT_LIMIT_ABOVE_PANELS)

    return BuiltRegistration(
        candidate_row=candidate_row,
        measurement_basis=measurement_basis,
        measurement_basis_source=ValueSource.ASSUMED,
        arrays=arrays,
        dc_capacity_mw=dc_mw,
        inverter_capacity_mw=inverter_capacity_mw,
        inverter_capacity_source=inverter_capacity_source,
        export_limit_mw=export_limit_mw,
        export_limit_source=export_limit_source,
        row_provenance=row_provenance,
        storage_present=storage_present,
        other_generation_present=other_generation_present,
        licence_kind=licence_kind,
        consumer_at_point=consumer_at_point,
        seller=seller,
        seller_source=seller_source,
        seller_other=seller_other,
        grid_level=grid_level,
        grid_level_source=grid_level_source,
        eic=cleaned_eic,
        forecast_unavailable_reason=forecast_unavailable_reason,
        forecast_unavailable_reasons=forecast_unavailable_reasons,
        not_known=tuple(not_known),
        warnings=tuple(warnings),
    )

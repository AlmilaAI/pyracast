from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from math import isfinite

from django.db import models
from django.utils.translation import gettext_lazy as _

from pyracast.errors import UNEXPECTED, DomainError, ErrorCode
from pyracast.forecast_method.method import DEFAULT_TRACKER
from pyracast.plants.capacity import (
    ARRAY_SHARES_SUM,
    POSITIVE_CAPACITY,
    SHARE_ONE,
    SHARE_QUANTUM,
    CapacityArray,
    OtherGenerationSpec,
    Row,
    StorageSpec,
    assumed_array_for_mounting,
    check_production_start,
)
from pyracast.plants.models import (
    ArrayPlacement,
    LicenceKind,
    MeasurementBasis,
    MountingType,
    MountKind,
    SellerKind,
    ThermalClass,
    ValueSource,
)
from pyracast.plants.parameters import without_negative_zero
from pyracast.plants.regime import (
    ENDING_SCHEME_ONLY_FIELD,
    ENDING_SCHEMES,
    LICENSED_ONLY_FIELD,
    LICENSED_SCHEME_ERROR,
    LICENSED_SCHEMES,
    LICENSED_SELLER_ERROR,
    LICENSED_SELLERS,
    OTHER_SELLER_ONLY_FIELD,
    SELLER_OTHER_REQUIRED,
    UNLICENSED_SCHEME_ERROR,
    UNLICENSED_SCHEMES,
    default_unlicensed_grid_level,
)

DEFAULT_ROOF_TILT = 10.0
DEFAULT_GAMMA_PDC = DEFAULT_TRACKER.gamma_pdc
SHARE_HALF = Decimal("0.500000")
HIGH_DC_MW: Mapping[str, float] = {
    LicenceKind.LICENSED: 1000.0,
    LicenceKind.UNLICENSED: 25.0,
}

CHOOSE_ONE = _("Choose one.")
WRITE_ONE_SENTENCE = _("Write one sentence.")
DIRECTION_NOT_APPLICABLE = _("Panel direction applies only to roof or fixed ground arrays.")
MOUNT_OTHER_NOT_APPLICABLE = _(
    "A mounting description applies only when mounting is Something else."
)
SELLER_UNLICENSED_FORBIDDEN = _("Seller is derived automatically for an unlicensed plant.")
ZERO_EXPORT_OWN_SITE_ONLY = _(
    "This question applies only when the plant's own site uses the energy first."
)
OVERRIDES_NOT_ALLOWED = _("Technical assumptions for this mounting are maintained by Pyracast.")
OVERRIDE_FIELD_INVALID = _("Enter a valid array override.")


class MountCard(models.TextChoices):
    ROOF = "roof", _("On a roof")
    GROUND_FIXED = "ground_fixed", _("On land, fixed")
    TRACKER = "tracker", _("Single-axis tracker")
    DUAL_AXIS = "dual_axis", _("Dual-axis tracker")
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


class ZeroExportDevice(models.TextChoices):
    NO = "no", _("No")
    YES = "yes", _("Yes, nothing goes to the grid")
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
    DC_CAPACITY_HIGH = "dc_capacity_high", _("Panel power is very high for this licence.")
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
    eic_registered_name: str = ""
    scheme: str | None = None
    scheme_ends_on: date | None = None
    permitted_power_mw: float | None = None
    inverter_capacity_mw: float | None = None
    zero_export_device: str | None = None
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
    assumed_inverter_capacity_mw: float | None = None
    row_provenance: Mapping[str, str] = field(default_factory=dict)
    storage_present: bool = False
    other_generation_present: bool = False
    licence_kind: str = LicenceKind.LICENSED
    consumer_at_point: bool | None = None
    connection_power_mw: float | None = None
    seller: str = SellerKind.SELF
    seller_source: str = ValueSource.DECLARED
    seller_other: str | None = None
    grid_level: str | None = None
    grid_level_source: str | None = None
    eic: str = ""
    eic_registered_name: str = ""
    scheme: str | None = None
    scheme_ends_on: date | None = None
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
    return (assumed_array_for_mounting(MountingType.TRACKING),)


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


def apply_array_overrides(  # noqa: C901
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


def _licensed_seller(
    seller: str | None, seller_other: str | None
) -> tuple[str, ValueSource, str | None]:
    if seller is not None and seller not in LICENSED_SELLERS:
        raise DomainError(ErrorCode.INVALID_REQUEST, LICENSED_SELLER_ERROR, field="seller")
    if seller == SellerKind.OTHER and seller_other is None:
        raise DomainError(ErrorCode.INVALID_REQUEST, SELLER_OTHER_REQUIRED, field="seller_other")
    if seller != SellerKind.OTHER and seller_other is not None:
        raise DomainError(ErrorCode.INVALID_REQUEST, OTHER_SELLER_ONLY_FIELD, field="seller_other")
    if seller is None:
        return SellerKind.SELF, ValueSource.ASSUMED, None
    return seller, ValueSource.DECLARED, seller_other


def build_registration(  # noqa: C901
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
    inverter_capacity_mw: float | None = None
    inverter_capacity_source: str | None = None
    if answers.inverter_capacity_mw is not None:
        inverter_capacity_mw = _check_positive_float(
            answers.inverter_capacity_mw, "inverter_capacity_mw"
        )
        inverter_capacity_source = ValueSource.DECLARED

    check_production_start(answers.production_start, today)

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
    elif answers.mount_card in (MountCard.TRACKER, MountCard.DUAL_AXIS):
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
        base_arrays = (
            prefill_tracker(latitude)
            if answers.mount_card == MountCard.TRACKER
            else (assumed_array_for_mounting(MountingType.DUAL_AXIS),)
        )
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
    connection_power_mw: float | None = None
    assumed_inverter_mw: float | None = None

    cleaned_eic = answers.eic.strip()
    cleaned_eic_registered_name = answers.eic_registered_name.strip()
    cleaned_seller_other = (answers.seller_other or "").strip() or None

    if answers.licence_choice == RegistrationLicenceChoice.LICENSED:
        if answers.zero_export_device is not None:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, ZERO_EXPORT_OWN_SITE_ONLY, field="zero_export_device"
            )
        if cleaned_eic_registered_name and not cleaned_eic:
            raise DomainError(ErrorCode.INVALID_REQUEST, UNEXPECTED, field="eic_registered_name")
        seller, seller_source, seller_other = _licensed_seller(answers.seller, cleaned_seller_other)
        licence_kind = LicenceKind.LICENSED
        consumer_at_point: bool | None = None
        grid_level: str | None = None
        grid_level_source: str | None = None
        measurement_basis = MeasurementBasis.NET_EXPORT
        export_limit_mw: float | None = permitted_mw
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
        if cleaned_eic_registered_name:
            raise DomainError(
                ErrorCode.INVALID_REQUEST, LICENSED_ONLY_FIELD, field="eic_registered_name"
            )
        licence_kind = LicenceKind.UNLICENSED
        seller_other = None
        grid_level, grid_level_source = default_unlicensed_grid_level()
        seller_source = ValueSource.ASSUMED
        row_provenance = {}

        if answers.licence_choice == RegistrationLicenceChoice.UNLICENSED_ALL_GRID:
            if answers.zero_export_device is not None:
                raise DomainError(
                    ErrorCode.INVALID_REQUEST, ZERO_EXPORT_OWN_SITE_ONLY, field="zero_export_device"
                )
            consumer_at_point = False
            seller = SellerKind.INCUMBENT_SUPPLIER
            measurement_basis = MeasurementBasis.NET_EXPORT
            export_limit_mw = permitted_mw
        else:
            if answers.zero_export_device not in ZeroExportDevice.values:
                raise DomainError(ErrorCode.INVALID_REQUEST, CHOOSE_ONE, field="zero_export_device")
            consumer_at_point = True
            measurement_basis = MeasurementBasis.AC_GENERATION
            connection_power_mw = permitted_mw
            assumed_inverter_mw = permitted_mw
            if inverter_capacity_mw is None and assumed_inverter_mw is not None:
                inverter_capacity_mw = assumed_inverter_mw
                inverter_capacity_source = ValueSource.ASSUMED
                row_provenance["inverter_capacity_mw"] = "assumed"
            if answers.zero_export_device == ZeroExportDevice.YES:
                export_limit_mw = 0.0
                seller = SellerKind.NONE
            else:
                export_limit_mw = None
                seller = SellerKind.INCUMBENT_SUPPLIER

    if answers.scheme is not None:
        licensed = licence_kind == LicenceKind.LICENSED
        allowed_schemes = LICENSED_SCHEMES if licensed else UNLICENSED_SCHEMES
        if answers.scheme not in allowed_schemes:
            raise DomainError(
                ErrorCode.INVALID_REQUEST,
                LICENSED_SCHEME_ERROR if licensed else UNLICENSED_SCHEME_ERROR,
                field="scheme",
            )
    if answers.scheme_ends_on is not None and answers.scheme not in ENDING_SCHEMES:
        raise DomainError(
            ErrorCode.INVALID_REQUEST, ENDING_SCHEME_ONLY_FIELD, field="scheme_ends_on"
        )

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
    not_known: list[RegistrationNotKnown] = []
    if measurement_basis == MeasurementBasis.AC_GENERATION:
        if inverter_capacity_mw is None:
            not_known.append(RegistrationNotKnown.INVERTER_CAPACITY)
    elif export_limit_mw is None:
        not_known.append(RegistrationNotKnown.EXPORT_LIMIT)
    if answers.licence_choice == RegistrationLicenceChoice.LICENSED and not cleaned_eic:
        not_known.append(RegistrationNotKnown.MARKET_CODE)

    warnings: list[RegistrationWarning] = []
    if dc_mw > HIGH_DC_MW[licence_kind]:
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
        assumed_inverter_capacity_mw=assumed_inverter_mw,
        row_provenance=row_provenance,
        storage_present=storage_present,
        other_generation_present=other_generation_present,
        licence_kind=licence_kind,
        consumer_at_point=consumer_at_point,
        connection_power_mw=connection_power_mw,
        seller=seller,
        seller_source=seller_source,
        seller_other=seller_other,
        grid_level=grid_level,
        grid_level_source=grid_level_source,
        eic=cleaned_eic,
        eic_registered_name=cleaned_eic_registered_name,
        scheme=answers.scheme,
        scheme_ends_on=answers.scheme_ends_on,
        not_known=tuple(not_known),
        warnings=tuple(warnings),
    )

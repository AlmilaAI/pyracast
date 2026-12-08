from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from math import isfinite
from typing import TYPE_CHECKING, NoReturn, Self, TypeIs

from django.utils.translation import gettext_lazy as _

from pyracast.eic import AcceptedEic, EicRefusal, RefusedEic, check_eic_format, normalize_eic
from pyracast.errors import DomainError, ErrorCode
from pyracast.plants.models import (
    CONFIGURATION_PARAMETERS,
    MeasurementBasis,
    MountingType,
    Plant,
    PlantConfiguration,
    PlantSubmission,
)
from pyracast.regions.operations import require_name

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise

CAPACITY_REFUSED = _("Enter a number greater than zero.")
MOUNTING_REQUIRED = _("Choose the panel mounting.")
PRODUCTION_START_REQUIRED = _("Choose the production start date.")
EIC_MISTYPED = _("This code looks mistyped. Check each character.")
EIC_REFUSALS: Mapping[EicRefusal, StrOrPromise] = {
    EicRefusal.LENGTH: _("Enter 16 characters."),
    EicRefusal.CHARACTERS: _("Use only letters A-Z, digits or hyphens."),
    EicRefusal.SHAPE: EIC_MISTYPED,
    EicRefusal.MISTYPED: EIC_MISTYPED,
}


def _refuse(field: str, message: StrOrPromise) -> NoReturn:
    raise DomainError(ErrorCode.INVALID_REQUEST, message, field=field)


def require_eic_format(value: str) -> str:
    if not normalize_eic(value):
        return ""
    match check_eic_format(value):
        case AcceptedEic(code=code):
            return code
        case RefusedEic(reason=reason):
            _refuse("eic", EIC_REFUSALS[reason])


def without_negative_zero[T](value: T) -> T | float:
    """A number is its float, as PostgreSQL returns a stored double precision, and a negative
    zero is zero, whose sign PostgreSQL keeps when one is stored. A boolean is not a number."""
    if isinstance(value, int | float) and not isinstance(value, bool):
        return 0.0 if value == 0 else float(value)
    return value


def _finite(value: object) -> TypeIs[float]:
    return isinstance(value, int | float) and not isinstance(value, bool) and isfinite(value)


@dataclass(frozen=True)
class PlantParameters:
    name: str
    production_start: date
    mounting_type: str
    eic: str = ""
    inverter_capacity_mw: float | None = None
    measurement_basis: str = MeasurementBasis.NET_EXPORT

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", require_name(self.name))
        inverter = self.inverter_capacity_mw
        if inverter is not None and not (_finite(inverter) and inverter > 0):
            _refuse("inverter_capacity_mw", CAPACITY_REFUSED)
        if self.measurement_basis not in MeasurementBasis.values:
            _refuse("measurement_basis", _("Choose a meter point."))
        if self.mounting_type not in MountingType.values:
            _refuse("mounting_type", MOUNTING_REQUIRED)
        object.__setattr__(self, "eic", require_eic_format(self.eic))
        object.__setattr__(self, "inverter_capacity_mw", without_negative_zero(inverter))

    def declared(self) -> dict[str, object]:
        return {field: getattr(self, field) for field in CONFIGURATION_PARAMETERS}

    @classmethod
    def of(cls, name: str, record: PlantSubmission | PlantConfiguration) -> Self:
        return cls(name, **{field: getattr(record, field) for field in CONFIGURATION_PARAMETERS})


def declaration(plant: Plant) -> PlantSubmission | PlantConfiguration | None:
    """The values a plant declares: its submission while that awaits approval, otherwise its
    current configuration. Reads the plant's cached relations."""
    submission: PlantSubmission | None = getattr(plant, "submission", None)
    if (
        submission is not None
        and submission.base_configuration_id == plant.current_configuration_id
    ):
        return submission
    return plant.current_configuration


def declared_parameters(plant: Plant) -> PlantParameters | None:
    record = declaration(plant)
    return None if record is None else PlantParameters.of(plant.name, record)

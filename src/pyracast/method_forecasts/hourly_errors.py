from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

_FOUR_PLACES = Decimal("0.0001")
_ZERO = Decimal("0")


def round4(value: Decimal) -> float:
    return float(value.quantize(_FOUR_PLACES, rounding=ROUND_HALF_UP))


@dataclass(slots=True)
class HourlyErrors:
    """Unrounded sums of one forecast's hourly errors; MWh over an hour is also its mean MW."""

    hours: int = 0
    absolute: Decimal = _ZERO
    signed: Decimal = _ZERO
    beyond_tolerance: Decimal = _ZERO
    metered: Decimal = _ZERO
    outside: int = 0

    def add(self, forecast: Decimal, meter: Decimal, tolerance_share: Decimal) -> None:
        error = forecast - meter
        self.hours += 1
        self.absolute += abs(error)
        self.signed += error
        excess = abs(error) - tolerance_share * forecast
        self.beyond_tolerance += max(_ZERO, excess)
        self.metered += meter
        self.outside += excess > 0

    def include(self, other: HourlyErrors) -> None:
        self.hours += other.hours
        self.absolute += other.absolute
        self.signed += other.signed
        self.beyond_tolerance += other.beyond_tolerance
        self.metered += other.metered
        self.outside += other.outside

    @property
    def mean_absolute(self) -> Decimal:
        return self.absolute / self.hours

    @property
    def mean_signed(self) -> Decimal:
        return self.signed / self.hours

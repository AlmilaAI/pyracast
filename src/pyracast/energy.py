from decimal import (
    MAX_EMAX,
    MIN_EMIN,
    ROUND_HALF_UP,
    Decimal,
    DecimalException,
    Inexact,
    Overflow,
    Underflow,
    localcontext,
)
from typing import Literal

ENERGY_QUANTUM_MWH = Decimal("0.000001")
ENERGY_MAX_MWH = Decimal("1000000000")
ZERO_ENERGY_MWH = Decimal("0.000000")
ENERGY_ROUNDING = ROUND_HALF_UP

type EnergyInputUnit = Literal["kW", "MW", "kWh", "MWh"]

_VALID_UNITS: frozenset[str] = frozenset(("kW", "MW", "kWh", "MWh"))
_HOUR_FRACTIONS: dict[int, Decimal] = {
    15: Decimal("0.25"),
    30: Decimal("0.5"),
    60: Decimal("1"),
}


def interval_energy_to_mwh(value: Decimal, unit: EnergyInputUnit, minutes: int = 60) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("Energy must be a finite Decimal.")
    if unit not in _VALID_UNITS:
        raise ValueError(f"Unsupported energy unit: {unit!r}.")
    hour_fraction = _HOUR_FRACTIONS.get(minutes)
    if hour_fraction is None:
        raise ValueError(f"Unsupported interval length: {minutes!r}.")
    if value == 0:
        return Decimal(0)
    digits = len(value.as_tuple().digits)
    try:
        # Wide precision with Inexact trapped preserves every input digit without silent rounding.
        with localcontext(
            prec=max(28, digits + 4),
            Emin=MIN_EMIN,
            Emax=MAX_EMAX,
        ) as ctx:
            ctx.traps[Inexact] = True
            ctx.traps[Overflow] = True
            ctx.traps[Underflow] = True
            converted = value * hour_fraction if unit in ("kW", "MW") else value
            if unit in ("kW", "kWh"):
                converted = converted.scaleb(-3)
    except DecimalException as exc:
        raise ValueError("Energy value out of decimal range.") from exc
    return converted


def quantize_energy_mwh(value_mwh: Decimal, *, allow_negative: bool = False) -> Decimal:
    if not isinstance(value_mwh, Decimal) or not value_mwh.is_finite():
        raise ValueError("Energy must be a finite Decimal.")
    if value_mwh == 0:
        return ZERO_ENERGY_MWH
    if not allow_negative and value_mwh < 0:
        raise ValueError("Energy must be non-negative.")
    if value_mwh.copy_abs() >= ENERGY_MAX_MWH:
        raise ValueError("Energy exceeds storage range.")
    if value_mwh.adjusted() < -7:
        return ZERO_ENERGY_MWH
    with localcontext(prec=max(28, value_mwh.adjusted() + 8)):
        rounded = value_mwh.quantize(ENERGY_QUANTUM_MWH, rounding=ENERGY_ROUNDING)
    if rounded == 0:
        return ZERO_ENERGY_MWH
    if rounded.copy_abs() >= ENERGY_MAX_MWH:
        raise ValueError("Energy exceeds storage range.")
    return rounded


def quantize_interval_energy_mwh(
    value: Decimal,
    unit: EnergyInputUnit,
    minutes: int = 60,
    *,
    allow_negative: bool = False,
) -> Decimal:
    return quantize_energy_mwh(
        interval_energy_to_mwh(value, unit, minutes),
        allow_negative=allow_negative,
    )

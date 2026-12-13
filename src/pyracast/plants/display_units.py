from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Literal, TypedDict

from django.utils import timezone

from pyracast.plants.capacity import in_force, local_day, plant_capacity
from pyracast.plants.models import LicenceKind, Plant
from pyracast.plants.regime import plant_regime

type DisplayRegime = Literal["licensed", "unlicensed", "not_recorded"]
type EnergyUnit = Literal["MWh", "kWh"]
type PowerUnit = Literal["MW", "kW"]
type DcPowerUnit = Literal["MWp", "kWp"]
type AcPowerUnit = Literal["MW AC", "kW AC"]
type UnitScale = Literal[1, 1000]

DISPLAY_REGIMES: tuple[DisplayRegime, ...] = ("licensed", "unlicensed", "not_recorded")
ENERGY_UNITS: tuple[EnergyUnit, ...] = ("MWh", "kWh")
POWER_UNITS: tuple[PowerUnit, ...] = ("MW", "kW")
DC_POWER_UNITS: tuple[DcPowerUnit, ...] = ("MWp", "kWp")
AC_POWER_UNITS: tuple[AcPowerUnit, ...] = ("MW AC", "kW AC")
UNIT_SCALES: tuple[UnitScale, ...] = (1, 1000)


class DisplayUnitsPayload(TypedDict):
    regime: DisplayRegime
    energy: EnergyUnit
    power: PowerUnit
    dc_power: DcPowerUnit
    ac_power: AcPowerUnit
    scale: UnitScale
    summary_step: float
    summary_decimals: int
    hourly_step: float
    hourly_decimals: int


@dataclass(frozen=True, slots=True)
class DisplayUnits:
    regime: DisplayRegime
    energy: EnergyUnit
    power: PowerUnit
    dc_power: DcPowerUnit
    ac_power: AcPowerUnit
    scale: UnitScale
    summary_step: float
    summary_decimals: int
    hourly_step: float
    hourly_decimals: int

    @property
    def summary_quantum_mwh(self) -> Decimal:
        return Decimal(1).scaleb(-(self.summary_decimals + (3 if self.scale == 1000 else 0)))

    @property
    def excel_summary_format(self) -> str:
        return _excel_format(self.summary_decimals)

    @property
    def excel_hourly_format(self) -> str:
        return _excel_format(self.hourly_decimals)

    def scale_mwh(self, value: float | None) -> float | None:
        if value is None or self.scale == 1:
            return value
        return float(Decimal(repr(value)).scaleb(3))

    def as_dict(self) -> DisplayUnitsPayload:
        return {
            "regime": self.regime,
            "energy": self.energy,
            "power": self.power,
            "dc_power": self.dc_power,
            "ac_power": self.ac_power,
            "scale": self.scale,
            "summary_step": self.summary_step,
            "summary_decimals": self.summary_decimals,
            "hourly_step": self.hourly_step,
            "hourly_decimals": self.hourly_decimals,
        }

    @classmethod
    def from_payload(cls, data: DisplayUnits | Mapping[str, Any] | None) -> DisplayUnits:
        if data is None:
            return display_units_for(None, None)
        if not isinstance(data, Mapping):
            return data
        return cls(
            regime=data["regime"],
            energy=data["energy"],
            power=data["power"],
            dc_power=data["dc_power"],
            ac_power=data["ac_power"],
            scale=data["scale"],
            summary_step=float(data["summary_step"]),
            summary_decimals=int(data["summary_decimals"]),
            hourly_step=float(data["hourly_step"]),
            hourly_decimals=int(data["hourly_decimals"]),
        )


def _excel_format(decimals: int) -> str:
    return "#,##0" if decimals == 0 else f"#,##0.{'0' * decimals}"


def _mwh_decimals(dc_capacity_mw: float | None) -> int:
    if dc_capacity_mw is None or dc_capacity_mw >= 10:
        return 2
    if dc_capacity_mw >= 0.1:
        return 3
    if dc_capacity_mw >= 0.01:
        return 4
    return 5


def display_units_for(dc_capacity_mw: float | None, licence_kind: str | None) -> DisplayUnits:
    mwh_decimals = _mwh_decimals(dc_capacity_mw)
    if licence_kind == LicenceKind.UNLICENSED:
        summary_decimals = max(0, mwh_decimals - 3)
        hourly_decimals = summary_decimals
        return DisplayUnits(
            regime="unlicensed",
            energy="kWh",
            power="kW",
            dc_power="kWp",
            ac_power="kW AC",
            scale=1000,
            summary_step=float(Decimal(1).scaleb(-summary_decimals)),
            summary_decimals=summary_decimals,
            hourly_step=float(Decimal(1).scaleb(-hourly_decimals)),
            hourly_decimals=hourly_decimals,
        )
    regime: DisplayRegime = "licensed" if licence_kind == LicenceKind.LICENSED else "not_recorded"
    summary_decimals = mwh_decimals
    hourly_decimals = max(summary_decimals, 3)
    return DisplayUnits(
        regime=regime,
        energy="MWh",
        power="MW",
        dc_power="MWp",
        ac_power="MW AC",
        scale=1,
        summary_step=float(Decimal(1).scaleb(-summary_decimals)),
        summary_decimals=summary_decimals,
        hourly_step=float(Decimal(1).scaleb(-hourly_decimals)),
        hourly_decimals=hourly_decimals,
    )


def plant_display_units(plant: Plant, *, today: date | None = None) -> DisplayUnits:
    day = today if today is not None else local_day(timezone.now(), plant.region.timezone)
    _, capacity_rows = plant_capacity(plant)
    capacity_row = in_force(capacity_rows, day) or (capacity_rows[0] if capacity_rows else None)
    dc_mw = capacity_row.dc_capacity_mw if capacity_row is not None else None
    loaded_regime = plant_regime(plant)
    regime_row = in_force(loaded_regime[1], day) if loaded_regime is not None else None
    licence_kind = regime_row.licence_kind if regime_row is not None else None
    return display_units_for(dc_mw, licence_kind)

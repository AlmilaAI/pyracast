from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from typing import Any, Literal, TypedDict

from django.db.models import Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

from pyracast.energy import ENERGY_ROUNDING
from pyracast.plants.capacity import decode_capacity_rows, in_force, local_day
from pyracast.plants.models import (
    LicenceKind,
    Plant,
    PlantCapacity,
    PlantCapacityRow,
    PlantConfiguration,
    PlantRegime,
    PlantRegimeRow,
)
from pyracast.plants.regime import decode_regime_rows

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


def round_energy_decimal(value: float | Decimal, *, scale: int = 1, decimals: int) -> Decimal:
    stored = value if isinstance(value, Decimal) else Decimal(repr(value))
    if scale == 1000:
        stored = stored.scaleb(3)
    quantum = Decimal(1).scaleb(-decimals)
    precision = max(28, stored.adjusted() + decimals + 2) if stored else 28
    with localcontext(prec=precision):
        rounded = stored.quantize(quantum, rounding=ENERGY_ROUNDING)
    return rounded if rounded else Decimal(0).quantize(quantum)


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
    def hourly_quantum_mwh(self) -> Decimal:
        return Decimal(1).scaleb(-(self.hourly_decimals + (3 if self.scale == 1000 else 0)))

    def fits_hourly_step(self, energy_mwh: Decimal) -> bool:
        tup = energy_mwh.as_tuple()
        if not isinstance(tup.exponent, int):
            return False
        if energy_mwh == 0:
            return True
        idx = len(tup.digits) - 1
        while tup.digits[idx] == 0:
            idx -= 1
        trailing = len(tup.digits) - 1 - idx
        min_exponent = -(self.hourly_decimals + (3 if self.scale == 1000 else 0))
        return tup.exponent + trailing >= min_exponent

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

    def scale_decimal_mwh(self, value: Decimal | None) -> Decimal | None:
        if value is None or self.scale == 1:
            return value
        return value.scaleb(3)

    def round_summary(self, value: float | None) -> float | None:
        if value is None:
            return None
        rounded = round_energy_decimal(value, scale=self.scale, decimals=self.summary_decimals)
        return float(rounded) if rounded else 0.0

    def round_hourly(self, value: float | None) -> float | None:
        if value is None:
            return None
        rounded = round_energy_decimal(value, scale=self.scale, decimals=self.hourly_decimals)
        return float(rounded) if rounded else 0.0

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


def _annotated_dc_mw(plant: Plant, day: date) -> float | None:
    version = getattr(plant, "capacity_version", None)
    if version is None:
        return None
    rows = decode_capacity_rows(version["rows"])
    row = in_force(rows, day) or (rows[0] if rows else None)
    return row.dc_capacity_mw if row is not None else None


def _annotated_licence_kind(plant: Plant, day: date) -> str | None:
    version = getattr(plant, "regime_version", None)
    if version is None:
        return None
    row = in_force(decode_regime_rows(version["rows"]), day)
    return row.licence_kind if row is not None else None


def _scalar_expressions(plant_id: int, day: date) -> tuple[Any, Any]:
    latest_capacity = (
        PlantCapacity.objects.filter(plant_id=plant_id).order_by("-revision").values("pk")[:1]
    )
    in_force_dc = (
        PlantCapacityRow.objects.filter(capacity_id=Subquery(latest_capacity), first_day__lte=day)
        .order_by("-first_day")
        .values("dc_capacity_mw")[:1]
    )
    earliest_dc = (
        PlantCapacityRow.objects.filter(capacity_id=Subquery(latest_capacity))
        .order_by("first_day")
        .values("dc_capacity_mw")[:1]
    )
    latest_regime = (
        PlantRegime.objects.filter(plant_id=plant_id).order_by("-revision").values("pk")[:1]
    )
    in_force_licence = (
        PlantRegimeRow.objects.filter(regime_id=Subquery(latest_regime), first_day__lte=day)
        .order_by("-first_day")
        .values("licence_kind")[:1]
    )
    return Coalesce(Subquery(in_force_dc), Subquery(earliest_dc)), Subquery(in_force_licence)


def _scalar_inputs(plant_id: int, day: date) -> tuple[float | None, str | None]:
    dc_expr, licence_expr = _scalar_expressions(plant_id, day)
    row = Plant.objects.filter(pk=plant_id).values_list(dc_expr, licence_expr).first()
    return (row[0], row[1]) if row is not None else (None, None)


def plant_display_units(plant: Plant, *, today: date | None = None) -> DisplayUnits:
    day = today if today is not None else local_day(timezone.now(), plant.region.timezone)
    if hasattr(plant, "capacity_version") and hasattr(plant, "regime_version"):
        dc_mw = _annotated_dc_mw(plant, day)
        licence_kind = _annotated_licence_kind(plant, day)
    else:
        dc_mw, licence_kind = _scalar_inputs(plant.pk, day)
    return display_units_for(dc_mw, licence_kind)


def plant_display_units_and_configuration(
    plant: Plant,
    *,
    today: date,
    configuration: PlantConfiguration | None,
) -> tuple[DisplayUnits, PlantConfiguration | None]:
    if configuration is not None or (
        hasattr(plant, "capacity_version") and hasattr(plant, "regime_version")
    ):
        return plant_display_units(plant, today=today), configuration
    dc_expr, licence_expr = _scalar_expressions(plant.pk, today)
    loaded = (
        Plant.objects.select_related("current_configuration")
        .annotate(_display_dc_mw=dc_expr, _display_licence_kind=licence_expr)
        .get(pk=plant.pk)
    )
    return (
        display_units_for(
            getattr(loaded, "_display_dc_mw", None),
            getattr(loaded, "_display_licence_kind", None),
        ),
        loaded.current_configuration,
    )

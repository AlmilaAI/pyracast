from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

from pyracast.error_cost import DeviationTerms, Direction, ImbalanceTerms, PriceSteps
from pyracast.market_rules.register import Entry, on_day

_DIRECTION_CODE: dict[Direction, str] = {
    Direction.SHORT: "deficit",
    Direction.SURPLUS: "surplus",
    Direction.BALANCED: "balanced",
}

_STEPPED_CODES = (
    "imbalance.lowPriceThreshold",
    "imbalance.lowPriceBase",
    "market.priceCeiling",
    "imbalance.ceilingStep",
)
_KUPST_CODES = (
    "kupst.tolerance.licensed",
    "kupst.coefficient.licensed",
    "kupst.priceFloor",
)


@dataclass(frozen=True, slots=True)
class DayRates:
    quarter_hour: bool
    formula: Literal["plain", "stepped"] | None
    imbalance_terms: Mapping[Direction, ImbalanceTerms] | None
    deviation_terms: DeviationTerms | None
    many_faults_threshold: int | None
    many_faults_coefficient: Decimal | None
    used_entries: Mapping[str, Entry]

    @property
    def complete(self) -> bool:
        return (
            not self.quarter_hour
            and self.formula is not None
            and self.imbalance_terms is not None
            and self.deviation_terms is not None
        )


def _require_number(rates: Mapping[str, Entry], code: str) -> Decimal:
    value = rates[code].values[code]
    if not isinstance(value, Decimal):
        raise ValueError(code)
    return value


def _optional_number(rates: Mapping[str, Entry], code: str) -> Decimal | None:
    entry = rates.get(code)
    if entry is None:
        return None
    value = entry.values.get(code)
    return value if isinstance(value, Decimal) else None


def resolve_imbalance_terms(
    rates: Mapping[str, Entry],
) -> tuple[Literal["plain", "stepped"], dict[Direction, ImbalanceTerms], list[str]]:
    formula = rates["imbalance.formula"].values["imbalance.formula"]
    if formula not in {"plain", "stepped"}:
        raise ValueError("Unknown formula")
    used = ["imbalance.formula"]
    steps: PriceSteps | None = None
    if formula == "stepped":
        steps = PriceSteps(
            _require_number(rates, "imbalance.lowPriceThreshold"),
            _require_number(rates, "imbalance.lowPriceBase"),
            _require_number(rates, "market.priceCeiling"),
            Decimal(1) + _require_number(rates, "imbalance.ceilingStep"),
        )
        used.extend(_STEPPED_CODES)
    by_direction: dict[Direction, ImbalanceTerms] = {}
    for direction, suffix in _DIRECTION_CODE.items():
        k_code = f"imbalance.k.{suffix}"
        l_code = f"imbalance.l.{suffix}"
        by_direction[direction] = ImbalanceTerms(
            _require_number(rates, k_code),
            _require_number(rates, l_code),
            steps,
        )
        used.extend((k_code, l_code))
    formula_name: Literal["plain", "stepped"] = "stepped" if formula == "stepped" else "plain"
    return formula_name, by_direction, used


def resolve_deviation_terms(rates: Mapping[str, Entry]) -> DeviationTerms:
    return DeviationTerms(
        _require_number(rates, "kupst.tolerance.licensed"),
        _require_number(rates, "kupst.coefficient.licensed"),
        _require_number(rates, "kupst.priceFloor"),
    )


def day_rates(lines: dict[str, list[Entry]], day: date) -> DayRates:
    rates = on_day(lines, day)
    if "balancing.quarterHour" in rates:
        return DayRates(
            quarter_hour=True,
            formula=None,
            imbalance_terms=None,
            deviation_terms=None,
            many_faults_threshold=None,
            many_faults_coefficient=None,
            used_entries={"balancing.quarterHour": rates["balancing.quarterHour"]},
        )
    try:
        imbalance = resolve_imbalance_terms(rates)
    except KeyError, ValueError:
        imbalance = None
    try:
        deviation: DeviationTerms | None = resolve_deviation_terms(rates)
    except KeyError, ValueError:
        deviation = None
    many_faults_raw = _optional_number(rates, "kupst.manyFaults")
    many_faults = int(many_faults_raw) if many_faults_raw is not None else None
    many_faults_coeff = _optional_number(rates, "kupst.coefficient.licensedManyFaults")
    used_codes: list[str] = []
    if imbalance is not None:
        used_codes.extend(imbalance[2])
    if deviation is not None:
        used_codes.extend(_KUPST_CODES)
    if many_faults is not None:
        used_codes.append("kupst.manyFaults")
    if many_faults_coeff is not None:
        used_codes.append("kupst.coefficient.licensedManyFaults")
    return DayRates(
        quarter_hour=False,
        formula=imbalance[0] if imbalance is not None else None,
        imbalance_terms=imbalance[1] if imbalance is not None else None,
        deviation_terms=deviation,
        many_faults_threshold=many_faults,
        many_faults_coefficient=many_faults_coeff,
        used_entries={code: rates[code] for code in used_codes if code in rates},
    )


def licensed_tolerance(lines: dict[str, list[Entry]], day: date) -> Decimal:
    value = _optional_number(on_day(lines, day), "kupst.tolerance.licensed")
    if value is None:
        raise LookupError(f"kupst.tolerance.licensed missing on {day.isoformat()}")
    return value

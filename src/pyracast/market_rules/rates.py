from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import chain
from typing import Literal

from pyracast.error_cost import (
    DeviationTerms,
    Direction,
    ImbalanceTerms,
    PriceLimits,
    PriceSteps,
    SupportTerms,
)
from pyracast.market_rules.catalog import RULES
from pyracast.market_rules.register import Entry, history, on_day, timeline

_DIRECTION_CODE: dict[Direction, str] = {
    Direction.SHORT: "deficit",
    Direction.SURPLUS: "surplus",
    Direction.BALANCED: "balanced",
}

_STEPPED_CODES = (
    "imbalance.lowPriceThreshold",
    "imbalance.lowPriceBase",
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
    support_terms: SupportTerms | None = None

    @property
    def complete(self) -> bool:
        return (
            not self.quarter_hour
            and self.imbalance_terms is not None
            and self.imbalance_terms.keys() == set(Direction)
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


def _resolve_formula_steps(
    rates: Mapping[str, Entry],
) -> tuple[Literal["plain", "stepped"], PriceSteps | None, list[str]]:
    formula = rates["imbalance.formula"].values["imbalance.formula"]
    if formula not in {"plain", "stepped"}:
        raise ValueError("Unknown formula")
    used = ["imbalance.formula"]
    steps: PriceSteps | None = None
    if formula == "stepped":
        steps = PriceSteps(
            _require_number(rates, "imbalance.lowPriceThreshold"),
            _require_number(rates, "imbalance.lowPriceBase"),
            Decimal(1) + _require_number(rates, "imbalance.ceilingStep"),
        )
        used.extend(_STEPPED_CODES)
    formula_name: Literal["plain", "stepped"] = "stepped" if formula == "stepped" else "plain"
    return formula_name, steps, used


def day_ahead_ceiling(day: date) -> Decimal:
    """The highest day-ahead price in TL/MWh; with none on record the highest the console takes."""
    code = "market.priceCeiling"
    on_record = _optional_number(on_day(timeline(history()), day), code)
    return Decimal(RULES[code].maximum) if on_record is None else on_record


def price_limits(rates: Mapping[str, Entry]) -> PriceLimits:
    floor = _require_number(rates, "market.priceFloor")
    ptf = _require_number(rates, "market.priceCeiling")
    code = "market.balancingPriceCeiling"
    smf = _require_number(rates, code) if code in rates else ptf
    if not 0 <= floor < min(ptf, smf):
        raise ValueError("Invalid market limits")
    return PriceLimits(floor, ptf, smf)


def resolve_imbalance_terms(
    rates: Mapping[str, Entry],
    *,
    direction: Direction | None = None,
) -> tuple[Literal["plain", "stepped"], dict[Direction, ImbalanceTerms], list[str]]:
    formula_name, steps, used = _resolve_formula_steps(rates)
    limits = price_limits(rates)
    used.extend(
        code
        for code in ("market.priceFloor", "market.priceCeiling", "market.balancingPriceCeiling")
        if code in rates
    )
    by_direction: dict[Direction, ImbalanceTerms] = {}
    targets = (
        ((direction, _DIRECTION_CODE[direction]),)
        if direction is not None
        else tuple(_DIRECTION_CODE.items())
    )
    for item_direction, suffix in targets:
        k_code = f"imbalance.k.{suffix}"
        l_code = f"imbalance.l.{suffix}"
        try:
            by_direction[item_direction] = ImbalanceTerms(
                _require_number(rates, k_code),
                _require_number(rates, l_code),
                steps,
                limits,
                not rates["imbalance.formula"].decision.is_final,
            )
        except KeyError, ValueError:
            if direction is not None:
                raise
            continue
        used.extend((k_code, l_code))
    if not by_direction:
        raise KeyError("imbalance")
    return formula_name, by_direction, used


def resolve_deviation_terms(rates: Mapping[str, Entry]) -> DeviationTerms:
    return DeviationTerms(
        _require_number(rates, "kupst.tolerance.licensed"),
        _require_number(rates, "kupst.coefficient.licensed"),
        _require_number(rates, "kupst.priceFloor"),
    )


def day_rates(lines: dict[str, list[Entry]], day: date) -> DayRates:
    # Business rule: rates, fees and ceilings are those of the delivery day. A past day keeps the
    # values of its time when new ones begin.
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
        imbalance: (
            tuple[Literal["plain", "stepped"], dict[Direction, ImbalanceTerms], list[str]] | None
        ) = resolve_imbalance_terms(rates)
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
    try:
        support: SupportTerms | None = SupportTerms(
            _require_number(rates, "imbalance.lowPriceThreshold"),
            _require_number(rates, "yekdem.solarJ"),
            price_limits(rates),
        )
        used_codes.append("yekdem.solarJ")
    except KeyError, ValueError:
        support = None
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
        support_terms=support,
        formula=imbalance[0] if imbalance is not None else None,
        imbalance_terms=imbalance[1] if imbalance is not None else None,
        deviation_terms=deviation,
        many_faults_threshold=many_faults,
        many_faults_coefficient=many_faults_coeff,
        used_entries={code: rates[code] for code in used_codes if code in rates},
    )


def first_unpriced_day(entries: list[Entry], proposal: Entry) -> date | None:
    """First day whose costs can be calculated now but not once the proposal is recorded."""
    before, after = timeline(entries), timeline([proposal, *entries])
    versions = chain(*before.values(), *after.values())
    for day in sorted({entry.decision.first_day for entry in versions}):
        if day_rates(before, day).complete and not day_rates(after, day).complete:
            return day
    return None


def licensed_tolerance(lines: dict[str, list[Entry]], day: date) -> Decimal:
    value = _optional_number(on_day(lines, day), "kupst.tolerance.licensed")
    if value is None:
        raise LookupError(f"kupst.tolerance.licensed missing on {day.isoformat()}")
    return value

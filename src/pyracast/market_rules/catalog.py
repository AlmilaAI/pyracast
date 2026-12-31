from dataclasses import dataclass

from django.utils.translation import gettext_noop as _


@dataclass(frozen=True)
class Rule:
    title: str
    unit: str = "ratio"
    minimum: int = 0
    maximum: int = 100


RULES = {
    "imbalance.formula": Rule(_("Imbalance formula"), "choice"),
    "imbalance.lowPriceThreshold": Rule(_("Low price threshold (V)"), "TL/MWh", 0, 10000),
    "imbalance.lowPriceBase": Rule(_("Surplus charge below V (B)"), "TL/MWh", 0, 10000),
    "imbalance.ceilingStep": Rule(_("Increase at the ceiling")),
    "imbalance.groupLimit": Rule(_("Balancing group limit")),
    "imbalance.k.deficit": Rule(_("Shortage (k) · system short")),
    "imbalance.l.deficit": Rule(_("Surplus (l) · system short")),
    "imbalance.k.surplus": Rule(_("Shortage (k) · system long")),
    "imbalance.l.surplus": Rule(_("Surplus (l) · system long")),
    "imbalance.k.balanced": Rule(_("Shortage (k) · balanced")),
    "imbalance.l.balanced": Rule(_("Surplus (l) · balanced")),
    "market.priceFloor": Rule(_("Minimum offer price"), "TL/MWh", 0, 10000),
    "market.priceCeiling": Rule(_("Day-ahead price ceiling (PTF)"), "TL/MWh", 1, 100000),
    "market.balancingPriceCeiling": Rule(_("Balancing offer ceiling (SMF)"), "TL/MWh", 1, 100000),
    # A slipped digit would call the plants in every hour of a day.
    "grid.fee.transmission": Rule(_("Grid fee · transmission"), "TL/MWh", 1, 2000),
    "grid.fee.distribution": Rule(_("Grid fee · distribution"), "TL/MWh", 1, 2000),
    "yekdem.solarJ": Rule(_("YEKDEM · solar (j)")),
    "balancing.quarterHour": Rule(_("Quarter-hour balancing"), "minutes", 15, 15),
    "kupst.priceFloor": Rule(_("Minimum price"), "TL/MWh", 0, 10000),
    "kupst.tolerance.licensed": Rule(_("Licensed solar · tolerance")),
    "kupst.coefficient.licensed": Rule(_("Licensed solar · coefficient")),
    "kupst.manyFaults": Rule(_("Monthly fault threshold"), "count", 1, 1000),
    "kupst.coefficient.licensedManyFaults": Rule(_("Coefficient from the threshold")),
    "kupst.tolerance.storage": Rule(_("Storage · tolerance")),
    "kupst.coefficient.storage": Rule(_("Storage · coefficient")),
    "kupst.tolerance.unlicensedTransmission": Rule(_("Unlicensed transmission · tolerance")),
    "kupst.coefficient.unlicensedTransmission": Rule(_("Unlicensed transmission · coefficient")),
    "kupst.tolerance.unlicensedDistribution": Rule(_("Unlicensed distribution · tolerance")),
    "kupst.coefficient.unlicensedDistribution": Rule(_("Unlicensed distribution · coefficient")),
    "kupst.coefficient.aggregatorGroup": Rule(_("Aggregator common unit · coefficient")),
    "kupst.tolerance.wind": Rule(_("Wind · tolerance")),
    "kupst.tolerance.consumptionOfCategories": Rule(
        _("Consumption under article 17/2 (a-ç) · tolerance")
    ),
    "kupst.tolerance.otherConsumption": Rule(_("Other consumption · tolerance")),
    "kupst.coefficient.consumption": Rule(_("Consumption · coefficient")),
}

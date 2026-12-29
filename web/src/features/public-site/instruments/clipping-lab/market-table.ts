import Decimal from "big.js";
import { imbalanceOfHour, imbalanceRules } from "@/lib/imbalance";
import { kupstOfHour, kupstRules } from "@/lib/kupst";
import type { MarketRuleBook } from "@/lib/market-rules";
import {
    MARKET_PRESETS,
    PLAN_SOLD_MWH,
    type MarketPresetId,
    type MarketPresetRates,
    type MarketTable,
} from "./model";

// Server-computed per-MWh slopes derived directly from kupstOfHour + imbalanceOfHour + big.js
// on each preset's own date. Returns null when required market rates are absent (no hardcoded fallback).
export function buildMarketTable(book?: MarketRuleBook): MarketTable | null {
    if (!book) return null;
    const presets = {} as Record<MarketPresetId, MarketPresetRates>;

    for (const preset of MARKET_PRESETS) {
        const kRules = kupstRules(book, "licensed", false, preset.day);
        const imbRules = imbalanceRules(book, preset.direction, preset.day);
        if (!kRules || !imbRules) return null;

        const toleranceMwh = new Decimal(PLAN_SOLD_MWH)
            .times(kRules.tolerance.value)
            .toNumber();
        const unitBeyondProd = new Decimal(PLAN_SOLD_MWH)
            .minus(toleranceMwh)
            .minus(1)
            .toNumber();
        const unitKupst = kupstOfHour(
            {
                planMwh: PLAN_SOLD_MWH,
                producedMwh: unitBeyondProd,
                dayAheadPrice: preset.dayAheadPrice,
                systemMarginalPrice: preset.systemMarginalPrice,
            },
            kRules,
        );
        const unitShort = imbalanceOfHour(
            {
                soldMwh: PLAN_SOLD_MWH,
                producedMwh: PLAN_SOLD_MWH - 1,
                dayAheadPrice: preset.dayAheadPrice,
                systemMarginalPrice: preset.systemMarginalPrice,
                direction: preset.direction,
                inGroup: false,
            },
            imbRules,
        );
        const unitSurplus = imbalanceOfHour(
            {
                soldMwh: PLAN_SOLD_MWH,
                producedMwh: PLAN_SOLD_MWH + 1,
                dayAheadPrice: preset.dayAheadPrice,
                systemMarginalPrice: preset.systemMarginalPrice,
                direction: preset.direction,
                inGroup: false,
            },
            imbRules,
        );
        presets[preset.id] = {
            kupstFloorPrice: kRules.priceFloor.value,
            kupstToleranceMwh: toleranceMwh,
            kupstBasePrice: unitKupst.price,
            kupstRatePerMwh: unitKupst.amount,
            shortLossPerMwh: unitShort.netLoss,
            shortUnitPrice: unitShort.unitPrice,
            shortEpiasDirection: unitShort.epiasDirection,
            surplusLossPerMwh: unitSurplus.netLoss,
            surplusUnitPrice: unitSurplus.unitPrice,
            surplusEpiasDirection: unitSurplus.epiasDirection,
        };
    }

    return { presets };
}

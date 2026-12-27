import type { InstrumentName } from "./paths";
import {
    gateRuleIds,
    imbalanceCalculatorRuleIds,
    kupstCalculatorRuleIds,
} from "@/lib/market-rules";

export const instrumentRules: Readonly<
    Record<InstrumentName, readonly string[]>
> = {
    "kupst-instrument": [
        ...imbalanceCalculatorRuleIds,
        ...kupstCalculatorRuleIds,
        ...Object.values(gateRuleIds),
    ],
    "imbalance-instrument": [
        ...imbalanceCalculatorRuleIds,
        ...kupstCalculatorRuleIds,
        ...Object.values(gateRuleIds),
    ],
    "kgup-instrument": [
        ...imbalanceCalculatorRuleIds,
        ...kupstCalculatorRuleIds,
        ...Object.values(gateRuleIds),
        "market.dayAheadMaxDelay",
        "dbp.reportWindow",
        "dbp.plantThreshold",
        "dbp.portfolioThreshold",
    ],
};

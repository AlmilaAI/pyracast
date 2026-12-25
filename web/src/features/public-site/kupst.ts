import { ruleOn, type MarketRuleId } from "@/lib/market-rules";

export const plantKinds = [
    "licensed",
    "storage",
    "unlicensedTransmission",
    "unlicensedDistribution",
] as const;
export type PlantKind = (typeof plantKinds)[number];

export const kupstCalculatorRuleIds: readonly [
    MarketRuleId,
    ...MarketRuleId[],
] = [
    "kupst.priceFloor",
    "kupst.tolerance.licensed",
    "kupst.tolerance.storage",
    "kupst.tolerance.unlicensedTransmission",
    "kupst.tolerance.unlicensedDistribution",
    "kupst.coefficient.licensed",
    "kupst.coefficient.licensedManyFaults",
    "kupst.manyFaults",
    "kupst.coefficient.storage",
    "kupst.coefficient.unlicensedTransmission",
    "kupst.coefficient.unlicensedDistribution",
    "balancing.quarterHour",
];

export const kupstGuideRuleIds: readonly [MarketRuleId, ...MarketRuleId[]] = [
    ...kupstCalculatorRuleIds,
    "kupst.tolerance.consumptionOfCategories",
    "kupst.tolerance.otherConsumption",
    "kupst.coefficient.consumption",
    "plan.updateAfterIntradayGate",
];

export type Hour = {
    planMwh: number;
    producedMwh: number;
    dayAheadPrice: number;
    systemMarginalPrice: number;
};

export type Charge = Hour & {
    deviationMwh: number;
    toleranceMwh: number;
    beyondToleranceMwh: number;
    price: number;
    amount: number;
};

function coefficientId(kind: PlantKind, manyFaults: boolean): MarketRuleId {
    return kind === "licensed" && manyFaults
        ? "kupst.coefficient.licensedManyFaults"
        : `kupst.coefficient.${kind}`;
}

// Once balancing settles by the quarter-hour an hour has several system marginal prices, and the
// hourly calculation no longer holds.
export function kupstRules(kind: PlantKind, manyFaults: boolean, day: string) {
    const priceFloor = ruleOn("kupst.priceFloor", day);
    const tolerance = ruleOn(`kupst.tolerance.${kind}`, day);
    const coefficient = ruleOn(coefficientId(kind, manyFaults), day);
    const hourly = !ruleOn("balancing.quarterHour", day);
    return priceFloor && tolerance && coefficient && hourly
        ? { priceFloor, tolerance, coefficient }
        : undefined;
}
export type KupstRules = NonNullable<ReturnType<typeof kupstRules>>;

// Binary fractions would put an hour exactly at the tolerance just beyond it.
const exact = (value: number) => Number(value.toFixed(9));

export function kupstOfHour(hour: Hour, rules: KupstRules): Charge {
    const deviationMwh = exact(Math.abs(hour.producedMwh - hour.planMwh));
    const toleranceMwh = exact(hour.planMwh * rules.tolerance.value);
    const beyondToleranceMwh = exact(Math.max(0, deviationMwh - toleranceMwh));
    const price = Math.max(
        rules.priceFloor.value,
        hour.dayAheadPrice,
        hour.systemMarginalPrice,
    );
    return {
        ...hour,
        deviationMwh,
        toleranceMwh,
        beyondToleranceMwh,
        price,
        amount: exact(beyondToleranceMwh * price * rules.coefficient.value),
    };
}

export const exampleHour: Hour = {
    planMwh: 10,
    producedMwh: 8,
    dayAheadPrice: 600,
    systemMarginalPrice: 400,
};

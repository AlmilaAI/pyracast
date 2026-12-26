import {
    ruleOn,
    ruleOnOrAfter,
    type KupstRuleId,
    type MarketRule,
    type MarketRuleBook,
} from "@/lib/market-rules";

export const plantKinds = [
    "licensed",
    "storage",
    "unlicensedTransmission",
    "unlicensedDistribution",
] as const;
export type PlantKind = (typeof plantKinds)[number];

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

export type KupstRules = {
    priceFloor: MarketRule;
    tolerance: MarketRule;
    coefficient: MarketRule;
};

function coefficientId(kind: PlantKind, manyFaults: boolean): KupstRuleId {
    return kind === "licensed" && manyFaults
        ? "kupst.coefficient.licensedManyFaults"
        : `kupst.coefficient.${kind}`;
}

// Once balancing settles by the quarter-hour an hour has several system marginal prices, and the
// hourly calculation no longer holds.
export function kupstRules(
    rules: MarketRuleBook,
    kind: PlantKind,
    manyFaults: boolean,
    day: string,
): KupstRules | undefined {
    const priceFloor = ruleOn(rules, "kupst.priceFloor", day);
    const tolerance = ruleOn(rules, `kupst.tolerance.${kind}`, day);
    const coefficient = ruleOn(rules, coefficientId(kind, manyFaults), day);
    const hourly = !ruleOn(rules, "balancing.quarterHour", day);
    return priceFloor && tolerance && coefficient && hourly
        ? { priceFloor, tolerance, coefficient }
        : undefined;
}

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

export function kupstExample(
    rules: MarketRuleBook,
    day: string,
    inputs?: { plant?: PlantKind; hour?: Hour },
) {
    const plant = inputs?.plant ?? "licensed";
    const hour = inputs?.hour ?? exampleHour;
    const priceFloor = ruleOnOrAfter(rules, "kupst.priceFloor", day);
    const tolerance = ruleOnOrAfter(rules, `kupst.tolerance.${plant}`, day);
    const coefficient = ruleOnOrAfter(rules, `kupst.coefficient.${plant}`, day);
    if (!priceFloor || !tolerance || !coefficient) return null;
    const selected: KupstRules = { priceFloor, tolerance, coefficient };
    return {
        rules: selected,
        charge: kupstOfHour(hour, selected),
        withoutFloor: kupstOfHour(hour, {
            ...selected,
            priceFloor: { ...priceFloor, value: 0 },
        }),
    };
}

export type KupstExampleResult = NonNullable<ReturnType<typeof kupstExample>>;

const exampleDeliveryMinutes = 14 * 60;
const formatClock = (m: number) =>
    `${String(Math.floor(m / 60)).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}`;

export function planWindow(rules: MarketRuleBook, day: string) {
    const gate = ruleOnOrAfter(rules, "plan.intradayGateBeforeDelivery", day);
    const update = ruleOnOrAfter(rules, "plan.updateAfterIntradayGate", day);
    if (!gate || !update) return null;
    const closeMinutes = exampleDeliveryMinutes - gate.value;
    const deadlineMinutes = closeMinutes + update.value;
    return {
        gateMinutes: gate.value,
        updateMinutes: update.value,
        lockedMinutes: Math.max(0, exampleDeliveryMinutes - deadlineMinutes),
        closeAt: formatClock(closeMinutes),
        deadlineAt: formatClock(deadlineMinutes),
        deliveryAt: formatClock(exampleDeliveryMinutes),
    };
}

export type PlanWindowResult = NonNullable<ReturnType<typeof planWindow>>;

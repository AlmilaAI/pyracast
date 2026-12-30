import Decimal from "big.js";
import {
    ruleOn,
    priceLimits,
    invalidPrice,
    type PriceLimits,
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
    limits: PriceLimits;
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
    const limits = priceLimits(rules, day);
    return limits && priceFloor && tolerance && coefficient && hourly
        ? { priceFloor, tolerance, coefficient, limits }
        : undefined;
}

export function kupstDecimals(
    hour: Record<keyof Hour, Decimal.BigSource>,
    rules: KupstRules,
) {
    const deviation = new Decimal(hour.producedMwh).minus(hour.planMwh).abs();
    const tolerance = new Decimal(hour.planMwh).times(rules.tolerance.value);
    const beyond = deviation.gt(tolerance)
        ? deviation.minus(tolerance)
        : new Decimal(0);
    const ptf = new Decimal(hour.dayAheadPrice);
    const smf = new Decimal(hour.systemMarginalPrice);
    const highest = ptf.gt(smf) ? ptf : smf;
    const price = highest.gt(rules.priceFloor.value)
        ? highest
        : new Decimal(rules.priceFloor.value);
    return {
        deviation,
        tolerance,
        beyond,
        price,
        amount: beyond.times(price).times(rules.coefficient.value),
    };
}

export function kupstOfHour(hour: Hour, rules: KupstRules): Charge {
    const { deviation, tolerance, beyond, price, amount } = kupstDecimals(
        hour,
        rules,
    );
    return {
        ...hour,
        deviationMwh: deviation.toNumber(),
        toleranceMwh: tolerance.toNumber(),
        beyondToleranceMwh: beyond.toNumber(),
        price: price.toNumber(),
        amount: amount.toNumber(),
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
    const selected = kupstRules(rules, plant, false, day);
    if (!selected || invalidPrice(hour, selected.limits)) return null;
    const { priceFloor } = selected;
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

export function canPriceKupst(
    book: MarketRuleBook,
    day: string,
    kind: PlantKind,
    faults = false,
) {
    return (
        !!kupstRules(book, kind, faults, day) &&
        (!faults || !!ruleOn(book, "kupst.manyFaults", day))
    );
}

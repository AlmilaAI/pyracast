import Decimal from "big.js";
import {
    ruleOn,
    invalidPrice,
    priceLimits,
    type PriceLimits,
    type MarketRule,
    type MarketRuleBook,
} from "@/lib/market-rules";

export const systemDirections = ["deficit", "surplus", "balanced"] as const;
export type SystemDirection = (typeof systemDirections)[number];

export const groupModes = ["none", "member"] as const;
export type GroupMode = (typeof groupModes)[number];

export type ImbalanceHour = {
    soldMwh: number;
    producedMwh: number;
    dayAheadPrice: number;
    systemMarginalPrice: number;
    direction: SystemDirection;
    inGroup: boolean;
};

// Undefined where SMF is the lower of PTF and the balancing ceiling: there the system
// may be short (DUY 70(4)(b), 75(2)), balanced (109(1)(c)) or long.
export function directionFromPrices(
    {
        dayAheadPrice: ptf,
        systemMarginalPrice: smf,
    }: Pick<ImbalanceHour, "dayAheadPrice" | "systemMarginalPrice">,
    { balancingPriceCeiling }: PriceLimits,
): SystemDirection | undefined {
    if (smf === Math.min(ptf, balancingPriceCeiling.value)) return;
    return smf > ptf ? "deficit" : "surplus";
}

export type ImbalanceRules = PriceLimits & {
    formula: MarketRule;
    k: MarketRule;
    l: MarketRule;
    lowPriceThreshold?: MarketRule;
    lowPriceBase?: MarketRule;
    ceilingStep?: MarketRule;
    groupLimit: MarketRule;
};

type ImbalanceKind = "negative" | "positive" | "balanced";

export type ImbalancePricingCase =
    | "none"
    | "negativeStandard"
    | "negativeFloor"
    | "negativeCeiling"
    | "positiveStandard"
    | "positiveLowPrice";

type Quantities = ImbalanceHour & {
    imbalanceMwh: number;
    absImbalanceMwh: number;
    kind: ImbalanceKind;
    marketVolumeMwh: number;
    groupLimitMwh: number;
    inGroupMwh: number;
    billedMwh: number;
};
export type ImbalanceSettlement = Quantities & {
    pricingCase: ImbalancePricingCase;
    basePrice: number;
    unitPrice: number;
    epiasDirection: "takes" | "pays" | "none";
    epiasAmount: number;
    dayAheadAmount: number;
    netLoss: number;
    // The official texts leave this amount open.
    open: boolean;
};

type Unpriced = Quantities & {
    pricingCase: "price_out_of_range";
    netLoss: null;
};

export function imbalanceRules(
    rules: MarketRuleBook,
    direction: SystemDirection,
    day: string,
): ImbalanceRules | undefined {
    const k = ruleOn(rules, `imbalance.k.${direction}`, day);
    const l = ruleOn(rules, `imbalance.l.${direction}`, day);
    const lowPriceThreshold = ruleOn(rules, "imbalance.lowPriceThreshold", day);
    const lowPriceBase = ruleOn(rules, "imbalance.lowPriceBase", day);
    const ceilingStep = ruleOn(rules, "imbalance.ceilingStep", day);
    const groupLimit = ruleOn(rules, "imbalance.groupLimit", day);
    const limits = priceLimits(rules, day);
    const formula = ruleOn(rules, "imbalance.formula", day);
    if (
        !formula?.formula ||
        !k ||
        !l ||
        !groupLimit ||
        !limits ||
        ruleOn(rules, "balancing.quarterHour", day)
    )
        return;
    const common = { formula, k, l, groupLimit, ...limits };
    if (formula.formula === "plain") return common;
    if (lowPriceThreshold && lowPriceBase && ceilingStep)
        return { ...common, lowPriceThreshold, lowPriceBase, ceilingStep };
}

// Where a formula that is not final leaves the amount of an imbalance open.
function isOpen(
    short: boolean,
    hour: Pick<DecimalHour, "dayAheadPrice" | "systemMarginalPrice">,
    rules: ImbalanceRules,
) {
    const ptf = Number(hour.dayAheadPrice);
    const smf = Number(hour.systemMarginalPrice);
    const { formula, lowPriceThreshold } = rules;
    if (formula.isFinal !== false) return false;
    if (formula.formula === "plain" || !lowPriceThreshold) return true;
    const threshold = lowPriceThreshold.value;
    if (!short) return Math.min(ptf, smf) < threshold;
    // The last case: which of the two ceilings the step means is not said.
    return (
        Math.max(ptf, smf) < threshold ||
        ptf === rules.priceCeiling.value ||
        (smf === rules.balancingPriceCeiling.value && ptf <= smf)
    );
}

// DUY art. 110(1)-(2) (RG 29.12.2025-33122 art. 17) and art. 111(3)-(5) (RG 17.12.2024-32755).
type DecimalHour = {
    soldMwh: Decimal.BigSource;
    producedMwh: Decimal.BigSource;
    dayAheadPrice: Decimal.BigSource;
    systemMarginalPrice: Decimal.BigSource;
    direction: SystemDirection;
    inGroup: boolean;
};

function positive(value: Decimal) {
    return value.gt(0) ? value : new Decimal(0);
}

export function imbalanceDecimals(hour: DecimalHour, rules: ImbalanceRules) {
    const output = new Decimal(hour.producedMwh);
    const sold = new Decimal(hour.soldMwh);
    const imbalanceMwh = output.minus(sold);
    const absImbalanceMwh = imbalanceMwh.abs();
    const kind: ImbalanceKind = imbalanceMwh.lt(0)
        ? "negative"
        : imbalanceMwh.gt(0)
          ? "positive"
          : "balanced";
    const netBuy = positive(output).plus(positive(sold.neg()));
    const netSell = positive(output.neg()).plus(positive(sold));
    const marketVolumeMwh = netBuy.gt(netSell) ? netBuy : netSell;
    const groupLimitMwh = marketVolumeMwh.times(
        hour.inGroup ? rules.groupLimit.value : 0,
    );
    const inGroupMwh = absImbalanceMwh.lt(groupLimitMwh)
        ? absImbalanceMwh
        : groupLimitMwh;
    const billed = absImbalanceMwh.minus(inGroupMwh);
    const quantities = {
        imbalanceMwh,
        absImbalanceMwh,
        kind,
        marketVolumeMwh,
        groupLimitMwh,
        inGroupMwh,
        billedMwh: billed,
    };
    // Published prices have at most 12 digits, which a number holds in exact order.
    if (
        invalidPrice(
            {
                dayAheadPrice: Number(hour.dayAheadPrice),
                systemMarginalPrice: Number(hour.systemMarginalPrice),
            },
            rules,
        )
    ) {
        return {
            ...quantities,
            pricingCase: "price_out_of_range" as const,
            netLoss: null,
        };
    }
    if (billed.eq(0)) {
        const zero = new Decimal(0);
        return {
            ...quantities,
            pricingCase: "none" as const,
            basePrice: zero,
            unitPrice: zero,
            epiasDirection: "none" as const,
            epiasAmount: zero,
            dayAheadAmount: zero,
            netLoss: zero,
            open: false,
        };
    }
    const ptf = new Decimal(hour.dayAheadPrice);
    const smf = new Decimal(hour.systemMarginalPrice);
    const ceiling = new Decimal(rules.priceCeiling.value);
    const threshold = rules.lowPriceThreshold?.value;
    let pricingCase: ImbalancePricingCase;
    let base: Decimal;
    let unit: Decimal;
    let epiasDirection: "takes" | "pays";

    if (kind === "negative") {
        const highest = ptf.gt(smf) ? ptf : smf;
        if (rules.ceilingStep && highest.eq(ceiling)) {
            pricingCase = "negativeCeiling";
            base = ceiling.times(new Decimal(1).plus(rules.ceilingStep.value));
        } else if (threshold !== undefined && highest.lt(threshold)) {
            pricingCase = "negativeFloor";
            base = new Decimal(threshold);
        } else {
            pricingCase = "negativeStandard";
            base = highest;
        }
        unit = base.times(new Decimal(1).plus(rules.k.value));
        epiasDirection = "takes";
    } else {
        const lowest = ptf.lt(smf) ? ptf : smf;
        // DUY art. 110(1): strict inequality min(NPTF, SMF_P) < V triggers the low-price surplus debt.
        if (
            threshold !== undefined &&
            rules.lowPriceBase &&
            lowest.lt(threshold)
        ) {
            pricingCase = "positiveLowPrice";
            base = new Decimal(rules.lowPriceBase.value);
            unit = base.times(new Decimal(1).plus(rules.l.value));
            epiasDirection = "takes";
        } else {
            pricingCase = "positiveStandard";
            base = lowest;
            unit = base.times(new Decimal(1).minus(rules.l.value));
            epiasDirection = "pays";
        }
    }

    const amount = billed.times(unit);
    const sale = billed.times(ptf);
    const netLoss =
        kind === "negative"
            ? amount.minus(sale)
            : pricingCase === "positiveLowPrice"
              ? sale.plus(amount)
              : sale.minus(amount);
    return {
        ...quantities,
        pricingCase,
        basePrice: base,
        unitPrice: unit,
        epiasDirection,
        epiasAmount: amount,
        dayAheadAmount: sale,
        netLoss,
        open: isOpen(kind === "negative", hour, rules),
    };
}

type Numbers<T> = { [K in keyof T]: T[K] extends Decimal ? number : T[K] };

const inNumbers = <T extends object>(record: T) =>
    Object.fromEntries(
        Object.entries(record).map(([key, value]) => [
            key,
            value instanceof Decimal ? value.toNumber() : value,
        ]),
    ) as Numbers<T>;

export function imbalanceOfHour(
    hour: ImbalanceHour,
    rules: ImbalanceRules,
): ImbalanceSettlement | Unpriced {
    return { ...hour, ...inNumbers(imbalanceDecimals(hour, rules)) };
}

export const defaultImbalanceHour: ImbalanceHour = {
    soldMwh: 10,
    producedMwh: 8,
    dayAheadPrice: 2450,
    systemMarginalPrice: 3200,
    direction: "deficit",
    inGroup: false,
};

export function imbalanceExample(
    rules: MarketRuleBook,
    day: string,
    hour: ImbalanceHour = defaultImbalanceHour,
) {
    const selected = imbalanceRules(rules, hour.direction, day);
    if (!selected) return null;
    const settlement = imbalanceOfHour(hour, selected);
    return settlement.netLoss === null ? null : { rules: selected, settlement };
}

export type ImbalanceExampleResult = NonNullable<
    ReturnType<typeof imbalanceExample>
>;

export function canPriceImbalance(book: MarketRuleBook, day: string) {
    return systemDirections.every((direction) =>
        imbalanceRules(book, direction, day),
    );
}

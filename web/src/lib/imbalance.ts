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
};

type Unpriced = Quantities & {
    pricingCase: "ambiguous_ceiling" | "price_out_of_range";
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

// DUY art. 110(1)-(2) (RG 29.12.2025-33122 art. 17) and art. 111(3)-(5) (RG 17.12.2024-32755).
export function imbalanceOfHour(
    hour: ImbalanceHour,
    rules: ImbalanceRules,
): ImbalanceSettlement | Unpriced {
    const imbalanceMwh = new Decimal(hour.producedMwh)
        .minus(hour.soldMwh)
        .toNumber();
    const absImbalanceMwh = Math.abs(imbalanceMwh);
    const kind: ImbalanceKind =
        imbalanceMwh < 0
            ? "negative"
            : imbalanceMwh > 0
              ? "positive"
              : "balanced";
    const netBuy = new Decimal(Math.max(hour.producedMwh, 0)).plus(
        Math.max(-hour.soldMwh, 0),
    );
    const netSell = new Decimal(Math.max(-hour.producedMwh, 0)).plus(
        Math.max(hour.soldMwh, 0),
    );
    const volume = netBuy.gt(netSell) ? netBuy : netSell;
    const marketVolumeMwh = volume.toNumber();
    const limit = volume.times(hour.inGroup ? rules.groupLimit.value : 0);
    const groupLimitMwh = limit.toNumber();
    const inGroupMwh = Math.min(absImbalanceMwh, groupLimitMwh);
    const billed = new Decimal(absImbalanceMwh).minus(inGroupMwh);
    const billedMwh = billed.toNumber();
    const quantities = {
        ...hour,
        imbalanceMwh,
        absImbalanceMwh,
        kind,
        marketVolumeMwh,
        groupLimitMwh,
        inGroupMwh,
        billedMwh,
    };
    if (invalidPrice(hour, rules, hour.direction === "balanced"))
        return {
            ...quantities,
            pricingCase: "price_out_of_range",
            netLoss: null,
        };
    if (!billedMwh) {
        return {
            ...quantities,
            pricingCase: "none",
            basePrice: 0,
            unitPrice: 0,
            epiasDirection: "none",
            epiasAmount: 0,
            dayAheadAmount: 0,
            netLoss: 0,
        };
    }

    const ptf = hour.dayAheadPrice;
    const smf = hour.systemMarginalPrice;
    const threshold = rules.lowPriceThreshold?.value;
    const ceiling = rules.priceCeiling.value;
    let pricingCase: ImbalancePricingCase;
    let base: Decimal;
    let unit: Decimal;
    let epiasDirection: "takes" | "pays" | "none";

    if (kind === "negative") {
        const highest = Math.max(ptf, smf);
        const balancing = rules.balancingPriceCeiling.value;
        if (
            rules.ceilingStep &&
            (highest === ceiling || highest === balancing)
        ) {
            if (ceiling !== balancing)
                return {
                    ...quantities,
                    pricingCase: "ambiguous_ceiling",
                    netLoss: null,
                };
            pricingCase = "negativeCeiling";
            base = new Decimal(ceiling).times(
                new Decimal(1).plus(rules.ceilingStep.value),
            );
        } else if (threshold !== undefined && highest < threshold) {
            pricingCase = "negativeFloor";
            base = new Decimal(threshold);
        } else {
            pricingCase = "negativeStandard";
            base = new Decimal(highest);
        }
        unit = base.times(new Decimal(1).plus(rules.k.value));
        epiasDirection = billedMwh > 0 ? "takes" : "none";
    } else {
        const lowest = Math.min(ptf, smf);
        // DUY art. 110(1): strict inequality min(NPTF, SMF_P) < V triggers the low-price surplus debt.
        if (
            threshold !== undefined &&
            rules.lowPriceBase &&
            lowest < threshold
        ) {
            pricingCase = "positiveLowPrice";
            base = new Decimal(rules.lowPriceBase.value);
            unit = base.times(new Decimal(1).plus(rules.l.value));
            epiasDirection = billedMwh > 0 ? "takes" : "none";
        } else {
            pricingCase = "positiveStandard";
            base = new Decimal(lowest);
            unit = base.times(new Decimal(1).minus(rules.l.value));
            epiasDirection = billedMwh > 0 ? "pays" : "none";
        }
    }

    const amount = billed.times(unit);
    const sale = billed.times(ptf);
    const netLoss = (
        kind === "negative"
            ? amount.minus(sale)
            : pricingCase === "positiveLowPrice"
              ? sale.plus(amount)
              : sale.minus(amount)
    ).toNumber();
    return {
        ...quantities,
        pricingCase,
        basePrice: base.toNumber(),
        unitPrice: unit.toNumber(),
        epiasDirection,
        epiasAmount: amount.toNumber(),
        dayAheadAmount: sale.toNumber(),
        netLoss,
    };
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

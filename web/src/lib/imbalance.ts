import Decimal from "big.js";
import {
    ruleOn,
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

function asDecimal(value: Decimal.BigSource): Decimal | null {
    if (typeof value === "number" && !Number.isFinite(value)) return null;
    try {
        return new Decimal(value);
    } catch {
        return null;
    }
}

function parsePrices(hour: DecimalHour, rules: ImbalanceRules) {
    const ptf = asDecimal(hour.dayAheadPrice);
    const smf = asDecimal(hour.systemMarginalPrice);
    const low = new Decimal(rules.priceFloor.value);
    const ceiling = new Decimal(rules.priceCeiling.value);
    const balancing = new Decimal(rules.balancingPriceCeiling.value);
    const ptfInvalid = !ptf || ptf.lt(low) || ptf.gt(ceiling);
    // DUY 109(1)(c) derives SMF from PTF only in a confirmed balanced system.
    const smfInvalid =
        !smf ||
        ((smf.lt(low) || smf.gt(balancing)) &&
            !(
                hour.direction === "balanced" &&
                !ptfInvalid &&
                ptf !== null &&
                smf.eq(ptf)
            ));
    return ptfInvalid || smfInvalid ? null : { ptf, smf, ceiling, balancing };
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
    const prices = parsePrices(hour, rules);
    if (!prices) {
        return {
            ...quantities,
            pricingCase: "price_out_of_range" as const,
            netLoss: null,
        };
    }
    const { ptf, smf, ceiling, balancing } = prices;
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
        };
    }
    const threshold = rules.lowPriceThreshold?.value;
    let pricingCase: ImbalancePricingCase;
    let base: Decimal;
    let unit: Decimal;
    let epiasDirection: "takes" | "pays" | "none";

    if (kind === "negative") {
        const highest = ptf.gt(smf) ? ptf : smf;
        if (
            rules.ceilingStep &&
            (highest.eq(ceiling) || highest.eq(balancing))
        ) {
            if (!ceiling.eq(balancing)) {
                return {
                    ...quantities,
                    pricingCase: "ambiguous_ceiling" as const,
                    netLoss: null,
                };
            }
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
        epiasDirection = billed.gt(0) ? "takes" : "none";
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
            epiasDirection = billed.gt(0) ? "takes" : "none";
        } else {
            pricingCase = "positiveStandard";
            base = lowest;
            unit = base.times(new Decimal(1).minus(rules.l.value));
            epiasDirection = billed.gt(0) ? "pays" : "none";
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
    };
}

export function imbalanceOfHour(
    hour: ImbalanceHour,
    rules: ImbalanceRules,
): ImbalanceSettlement | Unpriced {
    const result = imbalanceDecimals(hour, rules);
    const quantities: Quantities = {
        ...hour,
        imbalanceMwh: result.imbalanceMwh.toNumber(),
        absImbalanceMwh: result.absImbalanceMwh.toNumber(),
        kind: result.kind,
        marketVolumeMwh: result.marketVolumeMwh.toNumber(),
        groupLimitMwh: result.groupLimitMwh.toNumber(),
        inGroupMwh: result.inGroupMwh.toNumber(),
        billedMwh: result.billedMwh.toNumber(),
    };
    if (result.netLoss === null) {
        return {
            ...quantities,
            pricingCase: result.pricingCase,
            netLoss: null,
        };
    }
    return {
        ...quantities,
        pricingCase: result.pricingCase,
        basePrice: result.basePrice.toNumber(),
        unitPrice: result.unitPrice.toNumber(),
        epiasDirection: result.epiasDirection,
        epiasAmount: result.epiasAmount.toNumber(),
        dayAheadAmount: result.dayAheadAmount.toNumber(),
        netLoss: result.netLoss.toNumber(),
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

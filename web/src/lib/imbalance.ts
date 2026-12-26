import {
    ruleOn,
    ruleOnOrAfter,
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

export type ImbalanceRules = {
    k: MarketRule;
    l: MarketRule;
    lowPriceThreshold?: MarketRule;
    lowPriceBase?: MarketRule;
    ceilingStep?: MarketRule;
    groupLimit: MarketRule;
    priceFloor: MarketRule;
    priceCeiling: MarketRule;
};

type ImbalanceKind = "negative" | "positive" | "balanced";

export type ImbalancePricingCase =
    | "none"
    | "negativeStandard"
    | "negativeFloor"
    | "negativeCeiling"
    | "positiveStandard"
    | "positiveLowPrice";

export type ImbalanceSettlement = ImbalanceHour & {
    imbalanceMwh: number;
    absImbalanceMwh: number;
    kind: ImbalanceKind;
    marketVolumeMwh: number;
    groupLimitMwh: number;
    inGroupMwh: number;
    billedMwh: number;
    pricingCase: ImbalancePricingCase;
    basePrice: number;
    unitPrice: number;
    epiasDirection: "takes" | "pays" | "none";
    epiasAmount: number;
    dayAheadAmount: number;
    netLoss: number;
};

// Binary fractions would put an hour at the DSG limit or threshold on the wrong side.
const exact = (value: number) => Number(value.toFixed(9));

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
    const priceFloor = ruleOn(rules, "market.priceFloor", day);
    const priceCeiling = ruleOn(rules, "market.priceCeiling", day);
    const hourly = !ruleOn(rules, "balancing.quarterHour", day);
    return k && l && groupLimit && priceFloor && priceCeiling && hourly
        ? {
              k,
              l,
              ...(lowPriceThreshold ? { lowPriceThreshold } : {}),
              ...(lowPriceBase ? { lowPriceBase } : {}),
              ...(ceilingStep ? { ceilingStep } : {}),
              groupLimit,
              priceFloor,
              priceCeiling,
          }
        : undefined;
}

// DUY art. 110(1)-(2) (RG 29.12.2025-33122 art. 17) and art. 111(3)-(5) (RG 17.12.2024-32755).
export function imbalanceOfHour(
    hour: ImbalanceHour,
    rules: ImbalanceRules,
): ImbalanceSettlement {
    const imbalanceMwh = exact(hour.producedMwh - hour.soldMwh);
    const absImbalanceMwh = exact(Math.abs(imbalanceMwh));
    const kind: ImbalanceKind =
        imbalanceMwh < 0
            ? "negative"
            : imbalanceMwh > 0
              ? "positive"
              : "balanced";

    const netBuyMwh = exact(
        Math.max(hour.producedMwh, 0) + Math.max(-hour.soldMwh, 0),
    );
    const netSellMwh = exact(
        Math.max(-hour.producedMwh, 0) + Math.max(hour.soldMwh, 0),
    );
    const marketVolumeMwh = exact(Math.max(netBuyMwh, netSellMwh));
    const groupLimitMwh = hour.inGroup
        ? exact(marketVolumeMwh * rules.groupLimit.value)
        : 0;
    const inGroupMwh = hour.inGroup
        ? exact(Math.min(absImbalanceMwh, groupLimitMwh))
        : 0;
    const billedMwh = hour.inGroup
        ? exact(Math.max(0, absImbalanceMwh - groupLimitMwh))
        : absImbalanceMwh;

    if (kind === "balanced") {
        return {
            ...hour,
            imbalanceMwh: 0,
            absImbalanceMwh: 0,
            kind,
            marketVolumeMwh,
            groupLimitMwh,
            inGroupMwh: 0,
            billedMwh: 0,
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
    let basePrice: number;
    let unitPrice: number;
    let epiasDirection: "takes" | "pays" | "none";

    if (kind === "negative") {
        const highest = Math.max(ptf, smf);
        if (rules.ceilingStep && highest >= ceiling) {
            pricingCase = "negativeCeiling";
            basePrice = exact(ceiling * (1 + rules.ceilingStep.value));
        } else if (threshold !== undefined && highest < threshold) {
            pricingCase = "negativeFloor";
            basePrice = threshold;
        } else {
            pricingCase = "negativeStandard";
            basePrice = highest;
        }
        unitPrice = exact(basePrice * (1 + rules.k.value));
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
            basePrice = rules.lowPriceBase.value;
            unitPrice = exact(basePrice * (1 + rules.l.value));
            epiasDirection = billedMwh > 0 ? "takes" : "none";
        } else {
            pricingCase = "positiveStandard";
            basePrice = lowest;
            unitPrice = exact(basePrice * (1 - rules.l.value));
            epiasDirection = billedMwh > 0 ? "pays" : "none";
        }
    }

    const epiasAmount = exact(billedMwh * unitPrice);
    const dayAheadAmount = exact(billedMwh * ptf);
    const netLoss =
        billedMwh === 0
            ? 0
            : kind === "negative"
              ? exact(epiasAmount - dayAheadAmount)
              : pricingCase === "positiveLowPrice"
                ? exact(dayAheadAmount + epiasAmount)
                : exact(dayAheadAmount - epiasAmount);

    return {
        ...hour,
        imbalanceMwh,
        absImbalanceMwh,
        kind,
        marketVolumeMwh,
        groupLimitMwh,
        inGroupMwh,
        billedMwh,
        pricingCase,
        basePrice,
        unitPrice,
        epiasDirection,
        epiasAmount,
        dayAheadAmount,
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
    const pick = (id: string) => ruleOnOrAfter(rules, id, day);
    const k = pick(`imbalance.k.${hour.direction}`);
    const l = pick(`imbalance.l.${hour.direction}`);
    const lowPriceThreshold = ruleOn(rules, "imbalance.lowPriceThreshold", day);
    const lowPriceBase = ruleOn(rules, "imbalance.lowPriceBase", day);
    const ceilingStep = ruleOn(rules, "imbalance.ceilingStep", day);
    const groupLimit = pick("imbalance.groupLimit");
    const priceFloor = pick("market.priceFloor");
    const priceCeiling = pick("market.priceCeiling");
    if (!k || !l || !groupLimit || !priceFloor || !priceCeiling) return null;
    const selected: ImbalanceRules = {
        k,
        l,
        ...(lowPriceThreshold ? { lowPriceThreshold } : {}),
        ...(lowPriceBase ? { lowPriceBase } : {}),
        ...(ceilingStep ? { ceilingStep } : {}),
        groupLimit,
        priceFloor,
        priceCeiling,
    };
    return {
        rules: selected,
        settlement: imbalanceOfHour(hour, selected),
    };
}

export type ImbalanceExampleResult = NonNullable<
    ReturnType<typeof imbalanceExample>
>;

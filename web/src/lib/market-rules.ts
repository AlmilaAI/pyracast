export type MarketCode = "TR";

export const ruleUnits = [
    "TL/MWh",
    "TL",
    "ratio",
    "count",
    "minutes",
    "clockMinutes",
    "hours",
    "days",
    "MWh",
    "MW",
    "kWh",
    "kW",
] as const;
export type RuleUnit = (typeof ruleUnits)[number];

export type RuleSource = {
    title: string;
    url: string;
    readOn: string;
};

export type RuleReview = {
    since: string;
    gazetteUrl: string;
    note?: string;
};

export type Citation = {
    sourceId: string;
    source: RuleSource;
    article: string;
};

export type MarketRule = {
    formula?: "plain" | "stepped";
    isFinal?: boolean;
    market: MarketCode;
    value: number;
    unit: RuleUnit;
    appliesTo: string;
    validFrom: string;
    validUntil?: string;
    sourceId: string;
    source: RuleSource;
    article: string;
    underReview?: RuleReview;
    also?: readonly Citation[];
};

export type FigureScalar = string | number | { value: number; unit: RuleUnit };

type ObservationGroup = {
    from?: string;
    until?: string;
    [key: string]: FigureScalar | undefined;
};

export type ObservationEntry = FigureScalar | ObservationGroup;

export type KupstExampleData = {
    kind: "kupst";
    plant:
        | "licensed"
        | "storage"
        | "unlicensedTransmission"
        | "unlicensedDistribution";
    plan: number;
    actual: number;
    ptf: number;
    smf: number;
};

export type ImbalanceExampleData = {
    kind: "imbalance";
    sold: number;
    actual: number;
    ptf: number;
    smf: number;
    direction: "deficit" | "surplus" | "balanced";
    group: "none" | "member";
};

export type ExampleEntry =
    | FigureScalar
    | KupstExampleData
    | ImbalanceExampleData
    | Record<string, FigureScalar>;

// Typed subsets required by each calculator; guides may use any rule id in rules.json.
export const kupstCalculatorRuleIds = [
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
] as const;

export const imbalanceRequiredRuleIds = [
    "imbalance.formula",
    "imbalance.k.deficit",
    "imbalance.k.surplus",
    "imbalance.k.balanced",
    "imbalance.l.deficit",
    "imbalance.l.surplus",
    "imbalance.l.balanced",
    "imbalance.groupLimit",
    "market.priceFloor",
    "market.priceCeiling",
    "balancing.quarterHour",
] as const;

export const imbalanceOptionalRuleIds = [
    "imbalance.lowPriceThreshold",
    "imbalance.lowPriceBase",
    "imbalance.ceilingStep",
] as const;

export const imbalanceCalculatorRuleIds = [
    ...imbalanceRequiredRuleIds,
    ...imbalanceOptionalRuleIds,
] as const;

export const gateRuleIds = {
    offers: "market.dayAheadOfferClose",
    results: "market.dayAheadFinalPrices",
    plan: "plan.firstNotice",
    planWithoutAccess: "plan.firstNoticeWithoutAccess",
    instructions: "balancing.instructionsFrom",
    intradayOpen: "market.intradayOpen",
    intradayGate: "plan.intradayGateBeforeDelivery",
    updateAfter: "plan.updateAfterIntradayGate",
    frozenBeforeDelivery: "plan.frozenBeforeDelivery",
} as const;

export type KupstRuleId = (typeof kupstCalculatorRuleIds)[number];
export type MarketRuleBook = Record<
    string,
    readonly [MarketRule, ...MarketRule[]]
>;

export function selectRules(
    rules: MarketRuleBook,
    ids: readonly string[],
): MarketRuleBook {
    const selected: MarketRuleBook = {};
    for (const id of ids) {
        const versions = rules[id];
        if (Object.hasOwn(rules, id) && versions) selected[id] = versions;
    }
    return selected;
}

export type RuleData = {
    market: MarketCode;
    sources: Record<string, RuleSource>;
    rules: MarketRuleBook;
    observations: Record<string, ObservationEntry>;
    examples?: Record<string, ExampleEntry>;
};

export function isIsoDay(day: string): boolean {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) return false;
    const [year = 0, month = 0, date = 0] = day.split("-").map(Number);
    const parsed = new Date(Date.UTC(year, month - 1, date));
    return (
        parsed.getUTCFullYear() === year &&
        parsed.getUTCMonth() === month - 1 &&
        parsed.getUTCDate() === date
    );
}

export function ruleOn(
    rules: MarketRuleBook,
    id: string,
    day: string,
): MarketRule | undefined {
    if (!isIsoDay(day) || !Object.hasOwn(rules, id)) return undefined;
    return rules[id]?.find(
        ({ validFrom, validUntil }) =>
            validFrom <= day && (!validUntil || day <= validUntil),
    );
}

// Active on the day, or the earliest future version; undefined if every version has expired.
export function ruleOnOrAfter(
    rules: MarketRuleBook,
    id: string,
    day: string,
): MarketRule | undefined {
    if (!isIsoDay(day) || !Object.hasOwn(rules, id)) return undefined;
    return (
        ruleOn(rules, id, day) ??
        rules[id]?.find(({ validFrom }) => validFrom > day)
    );
}

// Earliest primary-text comparison date across active or upcoming versions of the register.
export function checkedOnDay(day: string, rules: MarketRuleBook): string {
    const dates = Object.values(rules).flatMap((versions) => {
        const current = versions.filter(
            ({ validUntil }) => !validUntil || validUntil >= day,
        );
        const last = versions[versions.length - 1];
        const relevant = current.length > 0 ? current : last ? [last] : [];
        return relevant.map(({ source }) => source.readOn);
    });
    return dates.reduce(
        (earliest, current) => (current < earliest ? current : earliest),
        day,
    );
}

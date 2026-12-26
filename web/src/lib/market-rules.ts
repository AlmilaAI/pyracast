export type MarketCode = "TR";

export const ruleUnits = [
    "TL/MWh",
    "TL",
    "ratio",
    "count",
    "minutes",
    "hours",
    "days",
    "MWh",
    "MW",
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

export type ExampleEntry =
    FigureScalar | KupstExampleData | Record<string, FigureScalar>;

// Typed subset required by the KÜPST calculator; guides may use any rule id in rules.json.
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

export type KupstRuleId = (typeof kupstCalculatorRuleIds)[number];
export type MarketRuleBook = Record<
    string,
    readonly [MarketRule, ...MarketRule[]]
>;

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

type BuiltinProcess = {
    cwd?: () => string;
    getBuiltinModule?: (id: string) => unknown;
};

type RawRuleVersion = Omit<
    MarketRule,
    "market" | "sourceId" | "source" | "also"
> & {
    source: string;
    also?: readonly { source: string; article: string }[];
};

type RawRuleFile = {
    market: MarketCode;
    sources: Record<string, RuleSource>;
    rules: Record<string, readonly RawRuleVersion[]>;
};

// Loads content/rules/TR/rules.json in Node checkouts (e.g. scripts/watch_market_rules.py)
// without bundling a second copy of the rules into the web image or browser chunks.
function loadRepoMarketRules(): MarketRuleBook {
    const proc = (globalThis as { process?: BuiltinProcess }).process;
    const fs = proc?.getBuiltinModule?.("node:fs") as
        | {
              existsSync(path: string): boolean;
              readFileSync(path: string, encoding: "utf8"): string;
          }
        | undefined;
    const pathMod = proc?.getBuiltinModule?.("node:path") as
        { resolve(...parts: string[]): string } | undefined;
    if (!fs || !pathMod || !proc?.cwd) return {};
    const cwd = proc.cwd();
    const candidates = [
        pathMod.resolve(cwd, "content", "rules", "TR", "rules.json"),
        pathMod.resolve(cwd, "..", "content", "rules", "TR", "rules.json"),
    ];
    const filePath = candidates.find((candidate) => fs.existsSync(candidate));
    if (!filePath) return {};
    const raw = JSON.parse(fs.readFileSync(filePath, "utf8")) as RawRuleFile;
    const resolved: Record<string, [MarketRule, ...MarketRule[]]> = {};
    for (const [id, versions] of Object.entries(raw.rules)) {
        const mapped = versions.map((version): MarketRule => {
            const { source: sourceId, also: rawAlso, ...fields } = version;
            const source = raw.sources[sourceId];
            if (!source) {
                throw new Error(
                    `Rule ${id} references unknown source ${sourceId}`,
                );
            }
            const also = rawAlso?.map((citation) => {
                const cited = raw.sources[citation.source];
                if (!cited) {
                    throw new Error(
                        `Rule ${id} citation references unknown source ${citation.source}`,
                    );
                }
                return {
                    sourceId: citation.source,
                    source: cited,
                    article: citation.article,
                };
            });
            return {
                ...fields,
                market: raw.market,
                sourceId,
                source,
                ...(also ? { also } : {}),
            };
        });
        const [first, ...rest] = mapped;
        if (first) resolved[id] = [first, ...rest];
    }
    return resolved;
}

export const marketRules: MarketRuleBook = loadRepoMarketRules();

// Earliest primary-text comparison date across active or upcoming versions of the register.
export function checkedOnDay(
    day: string,
    rules: MarketRuleBook = marketRules,
): string {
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

// Earliest primary-text comparison date across active or upcoming versions of the register.
export function checkedOnDay(
    day: string,
    rules: Record<
        MarketRuleId,
        readonly [MarketRule, ...MarketRule[]]
    > = marketRules,
): string {
    const dates = Object.values(rules).flatMap((versions) => {
        const current = versions.filter(
            ({ validUntil }) => !validUntil || validUntil >= day,
        );
        return (current.length > 0 ? current : [versions.at(-1)!]).map(
            ({ source }) => source.readOn,
        );
    });
    return dates.reduce(
        (earliest, current) => (current < earliest ? current : earliest),
        day,
    );
}

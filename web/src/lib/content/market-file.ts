import { createHash } from "node:crypto";
import { readFileSync, statSync } from "node:fs";
import path from "node:path";
import { z } from "zod";
import { shiftDay } from "@/lib/format/time";
import {
    isIsoDay,
    ruleOn,
    type MarketRule,
    type MarketRuleBook,
    type RuleData,
} from "@/lib/market-rules";

export const isRate = (code: string) =>
    /^(?:imbalance\.|kupst\.|grid\.fee\.|market\.(?:priceFloor|priceCeiling|balancingPriceCeiling)$|yekdem\.solarJ$|balancing\.quarterHour$)/.test(
        code,
    );

// Every rate this version calculates with, with its unit in src/pyracast/market_rules/catalog.py.
const knownRates = new Map<string, MarketRule["unit"] | "choice">([
    ["imbalance.formula", "choice"],
    ["imbalance.lowPriceThreshold", "TL/MWh"],
    ["imbalance.lowPriceBase", "TL/MWh"],
    ["imbalance.ceilingStep", "ratio"],
    ["imbalance.groupLimit", "ratio"],
    ["imbalance.k.deficit", "ratio"],
    ["imbalance.l.deficit", "ratio"],
    ["imbalance.k.surplus", "ratio"],
    ["imbalance.l.surplus", "ratio"],
    ["imbalance.k.balanced", "ratio"],
    ["imbalance.l.balanced", "ratio"],
    ["market.priceFloor", "TL/MWh"],
    ["market.priceCeiling", "TL/MWh"],
    ["market.balancingPriceCeiling", "TL/MWh"],
    ["yekdem.solarJ", "ratio"],
    ["balancing.quarterHour", "minutes"],
    ["kupst.priceFloor", "TL/MWh"],
    ["kupst.tolerance.licensed", "ratio"],
    ["kupst.coefficient.licensed", "ratio"],
    ["kupst.manyFaults", "count"],
    ["kupst.coefficient.licensedManyFaults", "ratio"],
    ["kupst.tolerance.storage", "ratio"],
    ["kupst.coefficient.storage", "ratio"],
    ["kupst.tolerance.unlicensedTransmission", "ratio"],
    ["kupst.coefficient.unlicensedTransmission", "ratio"],
    ["kupst.tolerance.unlicensedDistribution", "ratio"],
    ["kupst.coefficient.unlicensedDistribution", "ratio"],
    ["kupst.coefficient.aggregatorGroup", "ratio"],
    ["kupst.tolerance.wind", "ratio"],
    ["kupst.tolerance.consumptionOfCategories", "ratio"],
    ["kupst.tolerance.otherConsumption", "ratio"],
    ["kupst.coefficient.consumption", "ratio"],
]);

const day = z.string().refine(isIsoDay);
const decision = z.object({
    firstDay: day,
    sourceId: z.string().regex(/^[a-zA-Z][a-zA-Z0-9]*$/),
    source: z.object({
        title: z.string().min(1),
        url: z.url({ protocol: /^https$/ }),
        readOn: day,
    }),
    article: z.string().min(1),
    isFinal: z.boolean(),
    values: z.record(z.string(), z.tuple([z.string().nullable(), z.string()])),
});
const snapshot = z.object({
    revision: z.int().positive(),
    checksum: z.string(),
    decisions: z.array(decision).min(1),
});

function meaning(
    code: string,
    raw: string,
    printed: string,
): Pick<MarketRule, "formula" | "unit" | "value"> | null {
    const unit = knownRates.get(code);
    if (!unit || unit !== printed) throw new Error("Invalid unit");
    if (unit === "choice") {
        if (raw === "plain") return { formula: raw, value: 0, unit: "count" };
        if (raw === "stepped") return { formula: raw, value: 1, unit: "count" };
        return null;
    }
    if (
        !/^\d{1,8}(?:\.\d{1,6})?$/.test(raw) ||
        (unit === "ratio" && Number(raw) > 1)
    )
        throw new Error("Invalid rate");
    return { value: Number(raw), unit };
}

// The file can come from a newer release. A rate this one does not know is skipped, a formula it does
// not know ends the known one. A known rate that cannot be read refuses the file: without it an
// amount could be wrong instead of missing.
export function marketRates(input: unknown): MarketRuleBook {
    const { decisions, checksum } = snapshot.parse(input);
    if (
        createHash("sha256")
            .update(JSON.stringify((input as { decisions: unknown }).decisions))
            .digest("hex") !== checksum
    )
        throw new Error("Damaged market register");
    const lines = new Map<string, Map<string, MarketRule | null>>();
    for (const {
        firstDay,
        sourceId,
        source,
        article,
        isFinal,
        values,
    } of decisions) {
        for (const [code, [raw, unit]] of Object.entries(values)) {
            if (!knownRates.has(code)) continue;
            if (code.startsWith("market.")) {
                const floor = code === "market.priceFloor";
                if (
                    unit !== "TL/MWh" ||
                    (raw !== null &&
                        (Number(raw) < (floor ? 0 : 1) ||
                            Number(raw) > (floor ? 10000 : 100000)))
                )
                    throw new Error("Invalid price limit");
            }
            const dates =
                lines.get(code) ?? new Map<string, MarketRule | null>();
            lines.set(code, dates);
            const read = raw === null ? null : meaning(code, raw, unit);
            dates.set(
                firstDay,
                read && {
                    validFrom: firstDay,
                    market: "TR" as const,
                    sourceId,
                    source,
                    article,
                    isFinal,
                    appliesTo: code,
                    ...read,
                },
            );
        }
    }
    const rules: MarketRuleBook = {};
    for (const [code, dates] of lines) {
        const days = [...dates.keys()].sort((a, b) => a.localeCompare(b));
        const [first, ...rest] = days.flatMap((date, index) => {
            const row = dates.get(date);
            const next = days[index + 1];
            return row
                ? [next ? { ...row, validUntil: shiftDay(next, -1) } : row]
                : [];
        });
        if (first) rules[code] = [first, ...rest];
    }
    validatePriceRanges(rules, (code) => lines.get(code)?.keys() ?? []);
    return rules;
}

function validatePriceRanges(
    rules: MarketRuleBook,
    dates: (code: string) => Iterable<string>,
) {
    const ceilings = ["market.priceCeiling", "market.balancingPriceCeiling"];
    for (const code of ["market.priceFloor", ...ceilings]) {
        for (const date of dates(code)) {
            const floor = ruleOn(rules, "market.priceFloor", date);
            if (
                floor &&
                ceilings.some(
                    (id) =>
                        (ruleOn(rules, id, date)?.value ?? Infinity) <=
                        floor.value,
                )
            )
                throw new Error("Invalid price range");
        }
    }
}

export function guideRules(data: RuleData): RuleData {
    return {
        ...data,
        rules: Object.fromEntries(
            Object.entries(data.rules).filter(([code]) => !isRate(code)),
        ),
    };
}

export function withRates(data: RuleData, rates: MarketRuleBook): RuleData {
    const sources = { ...data.sources };
    for (const versions of Object.values(rates))
        for (const row of versions) sources[row.sourceId] = row.source;
    return { ...data, sources, rules: { ...data.rules, ...rates } };
}

let cached: { stamp: string; raw: string; rates: MarketRuleBook } | undefined;

export function marketFile() {
    const file = path.join(
        process.env.PYRACAST_MARKET_RULES_DIR ?? "/market-rules",
        "TR.json",
    );
    try {
        const stat = statSync(file, { bigint: true });
        const stamp = [file, stat.ino, stat.mtimeNs, stat.size].join(":");
        if (cached?.stamp === stamp) return cached;
        const raw = readFileSync(file, "utf8");
        cached = { stamp, raw, rates: marketRates(JSON.parse(raw)) };
        return cached;
    } catch {
        return null;
    }
}

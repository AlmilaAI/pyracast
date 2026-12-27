import { createHash } from "node:crypto";
import { readFileSync, statSync } from "node:fs";
import path from "node:path";
import { z } from "zod";
import { shiftDay } from "@/lib/format/time";
import {
    isIsoDay,
    type MarketRule,
    type MarketRuleBook,
    type RuleData,
} from "@/lib/market-rules";

export const isRate = (code: string) =>
    /^(?:imbalance\.|kupst\.|market\.price(?:Floor|Ceiling)$|yekdem\.solarJ$|balancing\.quarterHour$)/.test(
        code,
    );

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
    values: z.record(
        z.string().refine(isRate),
        z.tuple([
            z.string().nullable(),
            z.enum(["ratio", "count", "minutes", "TL/MWh", "choice"]),
        ]),
    ),
});
const snapshot = z.object({
    revision: z.int().positive(),
    checksum: z.string(),
    decisions: z.array(decision).min(1),
});

export function marketRates(input: unknown): MarketRuleBook {
    const { decisions, checksum } = snapshot.parse(input);
    if (
        createHash("sha256").update(JSON.stringify(decisions)).digest("hex") !==
        checksum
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
            const dates =
                lines.get(code) ?? new Map<string, MarketRule | null>();
            lines.set(code, dates);
            if (raw === null) {
                dates.set(firstDay, null);
                continue;
            }
            const citation = {
                validFrom: firstDay,
                market: "TR" as const,
                sourceId,
                source,
                article,
                isFinal,
                appliesTo: code,
            };
            if (code === "imbalance.formula") {
                if (unit !== "choice" || (raw !== "plain" && raw !== "stepped"))
                    throw new Error("Unknown imbalance formula");
                dates.set(firstDay, {
                    ...citation,
                    formula: raw,
                    value: raw === "plain" ? 0 : 1,
                    unit: "count",
                });
            } else {
                if (
                    unit === "choice" ||
                    !/^\d{1,8}(?:\.\d{1,6})?$/.test(raw) ||
                    (unit === "ratio" && Number(raw) > 1)
                )
                    throw new Error("Invalid rate");
                dates.set(firstDay, { ...citation, value: Number(raw), unit });
            }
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
    return rules;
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

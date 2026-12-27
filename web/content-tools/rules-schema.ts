import { z } from "zod";
import { shiftDay } from "@/lib/format/time";
import { groupModes, systemDirections } from "@/lib/imbalance";
import { plantKinds } from "@/lib/kupst";
import {
    isIsoDay,
    kupstCalculatorRuleIds,
    ruleUnits,
    type MarketRule,
    type MarketRuleBook,
    type RuleUnit,
    type RuleData,
} from "@/lib/market-rules";

const isoDay = z
    .string()
    .refine(isIsoDay, "Must be a real YYYY-MM-DD calendar date");
const idKey = /^[a-zA-Z][a-zA-Z0-9_.]*$/;
const dataKey = /^[a-zA-Z][a-zA-Z0-9_]*$/;

const clockMinute = {
    check: ({ value, unit }: { value: number; unit: RuleUnit }) =>
        unit !== "clockMinutes" ||
        (Number.isInteger(value) && value >= 0 && value < 1440),
    issue: {
        message: "clockMinutes must be whole minutes from 0 through 1439",
        path: ["value"],
    },
};

const figureScalarSchema = z.union([
    z.string().trim().min(1),
    z.number().finite(),
    z
        .object({ value: z.number().finite(), unit: z.enum(ruleUnits) })
        .strict()
        .refine(clockMinute.check, clockMinute.issue),
]);

const kupstExampleSchema = z
    .object({
        kind: z.literal("kupst"),
        plant: z.enum(plantKinds),
        plan: z.number().finite().nonnegative(),
        actual: z.number().finite(),
        ptf: z.number().finite(),
        smf: z.number().finite(),
    })
    .strict();

const imbalanceExampleSchema = z
    .object({
        kind: z.literal("imbalance"),
        sold: z.number().finite().nonnegative(),
        actual: z.number().finite(),
        ptf: z.number().finite(),
        smf: z.number().finite(),
        direction: z.enum(systemDirections),
        group: z.enum(groupModes),
    })
    .strict();

export const observationEntrySchema = z.union([
    figureScalarSchema,
    z
        .record(z.string().regex(dataKey), figureScalarSchema)
        .refine(
            (g) =>
                (g.from === undefined ||
                    (typeof g.from === "string" && isIsoDay(g.from))) &&
                (g.until === undefined ||
                    (typeof g.until === "string" && isIsoDay(g.until))),
            "Observation from/until must be real YYYY-MM-DD calendar dates",
        ),
]);

export const exampleEntrySchema = z.union([
    kupstExampleSchema,
    imbalanceExampleSchema,
    figureScalarSchema,
    z.record(z.string().regex(dataKey), figureScalarSchema),
]);

const sourceSchema = z
    .object({ title: z.string().min(1), url: z.url(), readOn: isoDay })
    .strict();

const citationSchema = z
    .object({ source: z.string().min(1), article: z.string().min(1) })
    .strict();

const reviewSchema = z
    .object({
        since: isoDay,
        gazetteUrl: z.url(),
        note: z.string().trim().min(1).optional(),
    })
    .strict();

const ruleVersionSchema = z
    .object({
        value: z.number().finite(),
        unit: z.enum(ruleUnits),
        appliesTo: z.string().min(1),
        validFrom: isoDay,
        validUntil: isoDay.optional(),
        source: z.string().min(1),
        article: z.string().min(1),
        underReview: reviewSchema.optional(),
        also: z.array(citationSchema).optional(),
    })
    .strict()
    .refine(clockMinute.check, clockMinute.issue)
    .refine((v) => !v.validUntil || v.validUntil >= v.validFrom, {
        message: "validUntil must not precede validFrom",
        path: ["validUntil"],
    });

const rawRuleDataSchema = z
    .object({
        market: z.literal("TR"),
        sources: z.record(z.string().min(1), sourceSchema),
        rules: z.record(
            z
                .string()
                .regex(
                    idKey,
                    "Rule id must start with a letter and contain only letters, digits, _ or .",
                ),
            z.array(ruleVersionSchema).min(1),
        ),
        observations: z
            .record(z.string().regex(dataKey), observationEntrySchema)
            .optional(),
        examples: z
            .record(z.string().regex(dataKey), exampleEntrySchema)
            .optional(),
    })
    .strict()
    .superRefine((data, ctx) => {
        const fail = (path: PropertyKey[], message: string) =>
            ctx.addIssue({ code: "custom", path, message });
        for (const id of kupstCalculatorRuleIds) {
            if (!Object.hasOwn(data.rules, id))
                fail(["rules", id], `Missing required calculator rule "${id}"`);
        }
        for (const [id, versions] of Object.entries(data.rules)) {
            versions.forEach((v, i) => {
                if (!Object.hasOwn(data.sources, v.source))
                    fail(
                        ["rules", id, i, "source"],
                        `Unknown source "${v.source}"`,
                    );
                for (const extra of v.also ?? []) {
                    if (!Object.hasOwn(data.sources, extra.source))
                        fail(
                            ["rules", id, i, "also"],
                            `Unknown source "${extra.source}"`,
                        );
                }
                if (i > 0) {
                    const prev = versions[i - 1]!;
                    if (!prev.validUntil)
                        fail(
                            ["rules", id, i - 1, "validUntil"],
                            `Previous version needs validUntil before ${v.validFrom}`,
                        );
                    else if (v.validFrom !== shiftDay(prev.validUntil, 1))
                        fail(
                            ["rules", id, i, "validFrom"],
                            `Must be ${shiftDay(prev.validUntil, 1)} to follow ${prev.validUntil}`,
                        );
                }
            });
        }
    });

export function parseRuleData(raw: unknown): RuleData {
    const parsed = rawRuleDataSchema.parse(raw);
    const rules: MarketRuleBook = {};
    for (const [id, versions] of Object.entries(parsed.rules)) {
        rules[id] = versions.map((v) => ({
            market: "TR",
            value: v.value,
            unit: v.unit,
            appliesTo: v.appliesTo,
            validFrom: v.validFrom,
            ...(v.validUntil ? { validUntil: v.validUntil } : {}),
            sourceId: v.source,
            source: parsed.sources[v.source]!,
            article: v.article,
            ...(v.underReview ? { underReview: v.underReview } : {}),
            ...(v.also
                ? {
                      also: v.also.map((c) => ({
                          sourceId: c.source,
                          source: parsed.sources[c.source]!,
                          article: c.article,
                      })),
                  }
                : {}),
        })) as [MarketRule, ...MarketRule[]];
    }
    return {
        market: "TR",
        sources: parsed.sources,
        rules,
        observations: parsed.observations ?? {},
        ...(parsed.examples ? { examples: parsed.examples } : {}),
    };
}

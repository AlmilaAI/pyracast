import { formatClockMinutes } from "@/lib/format/time";
import { formatPercent } from "@/lib/format/number";
import { formatDay, shiftDay } from "@/lib/format/time";
import type { GuideMeta, Inline } from "@/lib/content/blocks";
import { imbalanceExample } from "@/lib/imbalance";
import { kupstExample, planWindow } from "@/lib/kupst";
import {
    isIsoDay,
    ruleOn,
    ruleOnOrAfter,
    type ExampleEntry,
    type FigureScalar,
    type ImbalanceExampleData,
    type KupstExampleData,
    type MarketRule,
    type MarketRuleBook,
    type ObservationEntry,
    type RuleData,
    type RuleUnit,
} from "@/lib/market-rules";

const language = "tr";
const unitSpace = "\u00a0";

export const MISSING_RULE_NOTICE = "[güncel mevzuat bekleniyor]";
export const placeholderPattern =
    /\{(rule|from|before|example|obs):([\w.]+)(?:@([^}]+))?\}/g;

export type LocalFigureData = {
    examples?: Record<string, ExampleEntry>;
    observations?: Record<string, ObservationEntry>;
};
export type FigureSegment = { text: string; missing?: true };

export const decimal = (value: number) =>
    new Intl.NumberFormat(language, { maximumFractionDigits: 6 }).format(value);
export const percent = (ratio: number) => formatPercent(language, ratio, 2);
export const energy = (mwh: number) => `${decimal(mwh)}${unitSpace}MWh`;
export const energyPrice = (price: number) =>
    `${decimal(price)}${unitSpace}TL/MWh`;
export const money = (amount: number) =>
    `${new Intl.NumberFormat(language, {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
    }).format(amount)}${unitSpace}TL`;
const proseMoney = (amount: number) =>
    Number.isInteger(amount)
        ? `${decimal(amount)}${unitSpace}TL`
        : money(amount);

function formatWithUnit(value: number, unit: RuleUnit): string {
    switch (unit) {
        case "ratio":
            return percent(value);
        case "TL/MWh":
            return energyPrice(value);
        case "TL":
            return proseMoney(value);
        case "clockMinutes":
            return formatClockMinutes(value);
        case "minutes":
            return `${decimal(value)}${unitSpace}dakika`;
        case "hours":
            return `${decimal(value)}${unitSpace}saat`;
        case "days":
            return `${decimal(value)}${unitSpace}gün`;
        case "MWh":
            return energy(value);
        case "MW":
            return `${decimal(value)}${unitSpace}MW`;
        case "kWh":
            return `${decimal(value)}${unitSpace}kWh`;
        case "kW":
            return `${decimal(value)}${unitSpace}kW`;
        case "count":
            return decimal(value);
    }
}

const isKupstExampleData = (v: unknown): v is KupstExampleData =>
    typeof v === "object" &&
    v !== null &&
    (v as { kind?: unknown }).kind === "kupst";

const isImbalanceExampleData = (v: unknown): v is ImbalanceExampleData =>
    typeof v === "object" &&
    v !== null &&
    (v as { kind?: unknown }).kind === "imbalance";

const isScalar = (v: unknown): v is FigureScalar =>
    typeof v === "string" ||
    typeof v === "number" ||
    (typeof v === "object" &&
        v !== null &&
        typeof (v as { value?: unknown }).value === "number" &&
        typeof (v as { unit?: unknown }).unit === "string");

const formatScalar = (s: FigureScalar): string =>
    typeof s === "string"
        ? s
        : typeof s === "number"
          ? decimal(s)
          : formatWithUnit(s.value, s.unit);

type RefResult = { value?: string; error?: { code: string; message: string } };

function resolveKupstField(
    rules: MarketRuleBook,
    entry: KupstExampleData,
    field: string,
    day: string,
): RefResult {
    if (
        field === "deliveryHour" ||
        field === "intradayClose" ||
        field === "lastPlanUpdate"
    ) {
        const win = planWindow(rules, day);
        return win
            ? {
                  value:
                      field === "deliveryHour"
                          ? win.deliveryAt
                          : field === "intradayClose"
                            ? win.closeAt
                            : win.deadlineAt,
              }
            : {
                  error: {
                      code: "rule-out-of-force",
                      message: `Plan window rules are not in force on ${day}`,
                  },
              };
    }
    const computed = kupstExample(rules, day, {
        plant: entry.plant,
        hour: {
            planMwh: entry.plan,
            producedMwh: entry.actual,
            dayAheadPrice: entry.ptf,
            systemMarginalPrice: entry.smf,
        },
    });
    if (!computed)
        return {
            error: {
                code: "rule-out-of-force",
                message: `KÜPST example rules are not in force on ${day}`,
            },
        };
    const { charge: c, withoutFloor: wf } = computed;
    const map: Record<string, string> = {
        plan: energy(c.planMwh),
        produced: energy(c.producedMwh),
        dayAheadPrice: energyPrice(c.dayAheadPrice),
        systemMarginalPrice: energyPrice(c.systemMarginalPrice),
        deviation: energy(c.deviationMwh),
        tolerance: energy(c.toleranceMwh),
        beyondTolerance: energy(c.beyondToleranceMwh),
        price: energyPrice(c.price),
        amount: proseMoney(c.amount),
        amountExact: money(c.amount),
        amountWithoutFloor: proseMoney(wf.amount),
    };
    return Object.hasOwn(map, field)
        ? { value: map[field] }
        : {
              error: {
                  code: "unknown-example",
                  message: `Unknown KÜPST example field "${field}"`,
              },
          };
}

function resolveImbalanceField(
    rules: MarketRuleBook,
    entry: ImbalanceExampleData,
    field: string,
    day: string,
): RefResult {
    const computed = imbalanceExample(rules, day, {
        soldMwh: entry.sold,
        producedMwh: entry.actual,
        dayAheadPrice: entry.ptf,
        systemMarginalPrice: entry.smf,
        direction: entry.direction,
        inGroup: entry.group === "member",
    });
    if (!computed)
        return {
            error: {
                code: "rule-out-of-force",
                message: `Imbalance example rules are not in force on ${day}`,
            },
        };
    const { settlement: s } = computed;
    const map: Record<string, string> = {
        sold: energy(s.soldMwh),
        produced: energy(s.producedMwh),
        dayAheadPrice: energyPrice(s.dayAheadPrice),
        systemMarginalPrice: energyPrice(s.systemMarginalPrice),
        imbalance: energy(s.absImbalanceMwh),
        billed: energy(s.billedMwh),
        unitPrice: energyPrice(s.unitPrice),
        epiasAmount: proseMoney(s.epiasAmount),
        dayAheadAmount: proseMoney(s.dayAheadAmount),
        netLoss: proseMoney(s.netLoss),
    };
    return Object.hasOwn(map, field)
        ? { value: map[field] }
        : {
              error: {
                  code: "unknown-example",
                  message: `Unknown imbalance example field "${field}"`,
              },
          };
}

export function resolveExampleRef(
    name: string,
    ruleData: RuleData,
    day: string,
    localData?: LocalFigureData,
): RefResult {
    const merged: Record<string, ExampleEntry> = {
        ...(ruleData.examples ?? {}),
        ...(localData?.examples ?? {}),
    };
    if (Object.hasOwn(merged, name) && isScalar(merged[name]))
        return { value: formatScalar(merged[name]) };
    const dot = name.indexOf(".");
    if (dot > 0) {
        const group = merged[name.slice(0, dot)];
        const field = name.slice(dot + 1);
        if (isKupstExampleData(group))
            return resolveKupstField(ruleData.rules, group, field, day);
        if (isImbalanceExampleData(group))
            return resolveImbalanceField(ruleData.rules, group, field, day);
        if (
            group &&
            typeof group === "object" &&
            !isScalar(group) &&
            Object.hasOwn(group, field) &&
            group[field] !== undefined
        )
            return { value: formatScalar(group[field]) };
    }
    return {
        error: {
            code: "unknown-example",
            message: `Unknown example "${name}"`,
        },
    };
}

export function resolveObservationRef(
    name: string,
    ruleData: RuleData,
    localData?: LocalFigureData,
): RefResult {
    const merged: Record<string, ObservationEntry> = {
        ...ruleData.observations,
        ...(localData?.observations ?? {}),
    };
    if (Object.hasOwn(merged, name) && isScalar(merged[name]))
        return { value: formatScalar(merged[name]) };
    const dot = name.indexOf(".");
    if (dot > 0) {
        const group = merged[name.slice(0, dot)];
        const field = name.slice(dot + 1);
        if (group && typeof group === "object" && !isScalar(group)) {
            if (
                field === "period" &&
                typeof group.from === "string" &&
                typeof group.until === "string" &&
                isIsoDay(group.from) &&
                isIsoDay(group.until)
            ) {
                const start = formatDay(language, group.from);
                const end = formatDay(language, group.until);
                return {
                    value: `${group.from.slice(0, 4) === group.until.slice(0, 4) ? start.replace(/ \d{4}$/, "") : start}–${end}`,
                };
            }
            if (Object.hasOwn(group, field) && group[field] !== undefined) {
                const raw = group[field];
                return {
                    value:
                        (field === "from" || field === "until") &&
                        typeof raw === "string" &&
                        isIsoDay(raw)
                            ? formatDay(language, raw)
                            : formatScalar(raw),
                };
            }
        }
    }
    return {
        error: {
            code: "unknown-observation",
            message: `Unknown observation "${name}"`,
        },
    };
}

export function resolveRuleRef(
    rules: MarketRuleBook,
    kind: "rule" | "from" | "before",
    id: string,
    explicitDay: string | undefined,
    day: string,
): { rule?: MarketRule; error?: { code: string; message: string } } {
    if (!Object.hasOwn(rules, id))
        return {
            error: {
                code: "unknown-rule",
                message: `Unknown rule "${id}"; use an id from content/rules/TR/rules.json`,
            },
        };
    const targetDay = explicitDay ?? day;
    if (explicitDay && !isIsoDay(explicitDay))
        return {
            error: {
                code: "invalid-date",
                message: `Invalid date "${explicitDay}" on "${id}"; write YYYY-MM-DD after @`,
            },
        };
    if (kind === "rule") {
        const active = ruleOn(rules, id, targetDay);
        if (active) return { rule: active };
        const next = rules[id]?.find(({ validFrom }) => validFrom > targetDay);
        return {
            error: {
                code: "rule-out-of-force",
                message: `Rule "${id}" is not in force on ${targetDay}; ${next ? `write {rule:${id}@${next.validFrom}}` : "update content/rules/TR/rules.json"}`,
            },
        };
    }
    const matched = ruleOnOrAfter(rules, id, targetDay);
    return matched
        ? { rule: matched }
        : {
              error: {
                  code: "rule-out-of-force",
                  message: `Rule "${id}" has expired by ${targetDay}; add a successor in content/rules/TR/rules.json`,
              },
          };
}

export function splitFigures(
    text: string,
    data: RuleData,
    day: string,
    localData?: LocalFigureData,
): FigureSegment[] {
    const out: FigureSegment[] = [];
    let cursor = 0;
    for (const match of text.matchAll(placeholderPattern)) {
        const index = match.index ?? 0;
        if (index > cursor) out.push({ text: text.slice(cursor, index) });
        const [, kind, name, explicitDay] = match as unknown as [
            string,
            "rule" | "from" | "before" | "example" | "obs",
            string,
            string | undefined,
        ];
        let resolved: string | undefined;
        if (kind === "example")
            resolved = resolveExampleRef(
                name,
                data,
                explicitDay ?? day,
                localData,
            ).value;
        else if (kind === "obs")
            resolved = resolveObservationRef(name, data, localData).value;
        else {
            const { rule } = resolveRuleRef(
                data.rules,
                kind,
                name,
                explicitDay,
                day,
            );
            if (rule)
                resolved =
                    kind === "rule"
                        ? formatWithUnit(rule.value, rule.unit)
                        : formatDay(
                              language,
                              kind === "before"
                                  ? shiftDay(rule.validFrom, -1)
                                  : rule.validFrom,
                          );
        }
        out.push(
            resolved !== undefined
                ? { text: resolved }
                : { text: MISSING_RULE_NOTICE, missing: true },
        );
        cursor = index + match[0].length;
    }
    if (cursor < text.length) out.push({ text: text.slice(cursor) });
    return out;
}

export const withFigures = (
    text: string,
    data: RuleData,
    day: string,
    localData?: LocalFigureData,
): string =>
    splitFigures(text, data, day, localData)
        .map((s) => s.text)
        .join("");

export const articleLocalData = (meta: GuideMeta): LocalFigureData => ({
    ...(meta.examples ? { examples: meta.examples } : {}),
    ...(meta.observations ? { observations: meta.observations } : {}),
});

export function findKupstExampleInput(
    meta: GuideMeta,
    ruleData: RuleData,
): KupstExampleData | undefined {
    return Object.values({
        ...(ruleData.examples ?? {}),
        ...(meta.examples ?? {}),
    }).find(isKupstExampleData);
}

export function findImbalanceExampleInput(
    meta: GuideMeta,
    ruleData: RuleData,
): ImbalanceExampleData | undefined {
    return Object.values({
        ...(ruleData.examples ?? {}),
        ...(meta.examples ?? {}),
    }).find(isImbalanceExampleData);
}

export function inlineToPlain(
    runs: readonly Inline[],
    ruleData: RuleData,
    day: string,
    localData?: LocalFigureData,
    includeHref = true,
): string {
    const sub = (items: readonly Inline[]) =>
        inlineToPlain(items, ruleData, day, localData, includeHref);
    return runs
        .map((run) => {
            if (typeof run === "string")
                return withFigures(run, ruleData, day, localData);
            if ("strong" in run) return sub(run.strong);
            if ("em" in run) return sub(run.em);
            const label = sub(run.link.children);
            return includeHref && !run.link.href.startsWith("#")
                ? `${label} (${run.link.href})`
                : label;
        })
        .join("");
}

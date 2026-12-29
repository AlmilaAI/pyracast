import type { Hour, PlantKind } from "@/lib/kupst";
import {
    readDay,
    readHour,
    type InputProblem,
} from "@/features/public-site/kupst-input";
import { formatInputNumber } from "@/features/public-site/number-input";
import type { MarketHour } from "../market-days";

export type PasteProblem =
    InputProblem | "twoOrFourColumns" | "noDayPrices" | "nightPriceMissing";

const cols = "(Plan, Üretim, PTF, SMF)";
export const pasteProblems = {
    twoOrFourColumns: `Her satırda 2 sütun (Plan, Üretim) veya 4 sütun ${cols} olmalı.`,
    noDayPrices: `Bu gün için kayıtlı fiyat yok. PTF ve SMF'yi de ekleyip 4 sütun yapıştırın ${cols}.`,
    nightPriceMissing: `Bu saat için kayıtlı PTF/SMF yok; kayıtlar 08:00–17:00 arasını kapsıyor. Gece üretimi veya çekişi için 4 sütun yapıştırın ${cols}.`,
} as const;

export type PasteFallback = {
    day?:
        | readonly Pick<
              MarketHour,
              "hour" | "dayAheadPrice" | "systemMarginalPrice"
          >[]
        | null;
    hour?: { dayAheadPrice: number; systemMarginalPrice: number } | null;
};

const cellsOf = (line: string) =>
    line.includes("\t") || line.includes(";")
        ? line.split(/[\t;]/).map((c) => c.trim())
        : line.trim().split(/\s+/);

const headerTerm = /plan|üretim|kgüp|beklenen|net|ptf|smf|fiyat|mwh|tl|saat/i;

function readTwoColumnDay(
    rows: string[],
    kind: PlantKind,
    fallback: PasteFallback,
):
    | { hours: Hour[]; priceSource: "day" | "hour" }
    | { problem: PasteProblem; row?: number } {
    const full = rows.length === 24;
    const byHour = new Map(fallback.day?.map((e) => [e.hour, e]));
    if ((full && !byHour.size) || (!full && !fallback.hour))
        return { problem: "noDayPrices" };
    const hours: Hour[] = [];
    for (const [i, row] of rows.entries()) {
        const c = cellsOf(row);
        if (c.length !== 2) return { problem: "twoOrFourColumns", row: i + 1 };
        const r = readHour(
            {
                planMwh: c[0]!,
                producedMwh: c[1]!,
                dayAheadPrice: "0",
                systemMarginalPrice: "0",
            },
            kind,
        );
        if ("problems" in r)
            return { problem: Object.values(r.problems)[0]!, row: i + 1 };
        const { planMwh, producedMwh } = r.hour;
        const m = full ? byHour.get(i) : fallback.hour!;
        if (full && !m && (planMwh !== 0 || producedMwh !== 0))
            return { problem: "nightPriceMissing", row: i + 1 };
        hours.push({
            planMwh,
            producedMwh,
            dayAheadPrice: m?.dayAheadPrice ?? 0,
            systemMarginalPrice: m?.systemMarginalPrice ?? 0,
        });
    }
    return { hours, priceSource: full ? "day" : "hour" };
}

export function readPasteDay(
    text: string,
    kind: PlantKind,
    fallback: PasteFallback,
):
    | { hours: Hour[]; priceSource?: "day" | "hour" }
    | { problem: PasteProblem; row?: number } {
    const lines = text
        .replace(/(?:\r?\n)+$/, "")
        .split(/\r?\n/)
        .filter((l) => l.trim() !== "" || /[\t;]/.test(l));
    const head = lines[0];
    const headCells = head && !/\d/.test(head) ? cellsOf(head) : null;
    const twoHeader =
        headCells?.length === 2 &&
        headCells.every((c) => /\p{L}/u.test(c)) &&
        headCells.filter((c) => headerTerm.test(c)).length >= 2;
    const rows = twoHeader ? lines.slice(1) : lines;
    if (!rows.length) return { problem: "missing" };
    if (rows.length > 24) return { problem: "tooManyRows" };
    if (twoHeader || cellsOf(rows[0]!).length === 2)
        return readTwoColumnDay(rows, kind, fallback);
    const four = readDay(text, kind);
    return "problem" in four && four.problem === "fourColumns"
        ? { ...four, problem: "twoOrFourColumns" }
        : four;
}

const sky = [0.9, 3.4, 6.1, 8.3, 9.6, 10, 9.3, 7.4, 4.6, 1.5];

export function samplePaste(prices: readonly MarketHour[] | null): string {
    const twoCol = Boolean(prices?.length);
    return Array.from({ length: 24 }, (_, h) => {
        const p = sky[h - 8] ?? 0;
        const prod = p
            ? Number(
                  (p * (1 - 0.2 * Math.exp(-0.7 * (h - 13) ** 2))).toFixed(1),
              )
            : 0;
        return (twoCol ? [p, prod] : [p, prod, 0, 0])
            .map(formatInputNumber)
            .join("\t");
    }).join("\n");
}

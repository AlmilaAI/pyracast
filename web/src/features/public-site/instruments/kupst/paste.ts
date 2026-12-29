import {
    kupstOfHour,
    type Charge,
    type Hour,
    type PlantKind,
    type KupstRules,
} from "@/lib/kupst";
import {
    readDay,
    readHour,
    type InputProblem,
} from "@/features/public-site/kupst-input";
import { formatInputNumber } from "@/features/public-site/number-input";
import { noon } from "../day-range";
import { clearSky } from "./model";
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
    uniform?: { dayAheadPrice: number; systemMarginalPrice: number } | null;
};

const cellsOf = (line: string) =>
    line.includes("\t") || line.includes(";")
        ? line.split(/[\t;]/).map((c) => c.trim())
        : line.trim().split(/\s+/);

const planHead = /plan|kgüp|beklenen|tahmin/;
const prodHead = /üretim|gerçekleşen|net|çekiş/;
const priceHead = /ptf|smf|fiyat|saat/;

function isTwoColumnHeader(line: string): boolean {
    if (/\d/.test(line)) return false;
    const c = cellsOf(line);
    if (c.length !== 2) return false;
    const a = c[0]!.toLocaleLowerCase("tr-TR");
    const b = c[1]!.toLocaleLowerCase("tr-TR");
    return (
        planHead.test(a) &&
        !prodHead.test(a) &&
        !priceHead.test(a) &&
        prodHead.test(b) &&
        !planHead.test(b) &&
        !priceHead.test(b)
    );
}

function readTwoColumnDay(
    rows: string[],
    kind: PlantKind,
    fallback: PasteFallback,
):
    | { hours: Hour[]; priceSource: "day" | "uniform" }
    | { partial: number }
    | { problem: PasteProblem; row?: number } {
    if (!rows.length) return { problem: "missing" };
    if (rows.length > 24) return { problem: "tooManyRows" };
    const full = rows.length === 24;
    const byHour = new Map(fallback.day?.map((e) => [e.hour, e]));
    if (full && !byHour.size) return { problem: "noDayPrices" };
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
        const m = full ? byHour.get(i) : fallback.uniform;
        if (full && !m && (planMwh !== 0 || producedMwh !== 0))
            return { problem: "nightPriceMissing", row: i + 1 };
        hours.push({
            planMwh,
            producedMwh,
            dayAheadPrice: m?.dayAheadPrice ?? 0,
            systemMarginalPrice: m?.systemMarginalPrice ?? 0,
        });
    }
    if (!full && !fallback.uniform) return { partial: rows.length };
    return { hours, priceSource: full ? "day" : "uniform" };
}

export function readPasteDay(
    text: string,
    kind: PlantKind,
    fallback: PasteFallback,
):
    | { hours: Hour[]; priceSource?: "day" | "uniform" }
    | { partial: number }
    | { problem: PasteProblem; row?: number } {
    const lines = text
        .split(/\r?\n/)
        .filter((l) => l.trim() !== "" || /[\t;]/.test(l));
    if (!lines.length) return { problem: "missing" };
    const twoHeader = isTwoColumnHeader(lines[0]!);
    if (twoHeader || cellsOf(lines[0]!).length === 2)
        return readTwoColumnDay(
            twoHeader ? lines.slice(1) : lines,
            kind,
            fallback,
        );
    const four = readDay(text, kind);
    return "problem" in four && four.problem === "fourColumns"
        ? { ...four, problem: "twoOrFourColumns" }
        : four;
}

export function samplePaste(prices: readonly MarketHour[] | null): string {
    const twoCol = Boolean(prices?.length);
    return Array.from({ length: 24 }, (_, h) => {
        const p = clearSky[h - 8] ?? 0;
        const prod = p
            ? Number(
                  (p * (1 - 0.2 * Math.exp(-0.7 * (h - noon) ** 2))).toFixed(1),
              )
            : 0;
        return (twoCol ? [p, prod] : [p, prod, 0, 0])
            .map(formatInputNumber)
            .join("\t");
    }).join("\n");
}

export function selectedRow(hours: Hour[], rules: KupstRules) {
    const costs = hours.map((hour) => kupstOfHour(hour, rules).amount);
    const max = Math.max(...costs);
    if (max > 0) return costs.indexOf(max);
    return Math.max(
        0,
        hours.findIndex((hour) => hour.planMwh !== 0 || hour.producedMwh !== 0),
    );
}

export function csv(charges: Charge[]) {
    const lines = charges.map((c, index) =>
        [
            charges.length === 24 ? index : index + 1,
            c.planMwh,
            c.producedMwh,
            c.dayAheadPrice,
            c.systemMarginalPrice,
            c.beyondToleranceMwh,
            c.price,
            c.amount,
        ]
            .map(formatInputNumber)
            .join(";"),
    );
    return (
        "\uFEFF" +
        [
            (charges.length === 24 ? "Saat" : "Satır") +
                ";Plan (MWh);Üretim (MWh);PTF (TL/MWh);SMF (TL/MWh);Aşım (MWh);Fiyat (TL/MWh);KÜPST (TL)",
            ...lines,
        ].join("\r\n")
    );
}

import {
    kupstOfHour,
    type Charge,
    type Hour,
    type PlantKind,
    type KupstRules,
} from "@/lib/kupst";
import {
    dayRows,
    readRows,
    type InputProblem,
} from "@/features/public-site/kupst-input";
import { formatInputNumber } from "@/features/public-site/number-input";
import { noon } from "../day-range";
import { exampleEnergy } from "./model";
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

const planHead = /plan|kgüp|beklenen|tahmin/;
const prodHead = /üretim|gerçekleşen|net|çekiş/;
const priceHead = /ptf|smf|fiyat|saat/;

function isTwoColumnHeader(c: string[]): boolean {
    if (c.some((cell) => /\d/.test(cell))) return false;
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

export function readPasteDay(
    text: string,
    kind: PlantKind,
    fallback: PasteFallback,
):
    | { hours: Hour[]; priceSource?: "day" | "uniform" }
    | { partial: number }
    | { problem: PasteProblem; row?: number } {
    const lines = dayRows(text);
    const two = lines[0]?.length === 2;
    const rows = two && isTwoColumnHeader(lines[0]!) ? lines.slice(1) : lines;
    const read = readRows(rows, kind, two ? 2 : 4);
    if ("problem" in read)
        return read.problem === "fourColumns"
            ? { ...read, problem: "twoOrFourColumns" }
            : read;
    if (!two) return read;
    const { hours } = read;
    const full = hours.length === 24;
    if (!full && !fallback.uniform) return { partial: hours.length };
    if (full && !fallback.day?.length) return { problem: "noDayPrices" };
    for (const [hour, row] of hours.entries()) {
        const price = full
            ? fallback.day?.find((m) => m.hour === hour)
            : fallback.uniform;
        if (price) {
            row.dayAheadPrice = price.dayAheadPrice;
            row.systemMarginalPrice = price.systemMarginalPrice;
        } else if (row.planMwh || row.producedMwh)
            return { problem: "nightPriceMissing", row: hour + 1 };
    }
    return { hours, priceSource: full ? "day" : "uniform" };
}

export function samplePaste(prices: readonly MarketHour[] | null): string {
    const twoCol = Boolean(prices?.length);
    return Array.from({ length: 24 }, (_, h) => {
        const { planMwh, producedMwh } = exampleEnergy(h, {
            mode: "surprise",
            centre: noon,
        });
        return (twoCol ? [planMwh, producedMwh] : [planMwh, producedMwh, 0, 0])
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

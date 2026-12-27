import type { components } from "@/lib/schema";

export type ErrorCostData = components["schemas"]["ErrorCostOutput"];
export type ErrorCostDay = components["schemas"]["DayErrorCostOutput"];
export type ErrorCostHour = components["schemas"]["HourErrorCostOutput"];
export type ErrorCostPair = components["schemas"]["ErrorCostPairOutput"];
export type BillingSegment = components["schemas"]["BillingSegmentOutput"];
export type MonthRateNote = components["schemas"]["MonthRateNoteOutput"];
export type CostMetric = "imbalance" | "kupst";

/** Parse a kuruş decimal string ("123.45" or "-0.01") into exact integer kuruş. */
function parseKurus(value: string): bigint {
    const trimmed = value.trim();
    const negative = trimmed.startsWith("-");
    const unsigned = negative ? trimmed.slice(1) : trimmed;
    const [wholePart = "0", fracPart = ""] = unsigned.split(".");
    const fracTwo = `${fracPart}00`.slice(0, 2);
    const total = BigInt(wholePart || "0") * 100n + BigInt(fracTwo);
    return negative ? -total : total;
}

/** Round exact integer kuruş to whole TL using half-up away from zero. */
function kurusToWholeTl(kurus: bigint): number {
    const negative = kurus < 0n;
    const abs = negative ? -kurus : kurus;
    const whole = Number((abs + 50n) / 100n);
    if (whole === 0) return 0;
    return negative ? -whole : whole;
}

/** Round a kuruş decimal string ("123.45" or "-123.50") to whole TL using half-up away from zero. */
export function wholeTl(value: string): number {
    return kurusToWholeTl(parseKurus(value));
}

/** Round the exact difference (forecast - plan) once to whole TL. */
export function wholeTlDiff(
    plan: string,
    forecast: string,
    exactDifference?: string | null,
): number {
    if (exactDifference != null) return wholeTl(exactDifference);
    return kurusToWholeTl(parseKurus(forecast) - parseKurus(plan));
}

export function sumWholeTl(values: (string | null | undefined)[]): number {
    let total = 0n;
    for (const value of values) {
        if (value != null) total += parseKurus(value);
    }
    return kurusToWholeTl(total);
}

export function formatWholeTl(amount: number, locale: string): string {
    const formatted = new Intl.NumberFormat(
        locale === "tr" ? "tr-TR" : "en-US",
        {
            maximumFractionDigits: 0,
        },
    ).format(Math.abs(amount));
    return amount < 0 ? `−${formatted} TL` : `${formatted} TL`;
}

export function formatAbsWholeTl(amount: number, locale: string): string {
    const formatted = new Intl.NumberFormat(
        locale === "tr" ? "tr-TR" : "en-US",
        {
            maximumFractionDigits: 0,
        },
    ).format(Math.abs(amount));
    return `${formatted} TL`;
}

export function formatPriceTl(
    value: string | null,
    locale: string,
): string | null {
    if (value == null) return null;
    const numeric = Number(value);
    if (!Number.isFinite(numeric)) return null;
    return new Intl.NumberFormat(locale === "tr" ? "tr-TR" : "en-US", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
    }).format(numeric);
}

export function shiftMonth(month: string, delta: number): string {
    const [yearRaw, monthRaw] = month.split("-");
    const total = Number(yearRaw) * 12 + (Number(monthRaw) - 1) + delta;
    const nextYear = Math.floor(total / 12);
    const nextMonth = (total % 12) + 1;
    return `${String(nextYear).padStart(4, "0")}-${String(nextMonth).padStart(2, "0")}`;
}

export function formatMonthTitle(month: string, locale: string): string {
    const [yearRaw, monthRaw] = month.split("-");
    const date = new Date(Date.UTC(Number(yearRaw), Number(monthRaw) - 1, 1));
    const text = new Intl.DateTimeFormat(locale === "tr" ? "tr-TR" : "en-US", {
        month: "long",
        year: "numeric",
        timeZone: "UTC",
    }).format(date);
    return text.charAt(0).toLocaleUpperCase(locale) + text.slice(1);
}

export function formatDayShort(isoDate: string, locale: string): string {
    const date = new Date(`${isoDate}T00:00:00Z`);
    return new Intl.DateTimeFormat(locale === "tr" ? "tr-TR" : "en-US", {
        day: "numeric",
        month: "long",
        timeZone: "UTC",
    }).format(date);
}

export function formatDayWithYear(isoDate: string, locale: string): string {
    const date = new Date(`${isoDate}T00:00:00Z`);
    return new Intl.DateTimeFormat(locale === "tr" ? "tr-TR" : "en-US", {
        day: "numeric",
        month: "long",
        year: "numeric",
        timeZone: "UTC",
    }).format(date);
}

export function dayNumber(isoDate: string): number {
    return Number(isoDate.slice(8, 10));
}

export function metricValue(pair: ErrorCostPair, metric: CostMetric): string {
    return metric === "imbalance" ? pair.imbalance_tl : pair.kupst_tl;
}

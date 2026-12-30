import { plantDay, shiftDay } from "./format/time";
import type { SystemDirection } from "./imbalance";
import type { MarketRuleBook } from "./market-rules";

export type PriceRow = [string | null, string | null, SystemDirection | null];
export type MarketMonth = {
    month: string;
    checked: string;
    settled: boolean;
    rows: PriceRow[];
    rules: MarketRuleBook;
};
export type ServedMarketMonth = MarketMonth & { servedAt: string };

export function daysInMonth(month: string) {
    return new Date(
        Date.UTC(Number(month.slice(0, 4)), Number(month.slice(5)), 0),
    ).getUTCDate();
}

export const firstMonth = "2025-01";
export const runningMonth = (at: Date) =>
    plantDay("Europe/Istanbul", 0, at).slice(0, 7);

// Newest first.
export function monthsThrough(last: string) {
    const months: string[] = [];
    for (
        let month = last;
        month >= firstMonth;
        month = shiftDay(month + "-01", -1).slice(0, 7)
    )
        months.push(month);
    return months;
}

export const freshnessMs = 15 * 60_000;
export const fresh = (checked: string, now: number) => {
    const age = now - Date.parse(checked);
    return age >= -60_000 && age < freshnessMs;
};

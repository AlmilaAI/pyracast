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

export const freshnessMs = 15 * 60_000;
export const fresh = (checked: string, now: number) => {
    const age = now - Date.parse(checked);
    return age >= -60_000 && age < freshnessMs;
};

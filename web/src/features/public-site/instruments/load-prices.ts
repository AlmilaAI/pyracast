import type { MarketHour } from "./market-days";

// The 510 hours download with the first change of date, not with the page.
export async function pricesOf(day: string): Promise<MarketHour[] | null> {
    try {
        const { marketHours } = await import("./market-days");
        const hours = marketHours(day);
        return hours.length ? hours : null;
    } catch {
        return null;
    }
}

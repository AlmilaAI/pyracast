import type { MarketHour } from "./market-days";

// The 510 hours download with the first change of date or hour, not with the page.
const sample = () => import("./market-days").catch(() => null);

export async function pricesOf(day: string): Promise<MarketHour[] | null> {
    const hours = (await sample())?.marketHours(day);
    return hours?.length ? hours : null;
}

export async function hoursAt(hour: number): Promise<MarketHour[] | null> {
    const loaded = await sample();
    return (
        loaded &&
        loaded.marketSample.dates.flatMap((day) =>
            loaded.marketHours(day, hour, hour),
        )
    );
}

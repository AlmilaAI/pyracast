import type { MarketHour } from "./market-days";

export type PriceRow = [
    hour: number,
    ptf: number,
    smf: number,
    direction: MarketHour["direction"],
];

export function expandPrices(rows: PriceRow[]): MarketHour[] {
    return rows.map(
        ([hour, dayAheadPrice, systemMarginalPrice, direction]) => ({
            hour,
            dayAheadPrice,
            systemMarginalPrice,
            direction,
        }),
    );
}

// The 620 hours download with the first change of date or hour, not with the page.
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

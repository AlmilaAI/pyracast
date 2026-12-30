import { readFileSync } from "node:fs";
import path from "node:path";

export type AccuracySums = {
    plants: number;
    output_wh: number;
    model_error_wh: number;
    plan_error_wh: number;
    model_error_shares: number;
    plan_error_shares: number;
};

type Period<Sums> = {
    first_day: string;
    last_day: string;
    yekdem: Sums;
    other: Sums;
};

/** What scripts/kgup_accuracy.py writes. */
export type AccuracyFile = {
    calculated_on: string;
    after_prices: boolean;
    low_price_stops: boolean;
    learned_from_settled_output: boolean;
    recorded_outages: boolean;
    weather_arrival_proven: boolean;
    yek_list_year: number;
    plants_with_public_output: number;
    total: Period<AccuracySums & { model_closer: number }>;
    months: (Period<AccuracySums> & { month: string })[];
};

type Check = (value: unknown) => boolean;

/** Wants a check for every field of the type, so that none is added without one. */
const has =
    <T>(fields: Record<keyof T, Check>): Check =>
    (value) =>
        typeof value === "object" &&
        value !== null &&
        Object.entries<Check>(fields).every(([name, holds]) =>
            holds((value as Record<string, unknown>)[name]),
        );
const flag: Check = (value) => typeof value === "boolean";
const amount: Check = (value) => Number.isFinite(value) && Number(value) >= 0;
const count: Check = (value) => Number.isInteger(value) && Number(value) > 0;
const day: Check = (value) =>
    typeof value === "string" &&
    /^\d{4}-\d{2}-\d{2}$/.test(value) &&
    !Number.isNaN(Date.parse(value));
const month: Check = (value) => typeof value === "string" && day(`${value}-01`);

const sums = {
    plants: count,
    output_wh: amount,
    model_error_wh: amount,
    plan_error_wh: amount,
    model_error_shares: amount,
    plan_error_shares: amount,
};
const period = { first_day: day, last_day: day };
const monthly = has<AccuracyFile["months"][number]>({
    ...period,
    month,
    yekdem: has<AccuracySums>(sums),
    other: has<AccuracySums>(sums),
});
type TotalSums = AccuracyFile["total"]["yekdem"];
const totalSums = has<TotalSums>({ ...sums, model_closer: amount });
const complete = has<AccuracyFile>({
    calculated_on: day,
    after_prices: flag,
    low_price_stops: flag,
    learned_from_settled_output: flag,
    recorded_outages: flag,
    weather_arrival_proven: flag,
    yek_list_year: count,
    plants_with_public_output: count,
    total: has<AccuracyFile["total"]>({
        ...period,
        yekdem: totalSums,
        other: totalSums,
    }),
    months: (value) =>
        Array.isArray(value) && value.length > 0 && value.every(monthly),
});

export function isAccuracyFile(value: unknown): value is AccuracyFile {
    return complete(value);
}

function read(): AccuracyFile | null {
    const file = process.env.PYRACAST_KGUP_ACCURACY;
    if (!file) return null;
    try {
        const content: unknown = JSON.parse(
            readFileSync(path.resolve(file), "utf8"),
        );
        if (isAccuracyFile(content)) return content;
        throw new Error(`${file} does not hold the accuracy figures`);
    } catch (error) {
        console.error(`The KGÜP accuracy page stays closed. ${String(error)}`);
        return null;
    }
}

// Proxy, pages and sitemap are bundled apart; one process reads the file once for all of them.
const shared = globalThis as { kgupAccuracy?: { file: AccuracyFile | null } };

/** Null while the page is closed. Everything that shows, links or lists the page asks here. */
export const kgupAccuracyFile = (shared.kgupAccuracy ??= { file: read() }).file;

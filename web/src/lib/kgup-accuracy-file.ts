import { readFileSync } from "node:fs";
import path from "node:path";

type Energies = {
    plants: number;
    output_wh: number;
    model_error_wh: number;
    plan_error_wh: number;
};

export type AccuracyDay = Energies & { day: string };

export type AccuracySums = Energies & {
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
    output_in_the_dark: {
        plants: number;
        days: number;
    };
    total: Period<AccuracySums & { model_closer: number }>;
    days?: AccuracyDay[];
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
const whole: Check = (value) =>
    Number.isSafeInteger(value) && Number(value) >= 0;
const day: Check = (value) =>
    typeof value === "string" &&
    /^\d{4}-\d{2}-\d{2}$/.test(value) &&
    // A 31 June would pass as 1 July.
    new Date(Date.parse(value) || 0).toISOString().startsWith(value);
const month: Check = (value) => day(`${String(value)}-01`);

const energies = {
    plants: whole,
    output_wh: whole,
    model_error_wh: whole,
    plan_error_wh: whole,
};
const dailyFields = { day, ...energies };
const daily = has<AccuracyDay>(dailyFields);
const fieldCount = Object.keys(dailyFields).length;
const sums = {
    ...energies,
    model_error_shares: Number.isFinite,
    plan_error_shares: Number.isFinite,
};
const period = { first_day: day, last_day: day };
const monthly = has<AccuracyFile["months"][number]>({
    ...period,
    month,
    yekdem: has<AccuracySums>(sums),
    other: has<AccuracySums>(sums),
});
type TotalSums = AccuracyFile["total"]["yekdem"];
const totalSums = has<TotalSums>({ ...sums, model_closer: whole });
const complete = has<AccuracyFile>({
    calculated_on: day,
    after_prices: flag,
    low_price_stops: flag,
    learned_from_settled_output: flag,
    recorded_outages: flag,
    weather_arrival_proven: flag,
    yek_list_year: whole,
    plants_with_public_output: whole,
    output_in_the_dark: has<AccuracyFile["output_in_the_dark"]>({
        plants: whole,
        days: whole,
    }),
    total: has<AccuracyFile["total"]>({
        ...period,
        yekdem: totalSums,
        other: totalSums,
    }),
    days: (value) =>
        value === undefined ||
        (Array.isArray(value) &&
            value.every(
                (row) => daily(row) && Object.keys(row).length === fieldCount,
            )),
    months: (value) => Array.isArray(value) && value.every(monthly),
});

// An error as large as the AC power in every hour is a share of one for each plant.
const plausibleSums = ({ plants, ...sums }: AccuracySums) =>
    plants >= 5 &&
    [sums.model_error_shares, sums.plan_error_shares].every(
        (share) => share > 0 && share <= plants,
    );

function matches(
    rows: AccuracyDay[],
    { first_day, last_day, yekdem, other }: Period<Energies>,
) {
    return (
        rows[0]?.day === first_day &&
        rows.at(-1)?.day === last_day &&
        rows.every(
            ({ plants }) =>
                plants >= 5 && plants <= yekdem.plants + other.plants,
        ) &&
        (["output_wh", "model_error_wh", "plan_error_wh"] as const).every(
            (key) =>
                rows.reduce((sum, row) => sum + row[key], 0) ===
                yekdem[key] + other[key],
        )
    );
}

function consistentDays({ days, months, total }: AccuracyFile) {
    if (!days) return true;
    const groups = Map.groupBy(days, (row) => row.day.slice(0, 7));
    return (
        groups.size === months.length &&
        matches(days, total) &&
        days.every((row, i) => !i || row.day > days[i - 1]!.day) &&
        months.every((period) =>
            matches(groups.get(period.month) ?? [], period),
        )
    );
}

function plausible({
    calculated_on,
    output_in_the_dark,
    total,
    months,
}: AccuracyFile): boolean {
    const ends = months.flatMap((part) => [part.first_day, part.last_day]);
    const days = [total.first_day, ...ends, total.last_day, calculated_on];
    return (
        months.length > 0 &&
        (output_in_the_dark.plants === 0) === (output_in_the_dark.days === 0) &&
        output_in_the_dark.days >= output_in_the_dark.plants &&
        days.every((day, index) => index === 0 || days[index - 1]! <= day) &&
        months.every((part) => part.first_day.startsWith(part.month)) &&
        [total, ...months]
            .flatMap(({ yekdem, other }) => [yekdem, other])
            .every(plausibleSums) &&
        [total.yekdem, total.other].every(
            (sums) => sums.model_closer <= sums.plants,
        )
    );
}

export function isAccuracyFile(value: unknown): value is AccuracyFile {
    return (
        complete(value) &&
        plausible(value as AccuracyFile) &&
        consistentDays(value as AccuracyFile)
    );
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

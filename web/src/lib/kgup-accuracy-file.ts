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

function read(): AccuracyFile | null {
    const file = process.env.PYRACAST_KGUP_ACCURACY;
    if (!file) return null;
    try {
        return JSON.parse(
            readFileSync(path.resolve(file), "utf8"),
        ) as AccuracyFile;
    } catch (error) {
        console.error("The KGÜP accuracy page stays closed", error);
        return null;
    }
}

/** Null while the page is closed: the setting names no file, or none that can be read. */
export const kgupAccuracyFile = read();

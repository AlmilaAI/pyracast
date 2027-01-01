import type { AccuracyFile, AccuracySums } from "@/lib/kgup-accuracy-file";

export const accuracyGroups = ["yekdem", "other", "all"] as const;
type AccuracyGroup = (typeof accuracyGroups)[number];

/** Errors as fractions: of AC power, equal weight for each plant, and of total output, if any. */
type SeriesErrors<Share> = { model: Share; plan: Share };
type AccuracyFigures = {
    plants: number;
    ofAcPower: SeriesErrors<number>;
    ofOutput: SeriesErrors<number | null>;
};

function added(parts: readonly AccuracySums[]): AccuracySums {
    const sum = (key: keyof AccuracySums) =>
        parts.reduce((total, part) => total + part[key], 0);
    return {
        plants: sum("plants"),
        output_wh: sum("output_wh"),
        model_error_wh: sum("model_error_wh"),
        plan_error_wh: sum("plan_error_wh"),
        model_error_shares: sum("model_error_shares"),
        plan_error_shares: sum("plan_error_shares"),
    };
}

function figuresOf(
    entry: { yekdem: AccuracySums; other: AccuracySums },
    group: AccuracyGroup,
): AccuracyFigures {
    const sums = added(
        group === "all" ? [entry.yekdem, entry.other] : [entry[group]],
    );
    const ofOutput = (error: number) =>
        sums.output_wh > 0 ? error / sums.output_wh : null;
    return {
        plants: sums.plants,
        ofAcPower: {
            model: sums.model_error_shares / sums.plants,
            plan: sums.plan_error_shares / sums.plants,
        },
        ofOutput: {
            model: ofOutput(sums.model_error_wh),
            plan: ofOutput(sums.plan_error_wh),
        },
    };
}

export function accuracyFrom(file: AccuracyFile) {
    const { total } = file;
    const modelCloser = {
        yekdem: total.yekdem.model_closer,
        other: total.other.model_closer,
        all: total.yekdem.model_closer + total.other.model_closer,
    };
    const totals = accuracyGroups.map((group) => ({
        group,
        modelCloser: modelCloser[group],
        ...figuresOf(total, group),
    }));
    const monthly = accuracyGroups.map((group) => ({
        group,
        months: file.months.map((entry) => ({
            month: entry.month,
            firstDay: entry.first_day,
            lastDay: entry.last_day,
            ...figuresOf(entry, group),
        })),
    }));
    const highestError = Math.max(
        ...monthly.flatMap(({ months }) =>
            months.flatMap(({ ofAcPower }) => [
                ofAcPower.model,
                ofAcPower.plan,
            ]),
        ),
    );
    return {
        calculatedOn: file.calculated_on,
        firstDay: total.first_day,
        lastDay: total.last_day,
        afterPrices: file.after_prices,
        lowPriceStops: file.low_price_stops,
        learnedFromSettledOutput: file.learned_from_settled_output,
        recordedOutages: file.recorded_outages,
        weatherArrivalProven: file.weather_arrival_proven,
        yekListYear: file.yek_list_year,
        plantsWithPublicOutput: file.plants_with_public_output,
        plantsCompared: total.yekdem.plants + total.other.plants,
        outputInTheDark: file.output_in_the_dark,
        totals,
        monthly,
        /** One scale for every group, in percent of AC power. */
        errorTicks: Array.from(
            { length: Math.ceil((highestError * 100) / 5) + 1 },
            (_, index) => index * 5,
        ),
    };
}
export type Accuracy = ReturnType<typeof accuracyFrom>;
export type AccuracyMonth = Accuracy["monthly"][number]["months"][number];

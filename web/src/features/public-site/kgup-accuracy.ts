import type { Language } from "@/i18n/language";
import type { AccuracyFile, AccuracySums } from "@/lib/kgup-accuracy-file";
import { dateLocales } from "./date-locales";

export const utc = (day: string) => new Date(`${day}T00:00:00Z`);

export function dayRange(language: Language, first: string, last: string) {
    return new Intl.DateTimeFormat(dateLocales[language], {
        day: "numeric",
        month: "long",
        year: "numeric",
        timeZone: "UTC",
    }).formatRange(utc(first), utc(last));
}

export function errorReduction(
    { yekdem, other }: AccuracyFile["total"],
    language: Language,
) {
    const avoidedGwh = Math.round(
        (yekdem.plan_error_wh +
            other.plan_error_wh -
            yekdem.model_error_wh -
            other.model_error_wh) /
            1e9,
    );
    if (avoidedGwh <= 0) return null;
    const amount = new Intl.NumberFormat(language).format(avoidedGwh);
    const tr = language === "tr";
    const short = `${amount}\u00a0GWh ${tr ? "daha az hata" : "less error"}`;
    return {
        short,
        full: tr ? `İlk KGÜP’e göre ${short}` : `${short} than the first KGÜP`,
    };
}

export const accuracyGroups = ["yekdem", "other", "all"] as const;
type AccuracyGroup = (typeof accuracyGroups)[number];

/** Errors as fractions: of AC power, equal weight for each plant, and of total output, if any. */
type SeriesErrors<Share> = {
    model: Share;
    plan: Share;
    /** How far the model's error lies from the plan's, as a share of the plan's. */
    change: number | null;
};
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
    const change = (model: number, plan: number) =>
        plan > 0 ? model / plan - 1 : null;
    return {
        plants: sums.plants,
        ofAcPower: {
            model: sums.model_error_shares / sums.plants,
            plan: sums.plan_error_shares / sums.plants,
            change: change(sums.model_error_shares, sums.plan_error_shares),
        },
        ofOutput: {
            model: ofOutput(sums.model_error_wh),
            plan: ofOutput(sums.plan_error_wh),
            change:
                sums.output_wh > 0
                    ? change(sums.model_error_wh, sums.plan_error_wh)
                    : null,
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
        recordedOutages: file.recorded_outages,
        yekListYear: file.yek_list_year,
        plantsWithPublicOutput: file.plants_with_public_output,
        plantsCompared: total.yekdem.plants + total.other.plants,
        modelCloser: modelCloser.all,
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

import { groupByElapsedHour, localDayBoundsMs } from "@/lib/intervals";
import { sumMwh } from "@/lib/production";
import type { components } from "@/lib/schema";

export type Performance = components["schemas"]["PerformanceOutput"];
export type ComparisonDayData = Performance["days"][number];
export type ComparisonInterval = ComparisonDayData["hours"][number];

export const planIsComparedForecast = (day: ComparisonDayData) =>
    day.plan_matches_forecast?.kind === "compared";

export const scoredIntervals = (day: ComparisonDayData) =>
    day.score_intervals ?? day.compared_intervals;

/** Score evidence covers scored intervals only; a day without a score still shows its output. */
export const dayProvisional = (day: ComparisonDayData) =>
    scoredIntervals(day)
        ? day.evidence.provisional
        : day.provisional_production;

/** Beside a price mark, a stop at low prices needs no word of its own. */
export const saysOutage = ({
    outage,
    price_stop,
    zero_price,
    rejected_price,
}: ComparisonInterval) =>
    outage && !(price_stop && (zero_price || rejected_price != null));

/** The sum of the values, or null where one is missing: a missing reading is never zero. */
const completeSum = (values: (number | null)[]) =>
    values.every((value) => value != null) ? sumMwh(values) : null;

export const comparisonForecastTotal = (
    hours: readonly Pick<ComparisonInterval, "forecast_energy_mwh">[],
) =>
    hours.length
        ? completeSum(hours.map((hour) => hour.forecast_energy_mwh))
        : null;

function hourOf(
    quarters: ComparisonInterval[],
    start: string,
    end: string,
): ComparisonInterval {
    const total = (
        key: "actual_energy_mwh" | "forecast_energy_mwh" | "planned_energy_mwh",
    ) => completeSum(quarters.map((quarter) => quarter[key]));
    const actual = total("actual_energy_mwh");
    const forecast = total("forecast_energy_mwh");
    const scored = quarters.every((quarter) => quarter.scored);
    return {
        start,
        end,
        actual_energy_mwh: actual,
        forecast_energy_mwh: forecast,
        planned_energy_mwh: total("planned_energy_mwh"),
        forecast_error_mwh:
            scored && actual != null && forecast != null
                ? sumMwh([actual, -forecast])
                : null,
        plan_error_mwh: null,
        lower_error: null,
        provisional_production: quarters.some(
            (quarter) => quarter.provisional_production,
        ),
        outage: quarters.some((quarter) => quarter.outage),
        curtailed: quarters.some((quarter) => quarter.curtailed),
        scored,
    };
}

/** The hours of a day compared by the quarter; dark quarters are not part of the comparison. */
export function comparedQuarterHours(
    day: ComparisonDayData,
    timezone: string,
): { hour: ComparisonInterval; quarters: ComparisonInterval[] }[] {
    const [first] = day.hours;
    if (!first) return [];
    const startOf = (row: ComparisonInterval) => Date.parse(row.start);
    const [dayStartMs, dayEndMs] = localDayBoundsMs(
        day.date,
        timezone,
        startOf(first),
    );
    return groupByElapsedHour(day.hours, {
        dayStartMs,
        dayEndMs,
        startOf,
    }).map(({ startMs, endMs, rows }) => ({
        hour: hourOf(
            rows,
            new Date(startMs).toISOString(),
            new Date(endMs).toISOString(),
        ),
        quarters: rows,
    }));
}

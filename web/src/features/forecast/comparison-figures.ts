import { groupByElapsedHour, localDayBoundsMs } from "@/lib/intervals";
import { sumMwh } from "@/lib/production";
import type { components } from "@/lib/schema";

export type Performance = components["schemas"]["PerformanceOutput"];
export type ComparisonDayData = Performance["days"][number];
export type ComparisonInterval = ComparisonDayData["hours"][number];

export const planIsComparedForecast = (day: ComparisonDayData) =>
    day.plan_matches_forecast?.kind === "compared";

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

export type MarkedRange =
    | { kind: "none" | "all" | "scattered" }
    | { kind: "since" | "until"; date: string };

/** Where the marked days lie: since a day up to the last one, or from the first one until a day. */
function markedRange(
    days: readonly ComparisonDayData[],
    isMarked: (day: ComparisonDayData) => boolean,
    direction: "since" | "until",
): MarkedRange {
    const ordered = direction === "since" ? days : days.toReversed();
    const index = ordered.findIndex(isMarked);
    const edge = ordered[index];
    if (!edge) return { kind: "none" };
    if (!ordered.slice(index).every(isMarked)) return { kind: "scattered" };
    return index === 0 ? { kind: "all" } : { kind: direction, date: edge.date };
}

const isProvisional = (day: ComparisonDayData) =>
    day.provisional_production !== "none";

export function provisionalRange(
    days: readonly ComparisonDayData[],
): MarkedRange {
    const produced = days.filter(
        (day) =>
            isProvisional(day) ||
            day.hours.some((hour) => hour.actual_energy_mwh != null),
    );
    return markedRange(produced, isProvisional, "since");
}

export function calculatedAfterwardsRange(
    days: readonly ComparisonDayData[],
): MarkedRange {
    return markedRange(
        days.filter((day) => day.forecast_slot_at != null),
        (day) => day.forecast_calculated_afterwards,
        "until",
    );
}

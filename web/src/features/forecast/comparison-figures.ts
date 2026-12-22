import { groupByElapsedHour, localDayBoundsMs } from "@/lib/intervals";
import { sumMwh } from "@/lib/production";
import type { components } from "@/lib/schema";

export type Performance = components["schemas"]["PerformanceOutput"];
export type ComparisonDayData = Performance["days"][number];
export type ComparisonInterval = ComparisonDayData["hours"][number];

function hourOf(
    quarters: ComparisonInterval[],
    start: string,
    end: string,
): ComparisonInterval {
    const total = (
        key: "actual_energy_mwh" | "forecast_energy_mwh" | "planned_energy_mwh",
    ) => {
        const values = quarters.map((quarter) => quarter[key]);
        return values.every((value) => value != null) ? sumMwh(values) : null;
    };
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
                ? sumMwh([forecast, -actual])
                : null,
        plan_error_mwh: null,
        lower_error: null,
        provisional_production: quarters.some(
            (quarter) => quarter.provisional_production,
        ),
        outage: quarters.some((quarter) => quarter.outage),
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

export type ProvisionalRange =
    { kind: "none" | "all" | "scattered" } | { kind: "since"; date: string };

/** Where provisional production lies among the days that have production. */
export function provisionalRange(
    days: readonly ComparisonDayData[],
): ProvisionalRange {
    const isProvisional = (day: ComparisonDayData) =>
        day.provisional_production !== "none";
    const produced = days.filter(
        (day) =>
            isProvisional(day) ||
            day.hours.some((hour) => hour.actual_energy_mwh != null),
    );
    const index = produced.findIndex(isProvisional);
    const first = produced[index];
    if (!first) return { kind: "none" };
    if (!produced.slice(index).every(isProvisional))
        return { kind: "scattered" };
    return index === 0 ? { kind: "all" } : { kind: "since", date: first.date };
}

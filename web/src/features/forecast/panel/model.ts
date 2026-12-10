import type { Forecast } from "@/lib/api";
import { dataIntervalRange } from "@/lib/intervals";
import type { components } from "@/lib/schema";
import type { ForecastInterval as Interval } from "../forecast-intervals";

type Schemas = components["schemas"];

export type OutageScenario = Schemas["OutageScenarioOutput"];
export type ScenarioStatus = OutageScenario["status"];

// An estimated scenario holds only declared full outages, so its pair of figures names the full outage.
export const namesFullOutage = (status: ScenarioStatus | null | undefined) =>
    status === "estimated";
export type ForecastResult = Schemas["PlantForecastResultOutput"];
export type RetrospectiveValue = Schemas["RetrospectiveOutput"];

type ShownDay =
    | { kind: "issued"; result: ForecastResult }
    | { kind: "retrospective"; value: RetrospectiveValue }
    | { kind: "none" };

export function shownDay(forecast: Forecast): ShownDay {
    if (forecast.result) return { kind: "issued", result: forecast.result };
    if (forecast.retrospective)
        return { kind: "retrospective", value: forecast.retrospective };
    return { kind: "none" };
}

export function dayFigure(
    value:
        | Pick<RetrospectiveValue, "daylight" | "complete" | "energy_mwh">
        | undefined,
) {
    const summary = value?.daylight ?? value;
    const noDaylight = value?.daylight?.status === "polar_night";
    const partial = summary?.complete !== true && !noDaylight;
    return {
        noDaylight,
        partial,
        energy: partial ? undefined : summary?.energy_mwh,
    };
}

export function shownForecastTime(
    forecast: Pick<Forecast, "issue" | "selection">,
): string | undefined {
    const selection = forecast.selection;
    const option = selection?.options.find(
        (option) => option.forecast_id === selection.forecast_id,
    );
    return (
        option?.slot_at ??
        forecast.issue?.slot_at ??
        option?.fetched_at ??
        forecast.issue?.issued_at
    );
}

export function fullDayIntervals(
    rows: Interval[],
    start: unknown,
    end: unknown,
): Interval[] {
    if (typeof start !== "string" || typeof end !== "string") return rows;
    let cursor = Date.parse(start);
    const stop = Date.parse(end);
    if (!Number.isFinite(cursor) || !Number.isFinite(stop) || stop <= cursor)
        return rows;
    const result: Interval[] = [];
    for (const row of rows) {
        const begin = Date.parse(row.start);
        if (begin > cursor)
            result.push({
                start: new Date(cursor).toISOString(),
                end: row.start,
                quality_flags: ["missing_source_interval"],
            });
        result.push(row);
        cursor = Math.max(cursor, Date.parse(row.end));
    }
    if (cursor < stop)
        result.push({
            start: new Date(cursor).toISOString(),
            end,
            quality_flags: ["missing_source_interval"],
        });
    return result;
}

// `affected` is null without an outage scenario; a scenario without intervals leaves every affected value missing.
export function scenarioIntervals(
    rows: Interval[],
    affected: Interval[] | null,
): Interval[] {
    if (!affected) return rows;
    const byStart = new Map(affected.map((row) => [row.start, row]));
    return rows.map((row) => ({
        ...row,
        affected_mean_power_mw: byStart.get(row.start)?.mean_power_mw ?? null,
        affected_energy_mwh: byStart.get(row.start)?.energy_mwh ?? null,
        affected_quality_flags: byStart.get(row.start)?.quality_flags,
    }));
}

export function chartIntervals(
    rows: Interval[],
    showFullDay: boolean,
    day: Pick<RetrospectiveValue, "start" | "end">,
): Interval[] {
    if (showFullDay) return fullDayIntervals(rows, day.start, day.end);
    const positive = dataIntervalRange(
        rows,
        (row) => typeof row.mean_power_mw === "number" && row.mean_power_mw > 0,
    );
    return positive.length
        ? positive
        : dataIntervalRange(rows, (row) => row.mean_power_mw != null);
}

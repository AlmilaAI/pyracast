import type { Forecast } from "@/lib/api";
import type { HourEnergy } from "@/lib/exports";
import { formatEditableHourly, type HourlyPolicy } from "@/lib/format/number";
import {
    groupByElapsedHour,
    localDayBoundsMs,
    sumCompleteHour,
} from "@/lib/intervals";
import {
    dayFigure,
    daylightIntervals,
    displayedForecastVersion,
    scenarioIntervals,
    shownDay,
} from "./panel/model";

export type DayTotal =
    | { kind: "none" }
    | { kind: "incomplete" }
    | { kind: "total"; energy: number };

/** The figure that stands first on the Forecast page, recorded outages included. */
export function dayTotal(forecast: Forecast): DayTotal {
    const day = shownDay(forecast);
    if (day.kind !== "issued") return { kind: "none" };
    const { energy } = dayFigure(
        forecast.outage_scenario?.result ?? day.result,
    );
    return energy == null ? { kind: "incomplete" } : { kind: "total", energy };
}

/** Whether a provisional forecast stays one until its plant's administrator uploads a longer file. */
export const needsLongerFile = (forecast: Forecast) =>
    forecast.provisional_record_days != null &&
    forecast.production_by_upload &&
    !forecast.old_production_day &&
    !forecast.has_confirmed_file;

/** When the forecast of a day to come was made, and whether it is being updated. */
export const comingVersion = (forecast: Forecast, retrying: boolean) =>
    displayedForecastVersion(forecast, {
        isPast: false,
        retrying,
        canToggleAsIssued: false,
    });

/** The day by the hour, recorded outages included, also for a plant forecast by the quarter-hour. */
export function forecastHours(
    forecast: Forecast,
    includeEmptyHours = false,
): HourEnergy[] {
    const { result, outage_scenario: scenario } = forecast;
    if (!result) return [];
    const rows = scenarioIntervals(
        result.intervals ?? [],
        scenario ? (scenario.result.intervals ?? []) : null,
    );
    type Row = (typeof rows)[number];
    const sunlit = new Set(daylightIntervals(rows, result.daylight));
    const startOf = (row: Row) => Date.parse(row.start);
    const [dayStartMs, dayEndMs] = localDayBoundsMs(
        forecast.date,
        forecast.timezone,
    );
    return groupByElapsedHour(rows, {
        dayStartMs,
        dayEndMs,
        startOf,
        includeEmptyHours,
    }).map((hour) => {
        const total = (valueOf: (row: Row) => number | null | undefined) =>
            sumCompleteHour(hour.rows, hour.startMs, hour.endMs, {
                startOf,
                endOf: (row) => Date.parse(row.end),
                valueOf: (row) => valueOf(row) ?? null,
                sum: (values) => values.reduce((all, value) => all + value, 0),
            }).total;
        const withoutOutage = total((row) => row.energy_mwh);
        return {
            start: new Date(hour.startMs).toISOString(),
            end: new Date(hour.endMs).toISOString(),
            energy_mwh: scenario
                ? total((row) => row.affected_energy_mwh)
                : withoutOutage,
            without_outage_mwh: withoutOutage,
            sunlit: hour.rows.some((row) => sunlit.has(row)),
        };
    });
}

/** 24 hourly MWh values (`00:00`–`23:00` plant time) to paste into a plan, or null when a sunlit hour is missing. */
export function planColumn(
    forecast: Forecast,
    { scale, hourly_decimals: decimals }: HourlyPolicy,
    locale: string,
): string | null {
    const hours = forecastHours(forecast, true);
    if (!hours.length) return null;
    const sunlit = new Set(
        forecast.result?.daylight?.windows?.length
            ? daylightIntervals(hours, forecast.result.daylight)
            : hours,
    );
    const units: HourlyPolicy = {
        scale: 1,
        hourly_decimals: scale === 1000 ? decimals + 3 : decimals,
    };
    const lines: string[] = [];
    for (const hour of hours) {
        if (hour.energy_mwh === null && sunlit.has(hour)) return null;
        lines.push(formatEditableHourly(locale, hour.energy_mwh ?? 0, units));
    }
    return lines.join("\n");
}

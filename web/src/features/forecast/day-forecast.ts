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
    forecastIntervals,
    forecastResult,
} from "./panel/model";

export type DayTotal =
    | { kind: "none" }
    | { kind: "incomplete" }
    | { kind: "total"; energy: number };

/** The figure that stands first on the Forecast page, recorded outages included. */
export function dayTotal(forecast: Forecast): DayTotal {
    const result = forecastResult(forecast);
    if (!result) return { kind: "none" };
    const { energy } = dayFigure(result);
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
        retrying,
    });

function sumExactDecimals(values: readonly number[]): number {
    if (values.length <= 1) return values[0] ?? 0;
    const parts = values.map((value) => {
        const [mantissa = "0", expText = "0"] = value
            .toExponential()
            .split("e");
        const [intPart = "0", frac = ""] = mantissa.split(".");
        return {
            digits: BigInt(intPart + frac),
            scale: frac.length - Number(expText),
        };
    });
    const maxScale = Math.max(0, ...parts.map((part) => part.scale));
    let total = 0n;
    for (const { digits, scale } of parts) {
        total += digits * 10n ** BigInt(maxScale - scale);
    }
    return Number(`${total}e-${maxScale}`);
}

/** The day by the hour, recorded outages included, also for a plant forecast by the quarter-hour. */
export function forecastHours(
    forecast: Forecast,
    includeEmptyHours = false,
): HourEnergy[] {
    const { result } = forecast;
    if (!result) return [];
    const rows = forecastIntervals(forecast);
    type Row = (typeof rows)[number];
    const unstopped = new Map(
        (result.intervals ?? []).map((row) => [row.start, row.energy_mwh]),
    );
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
                sum: sumExactDecimals,
            }).total;
        return {
            start: new Date(hour.startMs).toISOString(),
            end: new Date(hour.endMs).toISOString(),
            energy_mwh: total((row) => row.energy_mwh),
            without_outage_mwh: total((row) => unstopped.get(row.start)),
            sunlit: hour.rows.some((row) => sunlit.has(row)),
        };
    });
}

export type PlanHourSeed = {
    start: string;
    end: string;
    sunlit: boolean;
    value: string;
    canonical: string | null;
};

/** Hourly MWh units matching Copy: scale 1000 adds three decimal places in MWh. */
export function planMwhPolicy({
    scale,
    hourly_decimals: decimals,
}: HourlyPolicy): HourlyPolicy {
    return {
        scale: 1,
        hourly_decimals: Math.min(6, scale === 1000 ? decimals + 3 : decimals),
    };
}

/** Complete outage-adjusted local hours in MWh rounded once as for Copy; known dark gaps become zero, missing daylight stays blank. */
export function planHours(
    forecast: Forecast,
    policy: HourlyPolicy,
    locale: string,
): PlanHourSeed[] {
    const hours = forecastHours(forecast, true);
    if (!hours.length) return [];
    const sunlit = new Set(
        forecast.result?.daylight?.windows?.length
            ? daylightIntervals(hours, forecast.result.daylight)
            : hours,
    );
    const units = planMwhPolicy(policy);
    return hours.map((hour) => {
        const isSunlit = sunlit.has(hour);
        if (hour.energy_mwh === null && isSunlit) {
            return {
                start: hour.start,
                end: hour.end,
                sunlit: true,
                value: "",
                canonical: null,
            };
        }
        const mwh = hour.energy_mwh ?? 0;
        return {
            start: hour.start,
            end: hour.end,
            sunlit: isSunlit,
            value: formatEditableHourly(locale, mwh, units),
            canonical: formatEditableHourly("en", mwh, units),
        };
    });
}

/** 24 hourly MWh values (`00:00`–`23:00` plant time) to paste into a plan, or null when a sunlit hour is missing. */
export function planColumn(
    forecast: Forecast,
    policy: HourlyPolicy,
    locale: string,
): string | null {
    const hours = planHours(forecast, policy, locale);
    if (!hours.length || hours.some((hour) => hour.canonical === null))
        return null;
    return hours.map((hour) => hour.value).join("\n");
}

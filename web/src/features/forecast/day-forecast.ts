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

const HOUR_MS = 3_600_000;

function sunlit(
    forecast: Forecast,
    start: number,
    end: number,
    hasRows: boolean,
) {
    const daylight = forecast.result?.daylight;
    if (daylight?.status === "polar_night") return false;
    if (daylight?.status === "polar_day") return true;
    return (
        daylight?.windows?.some(
            (window) =>
                Date.parse(window.start) < end &&
                Date.parse(window.end) > start,
        ) ?? hasRows
    );
}

// Find complete slots and pre-outage zeros without expanding or sorting intervals.
export function forecastCoverage(
    forecast: Forecast,
    [start, end]: readonly [number, number],
    sun: Set<number>,
) {
    const complete = new Map<number, number>();
    if (!forecast.result) return complete;
    const step = (forecast.result.resolution_minutes ?? 60) * 60_000;
    const slots = new Map<number, number>();
    const invalid = new Set<number>();
    const original = forecast.result.intervals ?? [];
    const rows = forecastIntervals(forecast);
    for (const [index, row] of rows.entries()) {
        const at = Date.parse(row.start);
        const hour = start + Math.floor((at - start) / HOUR_MS) * HOUR_MS;
        if (
            slots.has(at) ||
            (at - start) % step !== 0 ||
            Date.parse(row.end) - at !== step ||
            !Number.isFinite(row.energy_mwh)
        )
            invalid.add(hour);
        slots.set(at, original[index]?.energy_mwh ?? NaN);
    }
    for (let at = start; at < end; at += HOUR_MS) {
        const until = Math.min(at + HOUR_MS, end);
        let before = 0;
        let any = invalid.has(at);
        let full = !any && (step === 900_000 || step === HOUR_MS);
        if (step === 900_000 || step === HOUR_MS)
            for (let t = at; t < until; t += step) {
                const original = slots.get(t);
                if (original === undefined) full = false;
                else {
                    any = true;
                    before += original;
                }
            }
        if (sunlit(forecast, at, until, any)) sun.add(at);
        if (full) complete.set(at, before);
    }
    return complete;
}

type Interval = ReturnType<typeof forecastIntervals>[number];

function fillNight(
    rows: Interval[],
    start: number,
    end: number,
    step: number,
): Interval[] {
    if (step !== 900_000 && step !== HOUR_MS) return rows;
    const present = new Set(rows.map((row) => Date.parse(row.start)));
    const filled = rows.map((row) => ({
        ...row,
        energy_mwh: row.energy_mwh ?? 0,
    }));
    for (let at = start; at < end; at += step) {
        if (present.has(at)) continue;
        filled.push({
            start: new Date(at).toISOString(),
            end: new Date(at + step).toISOString(),
            energy_mwh: 0,
        });
    }
    return filled;
}

/** The day by the hour, recorded outages included, also for a plant forecast by the quarter-hour. */
export function forecastHours(
    forecast: Forecast,
    includeEmptyHours = false,
    options: { bounds?: readonly [number, number]; fillNight?: boolean } = {},
): HourEnergy[] {
    const { result } = forecast;
    if (!result) return [];
    const rows = forecastIntervals(forecast);
    type Row = (typeof rows)[number];
    const unstopped = new Map(
        (result.intervals ?? []).map((row) => [row.start, row.energy_mwh]),
    );

    const step = (result.resolution_minutes ?? 60) * 60_000;
    const startOf = (row: Row) => Date.parse(row.start);
    const [dayStartMs, dayEndMs] =
        options.bounds ?? localDayBoundsMs(forecast.date, forecast.timezone);
    return groupByElapsedHour(rows, {
        dayStartMs,
        dayEndMs,
        startOf,
        includeEmptyHours,
    }).map((hour) => {
        const lit = sunlit(
            forecast,
            hour.startMs,
            hour.endMs,
            hour.rows.length > 0,
        );
        const samples =
            options.fillNight && !lit
                ? fillNight(hour.rows, hour.startMs, hour.endMs, step)
                : hour.rows;
        const total = (valueOf: (row: Row) => number | null | undefined) =>
            sumCompleteHour(samples, hour.startMs, hour.endMs, {
                startOf,
                endOf: (row) => Date.parse(row.end),
                expectedDurationMs: step,
                valueOf: (row) => {
                    const energy = valueOf(row);
                    return Number.isFinite(energy) &&
                        (step === 900_000 || step === HOUR_MS)
                        ? energy!
                        : null;
                },
                sum: (values) => values.reduce((all, value) => all + value, 0),
            }).total;
        return {
            start: new Date(hour.startMs).toISOString(),
            end: new Date(hour.endMs).toISOString(),
            energy_mwh: total((row) => row.energy_mwh),
            without_outage_mwh: total((row) => unstopped.get(row.start)),
            sunlit: lit,
        };
    });
}

export function forecastGapId(start: string) {
    return `forecast-gap-${Date.parse(start)}`;
}

type Slot = Pick<HourEnergy, "start" | "end">;
export type PlanColumn =
    | { kind: "ready"; text: string }
    | { kind: "missing"; slots: Slot[] }
    | { kind: "clock" | "daylight" | "unavailable" };

export function planColumn(
    forecast: Forecast,
    { scale, hourly_decimals: decimals }: HourlyPolicy,
    locale: string,
    trial?: {
        result: NonNullable<Forecast["result"]>;
        plan_column: string | null;
    },
): PlanColumn {
    const active = trial
        ? {
              ...forecast,
              result: trial.result,
              outage_scenario: null,
              other_figure: null,
          }
        : forecast;
    const daylight = active.result?.daylight;
    const known =
        daylight?.status === "polar_night" ||
        daylight?.status === "polar_day" ||
        Boolean(
            daylight?.windows?.length &&
            daylight.windows.every(
                (w) => Date.parse(w.start) < Date.parse(w.end),
            ),
        );
    const hours = forecastHours(active, true, { fillNight: known });
    if (!hours.length) return { kind: "unavailable" };
    const missing = hours.filter(
        (hour) => (known || hour.sunlit) && !Number.isFinite(hour.energy_mwh),
    );
    if (missing.length) return { kind: "missing", slots: missing };
    if (
        hours.length !== 24 ||
        hours.some(
            (hour) => Date.parse(hour.end) - Date.parse(hour.start) !== HOUR_MS,
        )
    )
        return { kind: "clock" };
    if (!known) return { kind: "daylight" };
    if (trial) {
        const text = trial.plan_column;
        const number = locale === "tr" ? /^\d+(,\d+)?$/ : /^\d+(\.\d+)?$/;
        const lines = text?.split("\n");
        return text &&
            lines?.length === 24 &&
            lines.every(
                (line) =>
                    number.test(line) &&
                    Number.isFinite(Number(line.replace(",", "."))),
            )
            ? { kind: "ready", text }
            : { kind: "unavailable" };
    }
    const units: HourlyPolicy = {
        scale: 1,
        hourly_decimals: scale === 1000 ? decimals + 3 : decimals,
    };
    const lines = hours.map((hour) =>
        formatEditableHourly(locale, hour.energy_mwh!, units),
    );
    return { kind: "ready", text: lines.join("\n") };
}

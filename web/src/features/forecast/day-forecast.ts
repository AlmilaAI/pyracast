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

type Sample = {
    start: number;
    end: number;
    energy_mwh: number | null | undefined;
};

function fillNight(
    rows: Sample[],
    start: number,
    end: number,
    step: number,
): Sample[] {
    if (step !== 900_000 && step !== HOUR_MS) return rows;
    const present = new Set(rows.map((row) => row.start));
    const filled = rows.map((row) => ({
        ...row,
        energy_mwh: row.energy_mwh ?? 0,
    }));
    for (let at = start; at < end; at += step) {
        if (present.has(at)) continue;
        filled.push({
            start: at,
            end: at + step,
            energy_mwh: 0,
        });
    }
    return filled;
}

function hourlyValues(
    forecast: Forecast,
    includeEmptyHours = false,
    options: { bounds?: readonly [number, number]; fillNight?: boolean } = {},
) {
    const { result } = forecast;
    if (!result) return [];
    const rows = forecastIntervals(forecast).map(
        ({ start, end, energy_mwh }) => ({
            start: Date.parse(start),
            end: Date.parse(end),
            energy_mwh,
        }),
    );
    const unstopped = forecast.outage_scenario
        ? new Map(
              (result.intervals ?? []).map((row) => [
                  Date.parse(row.start),
                  row.energy_mwh,
              ]),
          )
        : null;

    const step = (result.resolution_minutes ?? 60) * 60_000;
    const startOf = (row: Sample) => row.start;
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
        const total = (valueOf: (row: Sample) => number | null | undefined) =>
            sumCompleteHour(samples, hour.startMs, hour.endMs, {
                startOf,
                endOf: (row) => row.end,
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
        const energy = total((row) => row.energy_mwh);
        return {
            start: hour.startMs,
            end: hour.endMs,
            energy_mwh: energy,
            without_outage_mwh: unstopped
                ? total((row) => unstopped.get(row.start))
                : energy,
            sunlit: lit,
        };
    });
}

// Query answers are immutable. A replacement answer invalidates only that plant's coverage.
const coverage = new WeakMap<Forecast, ReturnType<typeof hourlyValues>>();

export function forecastCoverage(
    forecast: Forecast,
    bounds: readonly [number, number],
) {
    let values = coverage.get(forecast);
    if (
        !values ||
        values[0]?.start !== bounds[0] ||
        values.at(-1)?.end !== bounds[1]
    ) {
        values = hourlyValues(forecast, true, { bounds });
        coverage.set(forecast, values);
    }
    return values;
}

export function forecastHours(
    forecast: Forecast,
    includeEmptyHours = false,
    options: { bounds?: readonly [number, number]; fillNight?: boolean } = {},
): HourEnergy[] {
    const values =
        includeEmptyHours && options.bounds && !options.fillNight
            ? forecastCoverage(forecast, options.bounds)
            : hourlyValues(forecast, includeEmptyHours, options);
    return values.map((hour) => ({
        ...hour,
        start: new Date(hour.start).toISOString(),
        end: new Date(hour.end).toISOString(),
    }));
}

export function forecastGapId(start: string) {
    return `forecast-gap-${Date.parse(start)}`;
}

/** Where the table shows an hour, for a link that goes there. */
export function forecastHourId(start: string) {
    return `forecast-hour-${Date.parse(start)}`;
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
    // Without daylight a gap may be night, so no hour is called missing and no plan is offered.
    if (!known) return { kind: "daylight" };
    const hours = forecastHours(active, true, { fillNight: true });
    const missing = hours.filter((hour) => !Number.isFinite(hour.energy_mwh));
    if (missing.length) return { kind: "missing", slots: missing };
    if (
        hours.length !== 24 ||
        hours.some(
            (hour) => Date.parse(hour.end) - Date.parse(hour.start) !== HOUR_MS,
        )
    )
        return { kind: "clock" };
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

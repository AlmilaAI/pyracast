import type { Forecast } from "@/lib/api";
import { formatEditableHourly, roundedEnergy } from "@/lib/format/number";
import {
    groupByElapsedHour,
    localDayBoundsMs,
    sumCompleteHour,
} from "@/lib/intervals";
import type { components } from "@/lib/schema";
import type { ForecastInterval as Interval } from "../forecast-intervals";
import {
    scenarioIntervals,
    type ForecastResult,
    type OutageScenario,
} from "./model";

type Schemas = components["schemas"];
type DisplayUnits = Schemas["DisplayUnitsOutput"];
type Regime = Schemas["RegimeOutput"] | null | undefined;
type RegimeRow = Schemas["RegimeRowOutput"];

const MARKET_ZONE = "Europe/Istanbul";
const PLAN_HOURS = 24;

export function regimeInForceOn(
    rows: readonly RegimeRow[] | undefined,
    day: string,
): RegimeRow | null {
    if (!rows?.length) return null;
    let best: RegimeRow | null = null;
    for (const row of rows) {
        if (
            row.first_day <= day &&
            (best === null || row.first_day > best.first_day)
        ) {
            best = row;
        }
    }
    return best;
}

/** Mirrors `files_plan` in `src/pyracast/plants/plan_source.py` for the shown day. */
export function filesPlanOnDay(
    timezone: string,
    regime: Regime,
    displayUnits: Pick<DisplayUnits, "regime">,
    day: string,
): boolean {
    if (timezone !== MARKET_ZONE) return false;
    const active = regimeInForceOn(regime?.rows, day);
    if (active === null) return displayUnits.regime !== "unlicensed";
    return (
        active.licence_kind === "licensed" ||
        active.grid_level === "transmission" ||
        active.seller === "aggregator"
    );
}

export function canCopyPlanDay({
    timezone,
    regime,
    displayUnits,
    date,
    today,
}: {
    timezone: string;
    regime: Regime;
    displayUnits: Pick<DisplayUnits, "regime">;
    date: string;
    today: string;
}): boolean {
    return (
        Boolean(date) &&
        date > today &&
        filesPlanOnDay(timezone, regime, displayUnits, date)
    );
}

function isNonNegativeFinite(value: unknown): value is number {
    return typeof value === "number" && Number.isFinite(value) && value >= 0;
}

function powerLimitMw(result: ForecastResult | undefined): number | null {
    if (!result) return null;
    if (isNonNegativeFinite(result.limit_mw)) return result.limit_mw;
    const config = result.configuration;
    if (!config) return null;
    const limits: number[] = [];
    if (isNonNegativeFinite(config.inverter_capacity_mw))
        limits.push(config.inverter_capacity_mw);
    if (
        config.measurement_basis === "net_export" &&
        isNonNegativeFinite(config.export_limit_mw)
    )
        limits.push(config.export_limit_mw);
    return limits.length ? Math.min(...limits) : null;
}

function dayBoundsMs(
    rows: readonly Interval[],
    day: {
        date: string;
        timezone: string;
        start?: unknown;
        end?: unknown;
    },
): readonly [number, number] {
    if (typeof day.start === "string" && typeof day.end === "string") {
        const startMs = Date.parse(day.start);
        const endMs = Date.parse(day.end);
        if (
            Number.isFinite(startMs) &&
            Number.isFinite(endMs) &&
            endMs > startMs
        )
            return [startMs, endMs];
    }
    const sampleMs = rows[0] ? Date.parse(rows[0].start) : undefined;
    return localDayBoundsMs(day.date, day.timezone, sampleMs);
}

function plainFloatSum(values: readonly number[]): number {
    let total = 0;
    for (const value of values) total += value;
    return total;
}

function formatTruncatedMwh(
    limitMw: number,
    decimals: number,
    locale: string,
): string {
    const literal = String(limitMw) as Intl.StringNumericLiteral;
    const canonical = new Intl.NumberFormat("en", {
        useGrouping: false,
        minimumFractionDigits: decimals,
        maximumFractionDigits: decimals,
        roundingMode: "trunc",
    }).format(literal);
    if (Number(canonical) === 0) return "0";
    return new Intl.NumberFormat(locale, {
        useGrouping: false,
        minimumFractionDigits: decimals,
        maximumFractionDigits: decimals,
        roundingMode: "trunc",
    }).format(literal);
}

function formatPlanMwh(
    energyMwh: number,
    limitMw: number | null,
    decimals: number,
    locale: string,
): string {
    const capped = limitMw !== null ? Math.min(energyMwh, limitMw) : energyMwh;
    const rounded = roundedEnergy(capped, 1, decimals);
    if (rounded === 0) return "0";
    if (limitMw !== null && rounded > limitMw)
        return formatTruncatedMwh(limitMw, decimals, locale);
    return formatEditableHourly(locale, capped, {
        scale: 1,
        hourly_decimals: decimals,
    });
}

export type PlanColumnResult =
    | { ok: true; values: string[]; text: string }
    | { ok: false; reason: "missing_hours" };

/**
 * 24 hourly MWh values (`00:00` to `23:00` in plant time) for pasting into a plan table.
 * Refuses to produce a partial column when any daylight-overlapping hour (or any hour without
 * known daylight windows) is missing, because pasting a gap or zero into a plan costs deviation
 * charges and can forfeit YEKDEM support.
 */
export function buildPlanColumn({
    forecast,
    result,
    scenario,
    displayUnits,
    locale,
}: {
    forecast: Pick<Forecast, "date" | "timezone">;
    result: ForecastResult;
    scenario: OutageScenario | null;
    displayUnits: Pick<DisplayUnits, "scale" | "hourly_decimals">;
    locale: string;
}): PlanColumnResult {
    const rows = scenarioIntervals(
        result.intervals ?? [],
        scenario ? (scenario.result.intervals ?? []) : null,
    );
    const [dayStartMs, dayEndMs] = dayBoundsMs(rows, {
        date: forecast.date,
        timezone: forecast.timezone,
        start: result.start,
        end: result.end,
    });
    const buckets = groupByElapsedHour(rows, {
        dayStartMs,
        dayEndMs,
        startOf: (row) => Date.parse(row.start),
        includeEmptyHours: true,
    });
    if (buckets.length !== PLAN_HOURS)
        return { ok: false, reason: "missing_hours" };

    const daylight = result.daylight ?? scenario?.result.daylight;
    const isPolarNight = daylight?.status === "polar_night";
    const windows = daylight?.windows;
    const overlapsDaylight = (startMs: number, endMs: number): boolean => {
        if (isPolarNight) return false;
        // Without non-empty daylight windows, missing hours cannot safely be assumed to be night.
        if (!windows || windows.length === 0) return true;
        return windows.some((window) => {
            const wStart = Date.parse(window.start);
            const wEnd = Date.parse(window.end);
            return (
                Number.isFinite(wStart) &&
                Number.isFinite(wEnd) &&
                startMs < wEnd &&
                endMs > wStart
            );
        });
    };

    const limitMw = powerLimitMw(scenario?.result) ?? powerLimitMw(result);
    const mwhDecimals =
        displayUnits.scale === 1000
            ? displayUnits.hourly_decimals + 3
            : displayUnits.hourly_decimals;

    const values: string[] = [];
    for (const bucket of buckets) {
        const summed = sumCompleteHour(
            bucket.rows,
            bucket.startMs,
            bucket.endMs,
            {
                startOf: (row) => Date.parse(row.start),
                endOf: (row) => Date.parse(row.end),
                valueOf: (row) => {
                    const raw = scenario
                        ? row.affected_energy_mwh
                        : row.energy_mwh;
                    return isNonNegativeFinite(raw) ? raw : null;
                },
                sum: plainFloatSum,
            },
        );
        let energy: number;
        if (summed.complete && summed.total !== null) {
            energy = summed.total;
        } else if (!overlapsDaylight(bucket.startMs, bucket.endMs)) {
            energy = 0;
        } else {
            return { ok: false, reason: "missing_hours" };
        }
        values.push(formatPlanMwh(energy, limitMw, mwhDecimals, locale));
    }

    return { ok: true, values, text: values.join("\n") };
}

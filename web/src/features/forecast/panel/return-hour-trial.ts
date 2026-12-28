import type { Forecast } from "@/lib/api";
import { formatEditableHourly, type HourlyPolicy } from "@/lib/format/number";
import { localDayBoundsMs } from "@/lib/intervals";
import type { components } from "@/lib/schema";
import type { ForecastInterval as Interval } from "../forecast-intervals";
import { daylightIntervals } from "./model";

export type ReturnHourStates = components["schemas"]["ReturnHourStatesOutput"];
export type OpenOutageItem = components["schemas"]["OpenOutageItemOutput"];

export type TrialChoice = {
    value: string;
    threshold: number;
    label: string;
};

/** Choices offered for each running open-ended outage: "Start of day" (threshold 0) + every sunlit hour. */
export function trialChoices(
    hours: readonly string[],
    formatTime: (iso: string) => string,
    startLabel: string,
): TrialChoice[] {
    return [
        { value: "start", threshold: 0, label: startLabel },
        ...hours.map((iso, index) => ({
            value: String(index),
            threshold: index,
            label: formatTime(iso),
        })),
    ];
}

/** Bitmask of outages still running at sunlit hour index `hourIndex`, matching the Excel lookup formula. */
export function trialMask(
    thresholds: readonly number[],
    hourIndex: number,
): number {
    let mask = 0;
    for (let bit = 0; bit < thresholds.length; bit++) {
        if ((thresholds[bit] ?? 0) > hourIndex) mask |= 1 << bit;
    }
    return mask;
}

function isoKey(iso: string): number {
    return Date.parse(iso);
}

function indexedByInstant(
    states: readonly Record<string, number>[],
): readonly Map<number, number>[] {
    return states.map((state) => {
        const map = new Map<number, number>();
        for (const [key, value] of Object.entries(state)) {
            map.set(isoKey(key), value);
        }
        return map;
    });
}

function hourIndexLookup(hours: readonly string[]): {
    byHourMs: Map<number, number>;
    firstMs: number;
    lastMs: number;
} {
    const byHourMs = new Map<number, number>();
    let firstMs = Infinity;
    let lastMs = -Infinity;
    for (let index = 0; index < hours.length; index++) {
        const ms = isoKey(hours[index]!);
        byHourMs.set(ms, index);
        if (ms < firstMs) firstMs = ms;
        if (ms > lastMs) lastMs = ms;
    }
    return { byHourMs, firstMs, lastMs };
}

function maskForInstant(
    startMs: number,
    thresholds: readonly number[],
    lookup: { byHourMs: Map<number, number>; firstMs: number; lastMs: number },
    dayStartMs: number,
): number {
    const hourMs =
        dayStartMs + Math.floor((startMs - dayStartMs) / 3_600_000) * 3_600_000;
    const direct = lookup.byHourMs.get(hourMs);
    if (direct !== undefined) return trialMask(thresholds, direct);
    if (hourMs < lookup.firstMs) return trialMask(thresholds, -1);
    return 0;
}

function parseDecimalParts(value: number): { digits: bigint; scale: number } {
    if (!Number.isFinite(value) || value === 0) return { digits: 0n, scale: 0 };
    const text = String(value);
    const sign = text.startsWith("-") ? -1n : 1n;
    const body = sign < 0n ? text.slice(1) : text;
    const [mantissa = "0", expPart] = body.split(/[eE]/);
    const exp = expPart ? Number(expPart) : 0;
    const [whole = "0", frac = ""] = mantissa.split(".");
    const raw = BigInt(`${whole}${frac}`);
    const scale = frac.length - exp;
    if (scale < 0)
        return { digits: sign * raw * 10n ** BigInt(-scale), scale: 0 };
    return { digits: sign * raw, scale };
}

function sumExactDecimals(values: readonly number[]): number {
    let maxScale = 0;
    const parsed = values.map((value) => {
        const part = parseDecimalParts(value);
        if (part.scale > maxScale) maxScale = part.scale;
        return part;
    });
    let total = 0n;
    for (const { digits, scale } of parsed) {
        total += digits * 10n ** BigInt(maxScale - scale);
    }
    if (total === 0n) return 0;
    if (maxScale === 0) return Number(total);
    const negative = total < 0n;
    const abs = (negative ? -total : total)
        .toString()
        .padStart(maxScale + 1, "0");
    const split = abs.length - maxScale;
    return Number(
        `${negative ? "-" : ""}${abs.slice(0, split)}.${abs.slice(split)}`,
    );
}

/** Exact decimal sum of sunlit hourly trial energies (MWh), matching Excel's `SUM` and `ROUND` at half-way boundaries. */
export function trialDayTotal(
    states: ReturnHourStates,
    thresholds: readonly number[],
): number {
    const terms: number[] = [];
    for (let index = 0; index < states.hours.length; index++) {
        const key = states.hours[index]!;
        const mask = trialMask(thresholds, index);
        terms.push(states.hourly_states[mask]?.[key] ?? 0);
    }
    return sumExactDecimals(terms);
}

/** Replace the second column (`other_energy_mwh` & `other_mean_power_mw`) with trial values. */
export function applyTrialIntervals(
    rows: readonly Interval[],
    states: ReturnHourStates,
    thresholds: readonly number[],
    {
        resolutionMinutes,
        date,
        timezone,
    }: { resolutionMinutes: number; date: string; timezone: string },
): Interval[] {
    const isQuarter = resolutionMinutes === 15;
    const source =
        isQuarter && states.quarter_states?.length
            ? states.quarter_states
            : states.hourly_states;
    const byMask = indexedByInstant(source);
    const lookup = hourIndexLookup(states.hours);
    const [dayStartMs] = localDayBoundsMs(date, timezone);
    const powerFactor = isQuarter ? 4 : 1;
    return rows.map((row) => {
        const startMs = isoKey(row.start);
        const mask = maskForInstant(startMs, thresholds, lookup, dayStartMs);
        const energy = byMask[mask]?.get(startMs) ?? null;
        return {
            ...row,
            other_energy_mwh: energy,
            other_mean_power_mw: energy == null ? null : energy * powerFactor,
        };
    });
}

/** 24 hourly MWh values (`00:00`–`23:00` plant time) for the active trial selection. */
export function trialPlanColumn(
    forecast: Pick<Forecast, "date" | "timezone" | "result">,
    states: ReturnHourStates,
    thresholds: readonly number[],
    { scale, hourly_decimals: decimals }: HourlyPolicy,
    locale: string,
): string | null {
    const [dayStartMs, dayEndMs] = localDayBoundsMs(
        forecast.date,
        forecast.timezone,
    );
    const byMask = indexedByInstant(states.hourly_states);
    const lookup = hourIndexLookup(states.hours);
    const hours: { start: string; end: string; energy: number | null }[] = [];
    for (let ms = dayStartMs; ms < dayEndMs; ms += 3_600_000) {
        const mask = maskForInstant(ms, thresholds, lookup, dayStartMs);
        const energy = byMask[mask]?.get(ms) ?? null;
        hours.push({
            start: new Date(ms).toISOString(),
            end: new Date(ms + 3_600_000).toISOString(),
            energy,
        });
    }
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
        if (hour.energy === null && sunlit.has(hour)) return null;
        lines.push(formatEditableHourly(locale, hour.energy ?? 0, units));
    }
    return lines.join("\n");
}

function stationRangeText(numbers: readonly number[]): string {
    const sorted = [...new Set(numbers)].sort((a, b) => a - b);
    const runs: number[][] = [];
    for (const num of sorted) {
        const last = runs.at(-1);
        if (last && num === last.at(-1)! + 1) last.push(num);
        else runs.push([num]);
    }
    return runs
        .map((run) =>
            run.length > 2 ? `${run[0]}–${run.at(-1)}` : run.join(", "),
        )
        .join(", ");
}

/** Equipment labels matching Excel's `_distinct_outage_labels`, disambiguated `(1)`, `(2)` when equal. */
export function outageControlLabels(
    outages: readonly OpenOutageItem[],
    {
        formatPanels,
        fullLabel,
        stationsLabel,
        panelsLabel,
    }: {
        formatPanels: (mw: number) => string;
        fullLabel: string;
        stationsLabel: (count: number, numbers: string) => string;
        panelsLabel: (panels: string) => string;
    },
): string[] {
    const raw = outages.map((item) => {
        if (item.effect === "plant_stopped") return fullLabel;
        if (item.stations_out.length) {
            return stationsLabel(
                item.stations_out.length,
                stationRangeText(item.stations_out),
            );
        }
        if (item.available_dc_mw != null) {
            return panelsLabel(formatPanels(item.available_dc_mw));
        }
        return fullLabel;
    });
    const totals = new Map<string, number>();
    for (const label of raw) totals.set(label, (totals.get(label) ?? 0) + 1);
    const seen = new Map<string, number>();
    return raw.map((label) => {
        if ((totals.get(label) ?? 0) <= 1) return label;
        const count = (seen.get(label) ?? 0) + 1;
        seen.set(label, count);
        return `${label} (${count})`;
    });
}

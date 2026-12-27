import type { Forecast } from "@/lib/api";
import {
    dataIntervalRange,
    groupByElapsedHour,
    localDayBoundsMs,
    sumCompleteHour,
} from "@/lib/intervals";
import type { components } from "@/lib/schema";
import type { ForecastInterval as Interval } from "../forecast-intervals";
import type { PastDayComparison } from "../past-day-comparison";

type Schemas = components["schemas"];

export type OutageScenario = Schemas["OutageScenarioOutput"];
// The names of the figure without and with the outage scenario.
export type ScenarioNames = { without: string; with: string };
export type ForecastResult = Schemas["PlantForecastResultOutput"];
export type RetrospectiveValue = Schemas["RetrospectiveValueOutput"];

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

type DisplayedForecastTime =
    | { kind: "warning"; at: string; retrying: boolean }
    | { kind: "as_issued"; at: string }
    | { kind: "updated"; at: string }
    | { kind: "prepared"; at: string }
    | { kind: "none" };

type DisplayedForecastVersion = {
    time: DisplayedForecastTime;
    updating: boolean;
    asIssuedToggle: { showingAsIssued: boolean; at: string } | null;
};

export function displayedForecastVersion(
    forecast: Pick<Forecast, "issue" | "selection" | "forecast_update">,
    {
        isPast,
        retrying,
        canToggleAsIssued,
    }: {
        isPast: boolean;
        retrying: boolean;
        canToggleAsIssued: boolean;
    },
): DisplayedForecastVersion {
    const update = forecast.forecast_update;
    const collected = shownForecastTime(forecast);
    const issuedAt = forecast.issue?.slot_at ?? null;
    const updatedAt = update?.updated_at ?? null;
    const asIssuedToggle =
        update?.as_issued_available && canToggleAsIssued && issuedAt
            ? {
                  showingAsIssued: Boolean(update.showing_as_issued),
                  at: issuedAt,
              }
            : null;
    const updating = Boolean(!isPast && update?.state === "updating");
    let time: DisplayedForecastTime = { kind: "none" };
    // A failed-update warning exclusively owns the displayed time, including the as-issued case.
    if (!isPast && update?.state === "failed") {
        const at = updatedAt ?? issuedAt ?? collected;
        if (at) time = { kind: "warning", at, retrying };
        return { time, updating: false, asIssuedToggle };
    }
    if (update?.showing_as_issued && issuedAt)
        time = { kind: "as_issued", at: issuedAt };
    else if (
        !isPast &&
        (update?.state === "updated" || update?.state === "updating") &&
        updatedAt
    )
        time = { kind: "updated", at: updatedAt };
    else if (!asIssuedToggle) {
        const at = forecast.issue?.issued_at ?? collected;
        if (at) time = { kind: "prepared", at };
    }
    return { time, updating, asIssuedToggle };
}

export function shownUpdateTime({
    forecast_update: update,
}: Pick<Forecast, "forecast_update">): string | undefined {
    const isUpdated = update?.as_issued_available && !update.showing_as_issued;
    return (isUpdated && update.updated_at) || undefined;
}

export type ForecastDataLine =
    | { kind: "weather"; arrival: string; productionDay: string | null }
    | { kind: "as_issued"; at: string }
    | { kind: "prepared"; at: string }
    | { kind: "none" };

export function forecastUpdateState(
    forecast: Pick<
        Forecast,
        | "plant_id"
        | "date"
        | "issue"
        | "selection"
        | "forecast_update"
        | "refresh_state"
    >,
    {
        isPast,
        retrying,
        refreshing,
        readFailed,
        offline,
        canToggleAsIssued,
    }: {
        isPast: boolean;
        retrying: boolean;
        refreshing: boolean;
        readFailed: boolean;
        offline: boolean;
        canToggleAsIssued: boolean;
    },
) {
    const version = displayedForecastVersion(forecast, {
        isPast,
        retrying,
        canToggleAsIssued,
    });
    const waitingForUpdate =
        version.updating && !forecast.forecast_update?.showing_as_issued;
    const late = Boolean(
        waitingForUpdate &&
        (forecast.forecast_update?.late || readFailed || offline),
    );
    const waitEpisode = `${forecast.plant_id}|${forecast.date}|${forecast.issue?.slot_at ?? ""}|${forecast.forecast_update?.updated_at ?? ""}`;
    const awaitingRefresh = Boolean(refreshing && !isPast);
    const live =
        !forecast.forecast_update?.showing_as_issued &&
        version.time.kind !== "warning";
    const refreshState =
        live && !isPast ? (forecast.refresh_state ?? "none") : "none";
    const previousAt =
        version.time.kind !== "none"
            ? version.time.at
            : (forecast.issue?.issued_at ?? shownForecastTime(forecast));
    return {
        version,
        waitingForUpdate,
        late,
        waitEpisode,
        awaitingRefresh,
        live,
        refreshState,
        previousAt,
    };
}

export function forecastDataLine(
    forecast: Pick<Forecast, "issue" | "forecast_basis">,
    live: boolean,
    time: DisplayedForecastTime,
): ForecastDataLine {
    if (live && forecast.issue?.weather_arrived_at) {
        return {
            kind: "weather",
            arrival: forecast.issue.weather_arrived_at,
            productionDay:
                forecast.forecast_basis?.latest_usable_production_day || null,
        };
    }
    if (time.kind === "as_issued" || time.kind === "prepared") {
        return { kind: time.kind, at: time.at };
    }
    return { kind: "none" };
}

type DayFigure = ReturnType<typeof dayFigure>;

export function summaryTotals({
    figure,
    affected,
    scenario,
    names,
    estimatedLabel,
    pastDay,
}: {
    figure: DayFigure;
    affected?: DayFigure;
    scenario?: OutageScenario | null;
    names?: ScenarioNames | null;
    estimatedLabel: string;
    pastDay?: PastDayComparison;
}): {
    totals: { label: string; value: number }[];
    labelled: boolean;
    notice: { noDaylight: boolean; partial: boolean };
} {
    const labelled = Boolean(names);
    // A past day's hours arrive after its forecast: no total rather than one that then changes.
    if (pastDay?.kind === "loading")
        return { totals: [], labelled, notice: figure };
    const compared = pastDay?.kind === "hours" ? pastDay : undefined;
    const shown = compared
        ? (compared.forecastTotal ?? undefined)
        : scenario
          ? affected?.energy
          : figure.energy;
    const rows = names
        ? [
              { label: names.with, value: shown },
              { label: names.without, value: figure.energy },
          ]
        : [{ label: estimatedLabel, value: shown }];
    return {
        totals: rows.filter(
            (item): item is { label: string; value: number } =>
                item.value != null,
        ),
        labelled,
        notice: compared
            ? { noDaylight: false, partial: compared.forecastTotal == null }
            : figure,
    };
}

export function unknownScenarioIncident(scenario: OutageScenario | null) {
    return (
        scenario?.incidents?.find((item) => item.effect === "unknown") ??
        (scenario?.status === "unknown_impact"
            ? scenario.incidents?.[0]
            : undefined)
    );
}

function projectAffectedInterval(row: Interval): Interval {
    return {
        start: row.start,
        end: row.end,
        mean_power_mw: row.affected_mean_power_mw ?? null,
        energy_mwh: row.affected_energy_mwh ?? null,
        quality_flags: row.affected_quality_flags ?? row.quality_flags,
    };
}

export function singleSeriesScenarioRows(rows: Interval[]): Interval[] {
    return rows.map(projectAffectedInterval);
}

export function singleSeriesScenarioGroups(
    groups: QuarterHourGroup[],
): QuarterHourGroup[] {
    return groups.map((group) => ({
        ...group,
        rows: group.rows.map(projectAffectedInterval),
        energy_mwh: group.affected_energy_mwh,
        affected_energy_mwh: null,
    }));
}

const QUARTER_MS = 15 * 60_000;

function intervalInstantKey(row: Pick<Interval, "start" | "end">): string {
    return `${Date.parse(row.start)}|${Date.parse(row.end)}`;
}

// `affected` is null without an outage scenario; a scenario without intervals leaves every affected value missing.
export function scenarioIntervals(
    rows: Interval[],
    affected: Interval[] | null,
): Interval[] {
    if (!affected) return rows;
    const byBounds = new Map(
        affected.map((row) => [intervalInstantKey(row), row]),
    );
    return rows.map((row) => {
        const match = byBounds.get(intervalInstantKey(row));
        return {
            ...row,
            affected_mean_power_mw: match?.mean_power_mw ?? null,
            affected_energy_mwh: match?.energy_mwh ?? null,
            affected_quality_flags: match?.quality_flags,
        };
    });
}

export type QuarterHourGroup = {
    key: string;
    start: string;
    end: string;
    rows: Interval[];
    energy_mwh: number | null;
    affected_energy_mwh: number | null;
};

function hasPositiveForecast(row: Interval): boolean {
    return (
        (typeof row.mean_power_mw === "number" && row.mean_power_mw > 0) ||
        (typeof row.energy_mwh === "number" && row.energy_mwh > 0) ||
        (typeof row.affected_mean_power_mw === "number" &&
            row.affected_mean_power_mw > 0) ||
        (typeof row.affected_energy_mwh === "number" &&
            row.affected_energy_mwh > 0)
    );
}

function plainFloatSum(values: readonly number[]): number {
    let total = 0;
    for (const value of values) total += value;
    return total;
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

function fillQuarterHourSlots(
    bucketRows: readonly Interval[],
    hourStartMs: number,
    hourEndMs: number,
): Interval[] {
    const byStart = new Map<number, Interval>();
    for (const row of bucketRows) {
        const startMs = Date.parse(row.start);
        const endMs = Date.parse(row.end);
        if (endMs - startMs === QUARTER_MS) byStart.set(startMs, row);
    }
    const filled: Interval[] = [];
    for (
        let slot = hourStartMs;
        slot + QUARTER_MS <= hourEndMs;
        slot += QUARTER_MS
    ) {
        const existing = byStart.get(slot);
        if (existing) {
            filled.push(existing);
        } else {
            filled.push({
                start: new Date(slot).toISOString(),
                end: new Date(slot + QUARTER_MS).toISOString(),
                quality_flags: ["missing_source_interval"],
            });
        }
    }
    return filled;
}

export function quarterHourGroups(
    rows: Interval[],
    day: {
        date: string;
        timezone: string;
        start?: unknown;
        end?: unknown;
    },
): QuarterHourGroup[] {
    if (rows.length === 0) return [];
    const [dayStartMs, dayEndMs] = dayBoundsMs(rows, day);
    const buckets = groupByElapsedHour(rows, {
        dayStartMs,
        dayEndMs,
        startOf: (row) => Date.parse(row.start),
        includeEmptyHours: true,
    });
    const groups: QuarterHourGroup[] = buckets.map((bucket) => {
        const start = new Date(bucket.startMs).toISOString();
        const end = new Date(bucket.endMs).toISOString();
        const normal = sumCompleteHour(
            bucket.rows,
            bucket.startMs,
            bucket.endMs,
            {
                startOf: (row) => Date.parse(row.start),
                endOf: (row) => Date.parse(row.end),
                valueOf: (row) => row.energy_mwh ?? null,
                sum: plainFloatSum,
                expectedDurationMs: QUARTER_MS,
            },
        );
        const affected = sumCompleteHour(
            bucket.rows,
            bucket.startMs,
            bucket.endMs,
            {
                startOf: (row) => Date.parse(row.start),
                endOf: (row) => Date.parse(row.end),
                valueOf: (row) => row.affected_energy_mwh ?? null,
                sum: plainFloatSum,
                expectedDurationMs: QUARTER_MS,
            },
        );
        const filled = fillQuarterHourSlots(
            bucket.rows,
            bucket.startMs,
            bucket.endMs,
        );
        return {
            key: start,
            start,
            end,
            rows: filled,
            energy_mwh: normal.complete ? normal.total : null,
            affected_energy_mwh: affected.complete ? affected.total : null,
        };
    });
    const positive = dataIntervalRange(groups, (group) =>
        group.rows.some(hasPositiveForecast),
    );
    return positive.length
        ? positive
        : dataIntervalRange(groups, (group) =>
              group.rows.some((row) => row.mean_power_mw != null),
          );
}

export function daylightIntervals<T extends { start: string; end: string }>(
    rows: T[],
    daylight: Schemas["DaylightOutput"] | undefined,
): T[] {
    const windows = daylight?.windows;
    if (!windows) return rows;
    return rows.filter((row) =>
        windows.some(
            (window) =>
                Date.parse(row.start) < Date.parse(window.end) &&
                Date.parse(row.end) > Date.parse(window.start),
        ),
    );
}

export function chartIntervals(rows: Interval[]): Interval[] {
    const positive = dataIntervalRange(
        rows,
        (row) => typeof row.mean_power_mw === "number" && row.mean_power_mw > 0,
    );
    return positive.length
        ? positive
        : dataIntervalRange(rows, (row) => row.mean_power_mw != null);
}

export type ChartScale = { top: number; values: number[]; decimals: number };

// Two or three round values, the highest at or above the tallest bar.
export function chartScale(peak: number): ChartScale {
    if (!(peak > 0)) return { top: 1, values: [], decimals: 0 };
    const third = peak / 3;
    const exponent = Math.floor(Math.log10(third));
    const factor = [1, 2, 5].find((step) => step * 10 ** exponent >= third);
    const step = (factor ?? 10) * 10 ** exponent;
    const count = Math.min(3, Math.ceil(peak / step));
    return {
        top: count * step,
        values: Array.from({ length: count }, (_, index) => (index + 1) * step),
        decimals: Math.max(0, -(factor ? exponent : exponent + 1)),
    };
}

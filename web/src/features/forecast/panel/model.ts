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
export type OtherAssumption = Schemas["OtherFigureOutput"]["assumption"];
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

/** The day with its full stops; an outage of unknown effect or an incomplete scenario over a complete forecast changes no figure. */
export const stoppedDay = ({
    result,
    outage_scenario: scenario,
}: Pick<Forecast, "result" | "outage_scenario">) => {
    if (!scenario || scenario.status === "unknown_impact") return null;
    const scenarioIncomplete =
        scenario.result.daylight?.complete === false ||
        (scenario.result.daylight == null &&
            scenario.result.complete === false);
    if (result && !dayFigure(result).partial && scenarioIncomplete) {
        return null;
    }
    return scenario;
};

/** The forecast to act on: with the full stops of the day. */
export const forecastResult = (forecast: Forecast) =>
    stoppedDay(forecast)?.result ?? forecast.result ?? null;

/** The names of the other figure in the message catalogs. */
export const OTHER_FIGURE = {
    outage_over: "ifOutageEnds",
    outage_goes_on: "ifOutageGoesOn",
    no_outage: "withoutOutage",
} as const satisfies Record<OtherAssumption, string>;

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
    label,
    other,
    pastDay,
}: {
    figure: DayFigure;
    label: string;
    other?: { figure: DayFigure; label: string } | null;
    pastDay?: PastDayComparison;
}): {
    totals: { label: string; value: number }[];
    labelled: boolean;
    notice: { noDaylight: boolean; partial: boolean };
} {
    const labelled = Boolean(other);
    // A past day's hours arrive after its forecast: no total rather than one that then changes.
    if (pastDay?.kind === "loading")
        return { totals: [], labelled, notice: figure };
    const compared = pastDay?.kind === "hours" ? pastDay : undefined;
    const shown = compared
        ? (compared.forecastTotal ?? undefined)
        : figure.energy;
    const rows = [
        { label, value: shown },
        ...(other ? [{ label: other.label, value: other.figure.energy }] : []),
    ];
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

const QUARTER_MS = 15 * 60_000;

function intervalInstantKey(row: Pick<Interval, "start" | "end">): string {
    return `${Date.parse(row.start)}|${Date.parse(row.end)}`;
}

const byBounds = (rows: Interval[]) =>
    new Map(rows.map((row) => [intervalInstantKey(row), row]));

/** The day's intervals with the forecast to act on and, where there is one, the other figure. */
export function forecastIntervals(
    forecast: Pick<Forecast, "result" | "outage_scenario" | "other_figure">,
): Interval[] {
    const rows: Interval[] = forecast.result?.intervals ?? [];
    const scenario = stoppedDay(forecast);
    const other = forecast.other_figure;
    if (!scenario && !other) return rows;
    const stopped = scenario && byBounds(scenario.result.intervals ?? []);
    const others = other && byBounds(other.result.intervals ?? []);
    return rows.map((row) => {
        const key = intervalInstantKey(row);
        const shown = stopped ? stopped.get(key) : row;
        const match = others?.get(key);
        return {
            start: row.start,
            end: row.end,
            mean_power_mw: shown?.mean_power_mw ?? null,
            energy_mwh: shown?.energy_mwh ?? null,
            quality_flags: shown?.quality_flags ?? row.quality_flags,
            ...(other && {
                other_mean_power_mw: match?.mean_power_mw ?? null,
                other_energy_mwh: match?.energy_mwh ?? null,
            }),
        };
    });
}

export type QuarterHourGroup = {
    key: string;
    start: string;
    end: string;
    rows: Interval[];
    energy_mwh: number | null;
    other_energy_mwh: number | null;
};

const hasPositiveForecast = (row: Interval | undefined): boolean =>
    (row?.mean_power_mw ?? 0) > 0 || (row?.energy_mwh ?? 0) > 0;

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
    unstopped: Interval[] = rows,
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
        const shown = sumCompleteHour(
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
        const other = sumCompleteHour(
            bucket.rows,
            bucket.startMs,
            bucket.endMs,
            {
                startOf: (row) => Date.parse(row.start),
                endOf: (row) => Date.parse(row.end),
                valueOf: (row) => row.other_energy_mwh ?? null,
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
            energy_mwh: shown.complete ? shown.total : null,
            other_energy_mwh: other.complete ? other.total : null,
        };
    });
    const lit = byBounds(unstopped);
    const positive = dataIntervalRange(groups, (group) =>
        group.rows.some((row) =>
            hasPositiveForecast(lit.get(intervalInstantKey(row))),
        ),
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

/** `unstopped` tells the hours with sun from the night also on a day a stop leaves at zero. */
export function chartIntervals(
    rows: Interval[],
    unstopped: Interval[] = rows,
): Interval[] {
    const lit = byBounds(unstopped);
    const positive = dataIntervalRange(
        rows,
        (row) => (lit.get(intervalInstantKey(row))?.mean_power_mw ?? 0) > 0,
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

export function selectedFigureQuery(
    forecast: Forecast,
    resolution: 15 | 60,
    asIssued = false,
) {
    const selection = forecast.selection;
    return {
        date: forecast.date,
        resolution_minutes: resolution,
        ...(asIssued ? { as_issued: true as const } : {}),
        ...(selection?.mode === "manual" && selection.forecast_id != null
            ? { forecast_id: selection.forecast_id }
            : selection?.mode === "best"
              ? { selection_mode: "best" as const }
              : {}),
        ...(forecast.figure_stamp
            ? { expected_stamp: forecast.figure_stamp }
            : {}),
    };
}

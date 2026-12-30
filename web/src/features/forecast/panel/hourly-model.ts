import type { Forecast } from "@/lib/api";
import { roundedEnergy } from "@/lib/format/number";
import type { DisplayUnits } from "@/ui/plant-units";
import {
    comparedQuarterHours,
    type ComparisonDayData,
    type ComparisonInterval,
} from "../comparison-figures";
import type { ForecastInterval } from "../forecast-intervals";
import {
    chartIntervals,
    dayFigure,
    daylightIntervals,
    forecastIntervals,
    quarterHourGroups,
    shownDay,
} from "./model";

type SeriesKind = "forecast" | "output";
type ComparisonKind = "kgup_forecast" | "published" | "confirmed" | "forecast";
type LineStyle = "dashed" | "solid" | "none";

export type ComparisonSeries = {
    id: string;
    kind: ComparisonKind;
    label: string;
    columnLabel: string;
    sourceTag?: string;
    lineStyle: LineStyle;
    totalMwh: number | null;
    totalDeltaMwh: number | null;
    equal: boolean;
    collapsedLabel?: string;
};

export type HourlyComparisonCell = {
    seriesId: string;
    valueMwh: number | null;
    deltaMwh: number | null;
    deltaSteps: number | null;
    actionable: boolean;
    significant: boolean;
};

export type HourlyRow = {
    key: string;
    start: string;
    end: string;
    startMs: number;
    endMs: number;
    primaryMwh: number | null;
    primaryMeanPowerMw?: number | null;
    barMwh: number | null;
    barKind: SeriesKind;
    barProvisional: boolean;
    otherMwh?: number | null;
    otherMeanPowerMw?: number | null;
    comparisons: HourlyComparisonCell[];
    closed: boolean;
    firstOpen: boolean;
    quarters?: ForecastInterval[];
    pastQuarters?: ComparisonInterval[];
    outage?: boolean;
    curtailed?: boolean;
    provisional?: boolean;
};

export type StopOverlay = {
    startIndex: number;
    endIndex: number;
    label: string;
};

type LargestOpenDiff = {
    start: string;
    startMs: number;
    deltaMwh: number;
    deltaSteps: number;
};

export type UnifiedLabels = {
    forecast: string;
    currentForecast: string;
    kgupForecast: string;
    kgup: string;
    kgupShort: string;
    output: string;
    publishedSource: string;
    confirmedSource: string;
    deadline1530: string;
    yesterday1530: string;
    sameAsKgupForecast: string;
    sameAsKgup: string;
    outageShort: string;
};

export type UnifiedDayModel = {
    mode: "live" | "past_output" | "past_forecast" | "retrospective";
    primaryKind: SeriesKind;
    primaryLabel: string;
    primaryTotalMwh: number | null;
    otherTotalMwh: number | null;
    hasTodayOutputBars: boolean;
    hasProvisionalOutput: boolean;
    hasDaylightGap: boolean;
    comparisons: ComparisonSeries[];
    activeComparisons: ComparisonSeries[];
    rows: HourlyRow[];
    firstOpenIndex: number | null;
    hasOpenHours: boolean;
    largestOpenDiff: LargestOpenDiff | null;
    stops: StopOverlay[];
    isQuarter: boolean;
    actionThresholdMwh: number | null;
};

function toDisplaySteps(mwh: number, units: DisplayUnits): number {
    const factor = 10 ** units.hourly_decimals;
    return Math.round(
        roundedEnergy(mwh, units.scale, units.hourly_decimals) * factor,
    );
}

function fromDisplaySteps(steps: number, units: DisplayUnits): number {
    const factor = 10 ** units.hourly_decimals;
    return steps / (factor * units.scale);
}

function actionThresholdForAc(
    inverterCapacityMw: number | null | undefined,
): number | null {
    if (
        inverterCapacityMw == null ||
        !Number.isFinite(inverterCapacityMw) ||
        inverterCapacityMw <= 0
    ) {
        return null;
    }
    return Math.max(0.1, Math.round(inverterCapacityMw * 50_000) / 1_000_000);
}

function meetsThreshold(
    deltaMwh: number | null,
    thresholdMwh: number | null,
): boolean {
    if (deltaMwh == null || thresholdMwh == null) return false;
    return (
        Math.round(Math.abs(deltaMwh) * 1_000_000) >=
        Math.round(thresholdMwh * 1_000_000)
    );
}

function completeStepsSum(
    values: readonly (number | null | undefined)[],
    hasGap: boolean,
    units: DisplayUnits,
): number | null {
    if (hasGap || values.length === 0) return null;
    let total = 0;
    for (const value of values) {
        if (value == null || !Number.isFinite(value)) return null;
        total += toDisplaySteps(value, units);
    }
    return total;
}

function buildStopOverlays(
    rows: readonly { startMs: number; endMs: number }[],
    outages: Forecast["day_outages"],
    labels: Pick<UnifiedLabels, "outageShort">,
): StopOverlay[] {
    if (!rows.length || !outages?.length) return [];
    const overlays: StopOverlay[] = [];
    for (const outage of outages) {
        if (outage.effect !== "plant_stopped") continue;
        const startMs = Date.parse(outage.starts_at);
        const endMs =
            outage.ends_at != null ? Date.parse(outage.ends_at) : Infinity;
        if (!Number.isFinite(startMs)) continue;
        let runStart = -1;
        for (let i = 0; i < rows.length; i++) {
            const row = rows[i]!;
            const overlaps = startMs < row.endMs && endMs > row.startMs;
            if (overlaps && runStart === -1) runStart = i;
            if (!overlaps && runStart !== -1) {
                overlays.push({
                    startIndex: runStart,
                    endIndex: i,
                    label: labels.outageShort,
                });
                runStart = -1;
            }
        }
        if (runStart !== -1) {
            overlays.push({
                startIndex: runStart,
                endIndex: rows.length,
                label: labels.outageShort,
            });
        }
    }
    return overlays;
}

function pastComparisonDayModel({
    forecast,
    day,
    intervalMinutes,
    units,
    labels,
}: {
    forecast: Forecast;
    day: ComparisonDayData;
    intervalMinutes: number;
    units: DisplayUnits;
    labels: UnifiedLabels;
}): UnifiedDayModel {
    const isQuarter =
        intervalMinutes === 15 &&
        day.hours.some(
            (item) => Date.parse(item.end) - Date.parse(item.start) === 900_000,
        );
    const grouped = isQuarter
        ? comparedQuarterHours(day, forecast.timezone)
        : day.hours.map((hour) => ({ hour, quarters: undefined }));
    const kgupEligible =
        forecast.kgup_eligible ?? units.regime !== "unlicensed";
    const confirmedMap =
        kgupEligible && forecast.reference?.kind === "confirmed"
            ? new Map(
                  forecast.reference.hours.map((item) => [
                      Date.parse(item.start),
                      item.energy_mwh ?? null,
                  ]),
              )
            : null;
    const hasPublishedPlan =
        kgupEligible &&
        !confirmedMap &&
        grouped.some(({ hour }) => hour.planned_energy_mwh != null);
    const hasKgup = Boolean(confirmedMap?.size || hasPublishedPlan);
    const hasForecast = grouped.some(
        ({ hour }) => hour.forecast_energy_mwh != null,
    );
    const threshold = actionThresholdForAc(forecast.inverter_capacity_mw);

    const seriesDefs: {
        id: string;
        kind: ComparisonKind;
        label: string;
        columnLabel: string;
        sourceTag?: string;
        lineStyle: LineStyle;
        valueOf: (hour: ComparisonInterval) => number | null;
    }[] = [];

    if (hasKgup) {
        seriesDefs.push({
            id: "kgup",
            kind: confirmedMap ? "confirmed" : "published",
            label: labels.kgup,
            columnLabel: labels.kgupShort,
            sourceTag: confirmedMap
                ? labels.confirmedSource
                : labels.publishedSource,
            lineStyle: "solid",
            valueOf: (hour) =>
                confirmedMap
                    ? (confirmedMap.get(Date.parse(hour.start)) ?? null)
                    : (hour.planned_energy_mwh ?? null),
        });
    }
    if (hasForecast) {
        seriesDefs.push({
            id: "forecast",
            kind: "forecast",
            label: labels.forecast,
            columnLabel: labels.forecast,
            lineStyle: hasKgup ? "none" : "dashed",
            valueOf: (hour) => hour.forecast_energy_mwh ?? null,
        });
    }

    const rows: HourlyRow[] = grouped.map(({ hour, quarters }) => {
        const startMs = Date.parse(hour.start);
        const endMs = Date.parse(hour.end);
        const actual = hour.actual_energy_mwh ?? null;
        const actualSteps =
            actual != null ? toDisplaySteps(actual, units) : null;
        const comparisons: HourlyComparisonCell[] = seriesDefs.map((def) => {
            const prior = def.valueOf(hour);
            const deltaSteps =
                actualSteps != null && prior != null
                    ? actualSteps - toDisplaySteps(prior, units)
                    : null;
            const deltaMwh =
                deltaSteps != null ? fromDisplaySteps(deltaSteps, units) : null;
            return {
                seriesId: def.id,
                valueMwh: prior,
                deltaMwh,
                deltaSteps,
                actionable: false,
                significant: meetsThreshold(deltaMwh, threshold),
            };
        });
        return {
            key: hour.start,
            start: hour.start,
            end: hour.end,
            startMs,
            endMs,
            primaryMwh: actual,
            barMwh: actual,
            barKind: "output",
            barProvisional: hour.provisional_production,
            comparisons,
            closed: true,
            firstOpen: false,
            pastQuarters: quarters,
            outage: hour.outage,
            curtailed: hour.curtailed,
            provisional: hour.provisional_production,
        };
    });

    const primarySteps = completeStepsSum(
        rows.map((row) => row.primaryMwh),
        false,
        units,
    );
    const comparisons: ComparisonSeries[] = seriesDefs.map((def, idx) => {
        const compSteps = completeStepsSum(
            rows.map((row) => row.comparisons[idx]?.valueMwh ?? null),
            false,
            units,
        );
        return {
            id: def.id,
            kind: def.kind,
            label: def.label,
            columnLabel: def.columnLabel,
            sourceTag: def.sourceTag,
            lineStyle: def.lineStyle,
            totalMwh:
                compSteps != null ? fromDisplaySteps(compSteps, units) : null,
            totalDeltaMwh:
                primarySteps != null && compSteps != null
                    ? fromDisplaySteps(primarySteps - compSteps, units)
                    : null,
            equal: false,
        };
    });

    return {
        mode: "past_output",
        primaryKind: "output",
        primaryLabel: labels.output,
        primaryTotalMwh:
            primarySteps != null ? fromDisplaySteps(primarySteps, units) : null,
        otherTotalMwh: null,
        hasTodayOutputBars: false,
        hasProvisionalOutput:
            day.provisional_production !== "none" ||
            rows.some((row) => row.barProvisional),
        hasDaylightGap: rows.some((row) => row.primaryMwh == null),
        comparisons,
        activeComparisons: comparisons,
        rows,
        firstOpenIndex: null,
        hasOpenHours: false,
        largestOpenDiff: null,
        stops: buildStopOverlays(rows, forecast.day_outages, labels),
        isQuarter,
        actionThresholdMwh: threshold,
    };
}

type BaseHourRow = {
    key: string;
    start: string;
    end: string;
    energy_mwh: number | null;
    mean_power_mw: number | null | undefined;
    other_energy_mwh: number | null | undefined;
    other_mean_power_mw: number | null | undefined;
    quarters: ForecastInterval[] | undefined;
};

type LiveComparisonMeta = {
    id: string;
    kind: ComparisonKind;
    label: string;
    columnLabel: string;
    sourceTag: string;
    lineStyle: LineStyle;
    collapsedLabel: string;
};

function liveComparisonMeta(
    reference: Forecast["reference"],
    isToday: boolean,
    labels: UnifiedLabels,
): LiveComparisonMeta | null {
    if (!reference) return null;
    const isKgupForecast = reference.kind === "kgup_forecast";
    const isPublished = reference.kind === "published";
    return {
        id: reference.kind,
        kind: reference.kind as ComparisonKind,
        label: isKgupForecast ? labels.kgupForecast : labels.kgup,
        columnLabel: isKgupForecast ? labels.kgupForecast : labels.kgupShort,
        sourceTag: isKgupForecast
            ? isToday
                ? labels.yesterday1530
                : labels.deadline1530
            : isPublished
              ? labels.publishedSource
              : labels.confirmedSource,
        lineStyle: isKgupForecast ? "dashed" : "solid",
        collapsedLabel: isKgupForecast
            ? labels.sameAsKgupForecast
            : labels.sameAsKgup,
    };
}

function collectBaseHours({
    forecast,
    figure,
    allRows,
    rawIntervals,
    liveReference,
}: {
    forecast: Forecast;
    figure:
        | NonNullable<Forecast["result"]>
        | NonNullable<Forecast["retrospective"]>;
    allRows: ForecastInterval[];
    rawIntervals: ForecastInterval[];
    liveReference: Forecast["reference"];
}): { baseHours: BaseHourRow[]; hasDaylightGap: boolean; isQuarter: boolean } {
    const isQuarter = figure.resolution_minutes === 15;
    const priorRows = liveReference?.hours ?? [];
    const gaps = priorRows
        .filter((row) => row.delta_mwh == null)
        .map((row) => ({
            start: row.start,
            end: new Date(Date.parse(row.start) + 3_600_000).toISOString(),
        }));
    if (liveReference) {
        gaps.push(...allRows.filter((row) => row.energy_mwh == null));
    }
    const daylightGaps = daylightIntervals(gaps, figure.daylight);
    const referenceHours = new Set(
        daylightGaps.map((row) => Date.parse(row.start)),
    );
    // A positive filing outside daylight may reveal an hour shift.
    for (const row of priorRows) {
        if ((row.energy_mwh ?? 0) > 0) {
            referenceHours.add(Date.parse(row.start));
        }
    }
    const hourGroups = isQuarter
        ? quarterHourGroups(
              allRows,
              {
                  date: forecast.date,
                  timezone: forecast.timezone,
                  start: figure.start,
                  end: figure.end,
              },
              rawIntervals,
              referenceHours,
          )
        : undefined;
    const baseHours: BaseHourRow[] = hourGroups
        ? hourGroups.map((group) => ({
              key: group.key,
              start: group.start,
              end: group.end,
              energy_mwh: group.energy_mwh,
              mean_power_mw: undefined,
              other_energy_mwh: group.other_energy_mwh,
              other_mean_power_mw: undefined,
              quarters: group.rows,
          }))
        : chartIntervals(allRows, rawIntervals, referenceHours).map((row) => ({
              key: row.start,
              start: row.start,
              end: row.end,
              energy_mwh: row.energy_mwh ?? null,
              mean_power_mw: row.mean_power_mw,
              other_energy_mwh: row.other_energy_mwh,
              other_mean_power_mw: row.other_mean_power_mw,
              quarters: undefined,
          }));
    const figureComplete =
        figure.daylight != null
            ? figure.daylight.complete === true ||
              figure.daylight.status === "polar_night"
            : figure.complete === true;
    const hasDaylightGap =
        daylightGaps.length > 0 ||
        !figureComplete ||
        baseHours.some((row) => row.energy_mwh == null);
    return { baseHours, hasDaylightGap, isQuarter };
}

function computeComparisonCell({
    compMeta,
    match,
    primaryMwh,
    closed,
    afterGate,
    threshold,
    units,
}: {
    compMeta: LiveComparisonMeta;
    match: NonNullable<Forecast["reference"]>["hours"][number] | undefined;
    primaryMwh: number | null;
    closed: boolean;
    afterGate: boolean;
    threshold: number | null;
    units: DisplayUnits;
}): {
    cell: HourlyComparisonCell;
    prior: number | null;
} {
    const prior = match?.energy_mwh ?? null;
    const deltaSteps =
        primaryMwh != null && prior != null && match?.delta_mwh != null
            ? toDisplaySteps(primaryMwh, units) - toDisplaySteps(prior, units)
            : null;
    const deltaMwh =
        deltaSteps != null ? fromDisplaySteps(deltaSteps, units) : null;
    const significant = meetsThreshold(deltaMwh, threshold);
    return {
        prior,
        cell: {
            seriesId: compMeta.id,
            valueMwh: prior,
            deltaMwh,
            deltaSteps,
            actionable: afterGate && !closed && significant,
            significant,
        },
    };
}

function buildLiveRows({
    baseHours,
    compMeta,
    priorByStart,
    actualByStart,
    daylightSet,
    isPast,
    isToday,
    hasGates,
    afterGate,
    now,
    closedThrough,
    threshold,
    units,
    hasDaylightGap,
}: {
    baseHours: readonly BaseHourRow[];
    compMeta: LiveComparisonMeta | null;
    priorByStart: Map<
        number,
        NonNullable<Forecast["reference"]>["hours"][number]
    >;
    actualByStart: Map<number, NonNullable<Forecast["actual_hours"]>[number]>;
    daylightSet: Set<number>;
    isPast: boolean;
    isToday: boolean;
    hasGates: boolean;
    afterGate: boolean;
    now: number;
    closedThrough: number;
    threshold: number | null;
    units: DisplayUnits;
    hasDaylightGap: boolean;
}) {
    let firstOpenIndex: number | null = null;
    let sawClosed = false;
    let sawOpen = false;
    let hasTodayOutputBars = false;
    let hasProvisionalOutput = false;
    let largestOpenDiff: LargestOpenDiff | null = null;
    let allEqual = Boolean(compMeta && !hasDaylightGap && baseHours.length > 0);
    let anyComparable = false;

    const rows: HourlyRow[] = baseHours.map((item, index) => {
        const startMs = Date.parse(item.start);
        const endMs = Date.parse(item.end);
        const closed = isPast || (hasGates && startMs <= closedThrough);
        if (closed) sawClosed = true;
        else sawOpen = true;
        const firstOpen =
            !isPast &&
            hasGates &&
            !closed &&
            sawClosed &&
            firstOpenIndex === null;
        if (firstOpen) firstOpenIndex = index;

        const actual =
            isToday && endMs <= now ? actualByStart.get(startMs) : undefined;
        const barKind: SeriesKind = actual != null ? "output" : "forecast";
        const barMwh = actual != null ? actual.energy_mwh : item.energy_mwh;
        const barProvisional = actual?.provisional ?? false;
        if (actual != null) hasTodayOutputBars = true;
        if (barProvisional) hasProvisionalOutput = true;

        const comparisons: HourlyComparisonCell[] = [];
        if (compMeta) {
            const { cell, prior } = computeComparisonCell({
                compMeta,
                match: priorByStart.get(startMs),
                primaryMwh: item.energy_mwh,
                closed,
                afterGate,
                threshold,
                units,
            });
            comparisons.push(cell);
            if (cell.deltaSteps == null) {
                allEqual = false;
            } else {
                const comparable =
                    daylightSet.has(startMs) ||
                    item.energy_mwh !== 0 ||
                    prior !== 0;
                if (comparable) anyComparable = true;
                if (cell.deltaSteps !== 0) {
                    allEqual = false;
                    const beats =
                        !largestOpenDiff ||
                        Math.abs(cell.deltaSteps) >
                            Math.abs(largestOpenDiff.deltaSteps);
                    if (!closed && beats) {
                        largestOpenDiff = {
                            start: item.start,
                            startMs,
                            deltaMwh: cell.deltaMwh!,
                            deltaSteps: cell.deltaSteps,
                        };
                    }
                }
            }
        }

        return {
            key: item.key,
            start: item.start,
            end: item.end,
            startMs,
            endMs,
            primaryMwh: item.energy_mwh,
            primaryMeanPowerMw: item.mean_power_mw,
            barMwh,
            barKind,
            barProvisional,
            otherMwh: item.other_energy_mwh,
            otherMeanPowerMw: item.other_mean_power_mw,
            comparisons,
            closed,
            firstOpen,
            quarters: item.quarters,
        };
    });

    const isEqualCollapsed = Boolean(compMeta && allEqual && anyComparable);
    return {
        rows,
        firstOpenIndex: sawClosed && sawOpen ? firstOpenIndex : null,
        hasOpenHours: !isPast && hasGates && sawOpen,
        hasTodayOutputBars,
        hasProvisionalOutput,
        largestOpenDiff: isEqualCollapsed ? null : largestOpenDiff,
        isEqualCollapsed,
    };
}

function summarizeLiveSeries({
    compMeta,
    rows,
    primarySteps,
    isEqualCollapsed,
    hasDaylightGap,
    units,
}: {
    compMeta: LiveComparisonMeta | null;
    rows: readonly HourlyRow[];
    primarySteps: number | null;
    isEqualCollapsed: boolean;
    hasDaylightGap: boolean;
    units: DisplayUnits;
}): ComparisonSeries[] {
    if (!compMeta) return [];
    const compSteps = completeStepsSum(
        rows.map((row) => row.comparisons[0]?.valueMwh ?? null),
        hasDaylightGap,
        units,
    );
    return [
        {
            ...compMeta,
            totalMwh:
                compSteps != null ? fromDisplaySteps(compSteps, units) : null,
            totalDeltaMwh:
                primarySteps != null && compSteps != null
                    ? fromDisplaySteps(primarySteps - compSteps, units)
                    : null,
            equal: isEqualCollapsed,
        },
    ];
}

function computeLiveTotals({
    figure,
    otherFigure,
    rows,
    hasDaylightGap,
    units,
}: {
    figure:
        | NonNullable<Forecast["result"]>
        | NonNullable<Forecast["retrospective"]>;
    otherFigure: NonNullable<Forecast["result"]> | null | undefined;
    rows: readonly HourlyRow[];
    hasDaylightGap: boolean;
    units: DisplayUnits;
}): { primarySteps: number | null; otherSteps: number | null } {
    const polarNight = figure.daylight?.status === "polar_night";
    let primarySteps: number | null = null;
    if (!polarNight) {
        if (rows.length > 0) {
            primarySteps = completeStepsSum(
                rows.map((row) => row.primaryMwh),
                hasDaylightGap,
                units,
            );
        } else if (!hasDaylightGap) {
            const summaryEnergy = dayFigure(figure).energy;
            primarySteps =
                summaryEnergy != null
                    ? toDisplaySteps(summaryEnergy, units)
                    : null;
        }
    }
    const otherComplete =
        otherFigure != null &&
        (otherFigure.daylight != null
            ? otherFigure.daylight.complete === true ||
              otherFigure.daylight.status === "polar_night"
            : otherFigure.complete === true);
    let otherSteps: number | null = null;
    if (otherComplete && otherFigure) {
        if (rows.length > 0) {
            otherSteps = completeStepsSum(
                rows.map((row) => row.otherMwh),
                false,
                units,
            );
        } else {
            const otherSummary = dayFigure(otherFigure).energy;
            otherSteps =
                otherSummary != null
                    ? toDisplaySteps(otherSummary, units)
                    : null;
        }
    }
    return { primarySteps, otherSteps };
}

export function buildUnifiedDayModel({
    forecast,
    today,
    now,
    units,
    labels,
    pastDayData,
    pastIntervalMinutes,
}: {
    forecast: Forecast;
    today: string;
    now: number;
    units: DisplayUnits;
    labels: UnifiedLabels;
    pastDayData?: ComparisonDayData | null;
    pastIntervalMinutes?: number;
}): UnifiedDayModel | null {
    const isPast = forecast.date < today;
    const isToday = forecast.date === today;

    // Past automatic day with output readings: output bars + official/confirmed KGÜP + Tahmin.
    if (
        isPast &&
        pastDayData?.hours.some((hour) => hour.actual_energy_mwh != null)
    ) {
        return pastComparisonDayModel({
            forecast,
            day: pastDayData,
            intervalMinutes: pastIntervalMinutes ?? 60,
            units,
            labels,
        });
    }

    const day = shownDay(forecast);
    if (day.kind === "none") return null;

    const figure = day.kind === "issued" ? day.result : day.value;
    const rawIntervals: ForecastInterval[] = figure.intervals ?? [];
    const allRows =
        day.kind === "issued" ? forecastIntervals(forecast) : rawIntervals;
    const kgupEligible =
        forecast.kgup_eligible ?? units.regime !== "unlicensed";
    const gates = !isPast && kgupEligible ? forecast.plan_deadlines : null;
    const afterGate = Boolean(gates && now >= Date.parse(gates.plan));
    const liveReference =
        afterGate &&
        forecast.provisional_record_days == null &&
        day.kind === "issued"
            ? forecast.reference
            : null;

    const { baseHours, hasDaylightGap, isQuarter } = collectBaseHours({
        forecast,
        figure,
        allRows,
        rawIntervals,
        liveReference,
    });
    const priorByStart = new Map(
        (liveReference?.hours ?? []).map((row) => [Date.parse(row.start), row]),
    );
    const actualByStart = new Map(
        (isToday ? (forecast.actual_hours ?? []) : []).map((row) => [
            Date.parse(row.start),
            row,
        ]),
    );
    const threshold = actionThresholdForAc(forecast.inverter_capacity_mw);
    const compMeta = liveComparisonMeta(liveReference, isToday, labels);
    const daylightSet = new Set(
        daylightIntervals(baseHours, figure.daylight).map((row) =>
            Date.parse(row.start),
        ),
    );
    const built = buildLiveRows({
        baseHours,
        compMeta,
        priorByStart,
        actualByStart,
        daylightSet,
        isPast,
        isToday,
        hasGates: Boolean(gates),
        afterGate,
        now,
        closedThrough: gates ? now + gates.revision_minutes * 60_000 : Infinity,
        threshold,
        units,
        hasDaylightGap,
    });

    const { primarySteps, otherSteps } = computeLiveTotals({
        figure,
        otherFigure: forecast.other_figure?.result,
        rows: built.rows,
        hasDaylightGap,
        units,
    });
    const comparisons = summarizeLiveSeries({
        compMeta,
        rows: built.rows,
        primarySteps,
        isEqualCollapsed: built.isEqualCollapsed,
        hasDaylightGap,
        units,
    });
    const mode =
        day.kind === "retrospective"
            ? "retrospective"
            : isPast
              ? "past_forecast"
              : "live";

    return {
        mode,
        primaryKind: "forecast",
        primaryLabel: comparisons.length
            ? labels.currentForecast
            : labels.forecast,
        primaryTotalMwh:
            primarySteps != null ? fromDisplaySteps(primarySteps, units) : null,
        otherTotalMwh:
            otherSteps != null ? fromDisplaySteps(otherSteps, units) : null,
        hasTodayOutputBars: built.hasTodayOutputBars,
        hasProvisionalOutput: built.hasProvisionalOutput,
        hasDaylightGap,
        comparisons,
        activeComparisons: comparisons.filter((item) => !item.equal),
        rows: built.rows,
        firstOpenIndex: built.firstOpenIndex,
        hasOpenHours: built.hasOpenHours,
        largestOpenDiff: built.largestOpenDiff,
        stops: buildStopOverlays(built.rows, forecast.day_outages, labels),
        isQuarter,
        actionThresholdMwh: threshold,
    };
}

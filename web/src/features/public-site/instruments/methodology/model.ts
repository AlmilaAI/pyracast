export type ScenarioId = "fog" | "clear" | "outage";

type TimelinePhase = "pre-cutoff" | "gate-lock" | "delivery";

// 14 daylight hourly intervals: 06:00–07:00 (index 0) through 19:00–20:00 (index 13).
// The remaining 10 night hours (20:00–06:00) have 0.0 MW solar output.
export const DAYLIGHT_START_HOURS = [
    6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19,
] as const;

const TOTAL_DAY_HOURS = 24;
const CAPACITY_TENTHS = 100; // 10.0 MW AC illustrative plant

export const GATE_LOCK_STEP = 2;
const DELIVERY_START_STEP = 3; // D 07:00 (first completed daylight hour 06:00–07:00)
export const NOON_STEP = 8; // D 12:00 (6 completed daylight hours 06:00–12:00)
export const MAX_STEP = DELIVERY_START_STEP + DAYLIGHT_START_HOURS.length - 1; // 16 -> D 20:00

type TimelineStep = {
    step: number;
    shortLabel: string;
    fullLabel: string;
    phase: TimelinePhase;
    runLabel: string;
    completedCount: number; // 0..14 completed daylight hours
};

const TIMELINE_STEPS: readonly TimelineStep[] = [
    {
        step: 0,
        shortLabel: "D-1 09:00",
        fullLabel: "D-1 09:00 · Overnight 18Z (D-2) published run",
        phase: "pre-cutoff",
        runLabel: "18Z (D-2) run",
        completedCount: 0,
    },
    {
        step: 1,
        shortLabel: "D-1 11:00",
        fullLabel: "D-1 11:00 · Early 00Z (D-1) published update",
        phase: "pre-cutoff",
        runLabel: "Early 00Z (D-1) run",
        completedCount: 0,
    },
    {
        step: 2,
        shortLabel: "Gate Lock",
        fullLabel: "D-1 12:00 CET / 15:30 TR · Pre-gate 00Z snapshot locked",
        phase: "gate-lock",
        runLabel: "00Z pre-gate locked",
        completedCount: 0,
    },
    ...DAYLIGHT_START_HOURS.map((startHour, index) => {
        const endHour = startHour + 1;
        const hh = String(endHour).padStart(2, "0");
        const count = index + 1;
        return {
            step: DELIVERY_START_STEP + index,
            shortLabel: `D ${hh}:00`,
            fullLabel: `Delivery day D ${hh}:00 · 06:00–${hh}:00 metered (${count} h)`,
            phase: "delivery" as const,
            runLabel: "00Z pre-gate locked",
            completedCount: count,
        };
    }),
];

export const QUICK_JUMP_CHIPS = [
    { step: 0, label: "D-1 09:00" },
    { step: GATE_LOCK_STEP, label: "Gate Lock" },
    { step: NOON_STEP, label: "D 12:00" },
    { step: MAX_STEP, label: "D 20:00" },
] as const;

// Compact 520x270 viewBox keeps SVG labels legible even on 390px viewports.
export const SVG_W = 520;
export const SVG_H = 270;
export const PLOT_LEFT = 58;
export const PLOT_RIGHT = 502;
export const PLOT_TOP = 36;
export const PLOT_BOTTOM = 230;
const PLOT_W = PLOT_RIGHT - PLOT_LEFT;
export const PLOT_H = PLOT_BOTTOM - PLOT_TOP;

// X maps edge index 0..14 -> clock 06:00..20:00 cleanly.
// Interval i (e.g. 0 = 06:00–07:00) completes at edge i + 1 (07:00).
export function edgeToX(edgeIndex: number): number {
    return PLOT_LEFT + (edgeIndex / DAYLIGHT_START_HOURS.length) * PLOT_W;
}

export function tenthsToY(tenths: number): number {
    return PLOT_BOTTOM - (tenths / CAPACITY_TENTHS) * PLOT_H;
}

function buildLinePath(series: readonly number[]): string {
    const start = `M${edgeToX(0).toFixed(1)} ${tenthsToY(0).toFixed(1)}`;
    const segments = series.map((tenths, index) => {
        const x = edgeToX(index + 1).toFixed(1);
        const y = tenthsToY(tenths).toFixed(1);
        return `L${x} ${y}`;
    });
    return `${start} ${segments.join(" ")}`;
}

function buildAreaPath(series: readonly number[]): string {
    const line = buildLinePath(series);
    const lastX = edgeToX(series.length).toFixed(1);
    const firstX = edgeToX(0).toFixed(1);
    const baseY = PLOT_BOTTOM.toFixed(1);
    return `${line} L${lastX} ${baseY} L${firstX} ${baseY} Z`;
}

type ScenarioPaths = {
    run18z: string;
    run00zEarly: string;
    runLocked: string;
    actual: string;
    actualArea: string;
    baseline: string;
};

export type ScenarioSpec = {
    id: ScenarioId;
    label: string;
    summary: string;
    run18z: readonly number[];
    run00zEarly: readonly number[];
    runLocked: readonly number[];
    actual: readonly number[];
    baseline: readonly number[];
    curtailedIndices: readonly number[];
    paths: ScenarioPaths;
};

function defineScenario(spec: Omit<ScenarioSpec, "paths">): ScenarioSpec {
    return {
        ...spec,
        paths: {
            run18z: buildLinePath(spec.run18z),
            run00zEarly: buildLinePath(spec.run00zEarly),
            runLocked: buildLinePath(spec.runLocked),
            actual: buildLinePath(spec.actual),
            actualArea: buildAreaPath(spec.actual),
            baseline: buildLinePath(spec.baseline),
        },
    };
}

export const SCENARIOS: Record<ScenarioId, ScenarioSpec> = {
    fog: defineScenario({
        id: "fog",
        label: "Sudden-fog day",
        summary:
            "Unexpected valley fog suppresses output from 07:00 to 12:00. The cutoff-locked forecast keeps its pre-gate curve and absorbs the miss openly instead of rewriting history.",
        run18z: [4, 21, 44, 66, 82, 92, 96, 94, 86, 74, 58, 38, 19, 5],
        run00zEarly: [4, 20, 41, 63, 79, 90, 95, 93, 85, 73, 57, 37, 18, 5],
        runLocked: [4, 19, 39, 60, 77, 89, 94, 92, 84, 72, 56, 36, 18, 5],
        actual: [2, 6, 11, 18, 34, 62, 88, 91, 83, 71, 55, 35, 17, 5],
        baseline: [5, 24, 48, 70, 86, 95, 98, 96, 88, 76, 60, 40, 20, 6],
        curtailedIndices: [],
    }),
    clear: defineScenario({
        id: "clear",
        label: "Clear day",
        summary:
            "High pressure holds across the site. Published pre-cutoff weather runs converge before gate closure and metered generation tracks the frozen curve closely across all 14 daylight hours.",
        run18z: [5, 22, 46, 68, 84, 94, 98, 96, 88, 75, 59, 39, 19, 5],
        run00zEarly: [5, 23, 47, 69, 85, 95, 98, 96, 88, 76, 60, 40, 20, 6],
        runLocked: [5, 24, 48, 70, 86, 95, 98, 96, 88, 76, 60, 40, 20, 6],
        actual: [5, 23, 47, 71, 87, 96, 97, 95, 87, 75, 59, 39, 19, 6],
        baseline: [5, 23, 46, 67, 81, 74, 62, 58, 66, 61, 48, 32, 16, 5],
        curtailedIndices: [],
    }),
    outage: defineScenario({
        id: "outage",
        label: "Outage / curtailed day",
        summary:
            "Meter readings during 11:00–14:00 (3 hours) are marked curtailed at 4.0 MW. Removing curtailed meter hours from weather scoring isolates true weather error from non-weather curtailment.",
        run18z: [5, 22, 44, 65, 81, 91, 95, 93, 85, 73, 57, 37, 18, 5],
        run00zEarly: [5, 23, 45, 67, 83, 93, 96, 94, 86, 74, 58, 38, 19, 5],
        runLocked: [5, 23, 46, 68, 84, 94, 97, 95, 87, 75, 59, 39, 19, 5],
        actual: [5, 22, 44, 66, 82, 40, 40, 40, 85, 73, 57, 37, 18, 5],
        baseline: [5, 24, 48, 70, 86, 95, 98, 96, 88, 76, 60, 40, 20, 6],
        // Intervals 11:00–12:00 (5), 12:00–13:00 (6), 13:00–14:00 (7) -> 11:00–14:00
        curtailedIndices: [5, 6, 7],
    }),
};

export const SCENARIO_LIST: readonly ScenarioSpec[] = [
    SCENARIOS.fog,
    SCENARIOS.clear,
    SCENARIOS.outage,
];

export type ScrubberEvaluation = {
    timeline: TimelineStep;
    isLocked: boolean;
    forecastPath: string;
    forecastSeries: readonly number[];
    completedCount: number;
    scoredHourCount: number;
    excludedOutageCount: number;
    scoredAbsErrorTenths: number;
    scoredActualTenths: number;
    daylightMaeMw: number | null;
    errorSharePct: number | null;
    baselineAbsErrorTenths: number;
    baselineMaeMw: number | null;
    baselineErrorSharePct: number | null;
    outageShortfallTenths: number;
    rawUnseparatedAbsErrorTenths: number;
    rawUnseparatedActualTenths: number;
    rawUnseparatedSharePct: number | null;
    padded24hMaeMw: number | null;
    padded24hAccuracyPct: number | null;
    revealWidth: number;
    cursorX: number;
    cursorY: number;
};

function activeForecastForStep(
    scenario: ScenarioSpec,
    step: number,
): { path: string; series: readonly number[] } {
    if (step <= 0)
        return { path: scenario.paths.run18z, series: scenario.run18z };
    if (step === 1)
        return {
            path: scenario.paths.run00zEarly,
            series: scenario.run00zEarly,
        };
    return { path: scenario.paths.runLocked, series: scenario.runLocked };
}

export function evaluateScrubber(
    scenarioId: ScenarioId,
    rawStep: number,
): ScrubberEvaluation {
    const step = Math.max(0, Math.min(MAX_STEP, Math.round(rawStep)));
    const scenario = SCENARIOS[scenarioId];
    const timeline = TIMELINE_STEPS[step]!;
    const isLocked = step >= GATE_LOCK_STEP;
    const { path: forecastPath, series: forecastSeries } =
        activeForecastForStep(scenario, step);

    const curtailedSet = new Set(scenario.curtailedIndices);
    const completedCount = timeline.completedCount;

    let scoredHourCount = 0;
    let excludedOutageCount = 0;
    let scoredAbsErrorTenths = 0;
    let scoredActualTenths = 0;
    let baselineAbsErrorTenths = 0;
    let outageShortfallTenths = 0;
    let rawUnseparatedAbsErrorTenths = 0;
    let rawUnseparatedActualTenths = 0;

    for (let idx = 0; idx < completedCount; idx++) {
        const f = scenario.runLocked[idx]!;
        const a = scenario.actual[idx]!;
        const b = scenario.baseline[idx]!;
        const diff = Math.abs(f - a);
        rawUnseparatedAbsErrorTenths += diff;
        rawUnseparatedActualTenths += a;

        if (curtailedSet.has(idx)) {
            excludedOutageCount += 1;
            outageShortfallTenths += diff;
        } else {
            scoredHourCount += 1;
            scoredAbsErrorTenths += diff;
            scoredActualTenths += a;
            baselineAbsErrorTenths += Math.abs(b - a);
        }
    }

    const daylightMaeMw =
        scoredHourCount > 0
            ? scoredAbsErrorTenths / 10 / scoredHourCount
            : null;
    const errorSharePct =
        scoredActualTenths > 0
            ? (scoredAbsErrorTenths / scoredActualTenths) * 100
            : null;
    const baselineMaeMw =
        scoredHourCount > 0
            ? baselineAbsErrorTenths / 10 / scoredHourCount
            : null;
    const baselineErrorSharePct =
        scoredActualTenths > 0
            ? (baselineAbsErrorTenths / scoredActualTenths) * 100
            : null;
    const rawUnseparatedSharePct =
        rawUnseparatedActualTenths > 0
            ? (rawUnseparatedAbsErrorTenths / rawUnseparatedActualTenths) * 100
            : null;

    const fullDayRevealed = completedCount === DAYLIGHT_START_HOURS.length;
    const padded24hMaeMw = fullDayRevealed
        ? scoredAbsErrorTenths / 10 / TOTAL_DAY_HOURS
        : null;
    const padded24hAccuracyPct =
        padded24hMaeMw !== null
            ? (1 - padded24hMaeMw / (CAPACITY_TENTHS / 10)) * 100
            : null;

    // Exact zero-lookahead clip boundary: stops dead at the completed delivery hour.
    const cursorX = completedCount > 0 ? edgeToX(completedCount) : PLOT_LEFT;
    const cursorY =
        completedCount > 0
            ? tenthsToY(scenario.actual[completedCount - 1]!)
            : PLOT_BOTTOM;
    const revealWidth = completedCount > 0 ? cursorX - PLOT_LEFT : 0;

    return {
        timeline,
        isLocked,
        forecastPath,
        forecastSeries,
        completedCount,
        scoredHourCount,
        excludedOutageCount,
        scoredAbsErrorTenths,
        scoredActualTenths,
        daylightMaeMw,
        errorSharePct,
        baselineAbsErrorTenths,
        baselineMaeMw,
        baselineErrorSharePct,
        outageShortfallTenths,
        rawUnseparatedAbsErrorTenths,
        rawUnseparatedActualTenths,
        rawUnseparatedSharePct,
        padded24hMaeMw,
        padded24hAccuracyPct,
        revealWidth,
        cursorX,
        cursorY,
    };
}

export function formatMwhTenths(tenths: number): string {
    const abs = Math.abs(Math.trunc(tenths));
    const whole = Math.floor(abs / 10);
    const frac = abs % 10;
    return `${tenths < 0 ? "−" : ""}${whole}.${frac} MWh`;
}

export function formatMw(value: number): string {
    return `${value.toFixed(2)} MW`;
}

export function formatPct(value: number): string {
    return `${value.toFixed(1)}%`;
}

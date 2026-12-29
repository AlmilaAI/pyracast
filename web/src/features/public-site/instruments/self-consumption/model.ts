const HOURS = [
    0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20,
    21, 22, 23,
] as const;

// Synthetic clear-sky gross AC solar profile (kW average per 1-hour interval, 600 kW AC peak).
// Multiples of 5 so the synthetic 0.8x cloud stress curve stays exact in integer kW.
export const BASE_SOLAR_KW: readonly number[] = [
    0, 0, 0, 0, 0, 0, 40, 110, 200, 300, 420, 500, 550, 600, 540, 490, 380, 250,
    120, 30, 0, 0, 0, 0,
];

const CLOUD_STRESS_FACTOR = 0.8;
export const BASELOAD_MIN = 0;
export const BASELOAD_MAX = 600;
export const BASELOAD_STEP = 25;
export const LOAD_MIN = 50;
export const LOAD_MAX = 400;
export const LOAD_STEP = 25;
const DURATION_MIN = 1;
const DURATION_MAX = 6;
export const DURATION_OPTIONS = [1, 2, 3, 4, 5, 6] as const;

export type SelfConsumptionInput = {
    baseloadKw: number;
    loadKw: number;
    durationHours: number;
    startHour: number;
    cloudStress: boolean;
};

export const DEFAULT_STATE: SelfConsumptionInput = {
    baseloadKw: 300,
    loadKw: 200,
    durationHours: 3,
    startHour: 8,
    cloudStress: false,
};

export const WORKED_EXAMPLE_STATE: SelfConsumptionInput = {
    baseloadKw: 300,
    loadKw: 200,
    durationHours: 2,
    startHour: 8,
    cloudStress: false,
};

export type HourEnergyBalance = {
    hour: number;
    clearSolarKw: number | null;
    solarKw: number | null;
    baseloadKw: number;
    loadKw: number;
    totalDemandKw: number;
    gridImportKwh: number | null;
    selfConsumptionKwh: number | null;
    surplusKwh: number | null;
    incrementalGridKwh: number | null;
    incrementalSolarKwh: number | null;
};

type ScheduleMetrics = {
    hours: readonly HourEnergyBalance[];
    missingHours: readonly number[];
    loadWindowMissing: boolean;
    loadWorkKwh: number;
    totalSolarKwh: number | null;
    totalDemandKwh: number;
    totalGridKwh: number | null;
    totalSelfKwh: number | null;
    totalSurplusKwh: number | null;
    incrementalGridKwh: number | null;
    incrementalSolarKwh: number | null;
    loadSolarShareText: string;
    solarHeadroomKwh: number | null;
};

type OptimalSchedule = {
    bestStartHour: number;
    tiedStartHours: readonly number[];
    incrementalGridKwh: number;
    incrementalSolarKwh: number;
    totalGridKwh: number | null;
    totalSelfKwh: number | null;
    solarHeadroomKwh: number;
};

export type SelfConsumptionEvaluation = {
    input: SelfConsumptionInput;
    maxStartHour: number;
    current: ScheduleMetrics;
    optimal: OptimalSchedule | null;
    avoidableGridKwh: number | null;
    isOptimal: boolean;
    allStartsEqual: boolean;
};

const EPS = 1e-9;

function roundValue(value: number): number {
    const rounded = Math.round(value * 100) / 100;
    return Object.is(rounded, -0) ? 0 : rounded;
}

function finiteOr(value: number, fallback: number): number {
    return Number.isFinite(value) ? value : fallback;
}

function maxStartForDuration(durationHours: number): number {
    const d = Math.min(
        DURATION_MAX,
        Math.max(DURATION_MIN, Math.round(durationHours)),
    );
    return 24 - d;
}

export function clampState(input: SelfConsumptionInput): SelfConsumptionInput {
    const durationHours = Math.min(
        DURATION_MAX,
        Math.max(
            DURATION_MIN,
            Math.round(
                finiteOr(input.durationHours, DEFAULT_STATE.durationHours),
            ),
        ),
    );
    const maxStart = 24 - durationHours;
    const startHour = Math.min(
        maxStart,
        Math.max(
            0,
            Math.round(finiteOr(input.startHour, DEFAULT_STATE.startHour)),
        ),
    );
    const baseloadKw = Math.min(
        BASELOAD_MAX,
        Math.max(
            BASELOAD_MIN,
            roundValue(finiteOr(input.baseloadKw, DEFAULT_STATE.baseloadKw)),
        ),
    );
    const loadKw = Math.min(
        LOAD_MAX,
        Math.max(0, roundValue(finiteOr(input.loadKw, DEFAULT_STATE.loadKw))),
    );
    return {
        baseloadKw,
        loadKw,
        durationHours,
        startHour,
        cloudStress: Boolean(input.cloudStress),
    };
}

function resolveSolarProfile(
    customSolarKw?: readonly (number | null)[],
): readonly (number | null)[] {
    if (!customSolarKw) return BASE_SOLAR_KW;
    return HOURS.map((hour) => {
        const value = customSolarKw[hour];
        if (value === null || value === undefined || !Number.isFinite(value)) {
            return null;
        }
        return Math.max(0, roundValue(value));
    });
}

export function formatSolarShareTr(
    incrementalSolarKwh: number | null,
    incrementalGridKwh: number | null,
    loadWorkKwh: number,
): string {
    if (
        incrementalSolarKwh === null ||
        incrementalGridKwh === null ||
        loadWorkKwh <= EPS
    ) {
        return "—";
    }
    if (incrementalGridKwh <= EPS) return "%100";
    if (incrementalSolarKwh <= EPS) return "%0";
    const pct = (incrementalSolarKwh / loadWorkKwh) * 100;
    if (pct > 99) return ">%99";
    if (pct < 1) return "<%1";
    return `%${Math.round(pct)}`;
}

function evaluateSchedule(
    rawInput: SelfConsumptionInput,
    customSolarKw?: readonly (number | null)[],
): ScheduleMetrics {
    const input = clampState(rawInput);
    const baseProfile = resolveSolarProfile(customSolarKw);
    const factor = input.cloudStress ? CLOUD_STRESS_FACTOR : 1;
    const endHour = input.startHour + input.durationHours;

    const hours: HourEnergyBalance[] = [];
    const missingHours: number[] = [];
    let loadWindowMissing = false;

    let totalSolar = 0;
    let totalDemand = 0;
    let totalGrid = 0;
    let totalSelf = 0;
    let totalSurplus = 0;
    let incrementalGrid = 0;
    let incrementalSolar = 0;
    let solarHeadroom = 0;

    for (const hour of HOURS) {
        const clearSolarKw = baseProfile[hour] ?? null;
        const inWindow = hour >= input.startHour && hour < endHour;
        const loadKw = inWindow ? input.loadKw : 0;
        const totalDemandKw = roundValue(input.baseloadKw + loadKw);
        totalDemand += totalDemandKw;

        if (clearSolarKw === null) {
            missingHours.push(hour);
            if (inWindow) loadWindowMissing = true;
            hours.push({
                hour,
                clearSolarKw: null,
                solarKw: null,
                baseloadKw: input.baseloadKw,
                loadKw,
                totalDemandKw,
                gridImportKwh: null,
                selfConsumptionKwh: null,
                surplusKwh: null,
                incrementalGridKwh: null,
                incrementalSolarKwh: null,
            });
            continue;
        }

        const solarKw = roundValue(clearSolarKw * factor);
        const gridImportKwh = roundValue(Math.max(0, totalDemandKw - solarKw));
        const selfConsumptionKwh = roundValue(Math.min(solarKw, totalDemandKw));
        const surplusKwh = roundValue(Math.max(0, solarKw - totalDemandKw));
        const baseGridKwh = Math.max(0, input.baseloadKw - solarKw);
        const incGrid = roundValue(gridImportKwh - baseGridKwh);
        const incSolar = roundValue(loadKw - incGrid);

        totalSolar += solarKw;
        totalGrid += gridImportKwh;
        totalSelf += selfConsumptionKwh;
        totalSurplus += surplusKwh;

        if (inWindow) {
            incrementalGrid += incGrid;
            incrementalSolar += incSolar;
            solarHeadroom += surplusKwh;
        }

        hours.push({
            hour,
            clearSolarKw,
            solarKw,
            baseloadKw: input.baseloadKw,
            loadKw,
            totalDemandKw,
            gridImportKwh,
            selfConsumptionKwh,
            surplusKwh,
            incrementalGridKwh: incGrid,
            incrementalSolarKwh: incSolar,
        });
    }

    const complete = missingHours.length === 0;
    const loadWorkKwh = roundValue(input.loadKw * input.durationHours);
    const incGridOut = loadWindowMissing ? null : roundValue(incrementalGrid);
    const incSolarOut = loadWindowMissing ? null : roundValue(incrementalSolar);
    const loadSolarShareText = formatSolarShareTr(
        incSolarOut,
        incGridOut,
        loadWorkKwh,
    );

    return {
        hours,
        missingHours,
        loadWindowMissing,
        loadWorkKwh,
        totalSolarKwh: complete ? roundValue(totalSolar) : null,
        totalDemandKwh: roundValue(totalDemand),
        totalGridKwh: complete ? roundValue(totalGrid) : null,
        totalSelfKwh: complete ? roundValue(totalSelf) : null,
        totalSurplusKwh: complete ? roundValue(totalSurplus) : null,
        incrementalGridKwh: incGridOut,
        incrementalSolarKwh: incSolarOut,
        loadSolarShareText,
        solarHeadroomKwh: loadWindowMissing ? null : roundValue(solarHeadroom),
    };
}

export function evaluateSelfConsumption(
    rawInput: SelfConsumptionInput,
    customSolarKw?: readonly (number | null)[],
): SelfConsumptionEvaluation {
    const input = clampState(rawInput);
    const maxStartHour = maxStartForDuration(input.durationHours);
    const current = evaluateSchedule(input, customSolarKw);

    // A full-day global optimum is only well-defined when every hour of the day is known.
    if (current.missingHours.length > 0) {
        return {
            input,
            maxStartHour,
            current,
            optimal: null,
            avoidableGridKwh: null,
            isOptimal: false,
            allStartsEqual: false,
        };
    }

    let minIncGrid = Number.POSITIVE_INFINITY;
    const candidates: {
        startHour: number;
        metrics: ScheduleMetrics;
    }[] = [];

    for (let startHour = 0; startHour <= maxStartHour; startHour++) {
        const metrics =
            startHour === input.startHour
                ? current
                : evaluateSchedule({ ...input, startHour }, customSolarKw);
        candidates.push({ startHour, metrics });
        if (metrics.incrementalGridKwh! < minIncGrid - EPS) {
            minIncGrid = metrics.incrementalGridKwh!;
        }
    }

    const tied = candidates.filter(
        (c) => Math.abs(c.metrics.incrementalGridKwh! - minIncGrid) <= EPS,
    );
    // Break ties by highest remaining solar production after covering B_t + L_t,
    // then earliest start hour.
    let chosen = tied[0]!;
    for (const candidate of tied.slice(1)) {
        const candidateHeadroom = candidate.metrics.solarHeadroomKwh ?? -1;
        const chosenHeadroom = chosen.metrics.solarHeadroomKwh ?? -1;
        if (candidateHeadroom > chosenHeadroom + EPS) {
            chosen = candidate;
        }
    }

    const optimal: OptimalSchedule = {
        bestStartHour: chosen.startHour,
        tiedStartHours: tied.map((c) => c.startHour),
        incrementalGridKwh: chosen.metrics.incrementalGridKwh!,
        incrementalSolarKwh: chosen.metrics.incrementalSolarKwh!,
        totalGridKwh: chosen.metrics.totalGridKwh,
        totalSelfKwh: chosen.metrics.totalSelfKwh,
        solarHeadroomKwh: chosen.metrics.solarHeadroomKwh ?? 0,
    };

    const allStartsEqual = tied.length === maxStartHour + 1;
    const avoidableGridKwh = roundValue(
        Math.max(0, current.incrementalGridKwh! - optimal.incrementalGridKwh),
    );
    const isOptimal = avoidableGridKwh <= EPS;

    return {
        input,
        maxStartHour,
        current,
        optimal,
        avoidableGridKwh,
        isOptimal,
        allStartsEqual,
    };
}

export function formatHour(hour: number): string {
    return `${String(hour).padStart(2, "0")}:00`;
}

export function formatWindow(startHour: number, durationHours: number): string {
    return `${formatHour(startHour)}–${formatHour(startHour + durationHours)}`;
}

const wholeNumberTrFormat = new Intl.NumberFormat("tr-TR", {
    useGrouping: true,
    maximumFractionDigits: 0,
});

function isAsciiDigits(value: string): boolean {
    if (value.length === 0) return false;
    for (let i = 0; i < value.length; i++) {
        const code = value.charCodeAt(i);
        if (code < 48 || code > 57) return false;
    }
    return true;
}

function stripTrailingZeros(fraction: string): string {
    let end = fraction.length;
    while (end > 0 && fraction[end - 1] === "0") {
        end -= 1;
    }
    return fraction.slice(0, end);
}

export function formatNumberTr(value: number | null, maxDecimals = 1): string {
    if (value === null || !Number.isFinite(value)) return "—";
    const factor = 10 ** maxDecimals;
    const rounded = Math.round(value * factor) / factor;
    const isNegative = rounded < 0;
    const abs = Math.abs(rounded);
    const fixed = abs.toFixed(maxDecimals);
    const [rawInt, rawDec = ""] = fixed.split(".");
    const intPart = isAsciiDigits(rawInt!)
        ? wholeNumberTrFormat.format(BigInt(rawInt!))
        : rawInt!;
    const trimmedDec = stripTrailingZeros(rawDec);
    const prefix = isNegative ? "−" : "";
    return trimmedDec
        ? `${prefix}${intPart},${trimmedDec}`
        : `${prefix}${intPart}`;
}

export function formatKwhTr(value: number | null): string {
    if (value === null || !Number.isFinite(value)) return "—";
    return `${formatNumberTr(value)} kWh`;
}

export function formatKwTr(value: number | null): string {
    if (value === null || !Number.isFinite(value)) return "—";
    return `${formatNumberTr(value)} kW`;
}

export function formatTiedStartsTr(starts: readonly number[]): string {
    if (starts.length <= 1) return "";
    if (starts.length === 2) {
        return `${formatHour(starts[0]!)} ve ${formatHour(starts[1]!)} başlangıçları`;
    }
    const ranges: string[] = [];
    let runStart = starts[0]!;
    let prev = starts[0]!;
    for (let i = 1; i < starts.length; i++) {
        const cur = starts[i]!;
        if (cur === prev + 1) {
            prev = cur;
        } else {
            ranges.push(
                runStart === prev
                    ? formatHour(runStart)
                    : `${formatHour(runStart)}–${formatHour(prev)}`,
            );
            runStart = cur;
            prev = cur;
        }
    }
    ranges.push(
        runStart === prev
            ? formatHour(runStart)
            : `${formatHour(runStart)}–${formatHour(prev)}`,
    );
    return `${starts.length} farklı başlangıç (${ranges.join(", ")})`;
}

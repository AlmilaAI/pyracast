import {
    dotUnclearText,
    readNumber,
} from "@/features/public-site/number-input";

const HOURS = [
    0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20,
    21, 22, 23,
] as const;

// Synthetic clear-sky gross AC solar profile (kW average per 1-hour interval, 600 kW AC peak).
export const BASE_SOLAR_PEAK_KW = 600;
export const BASE_SOLAR_KW: readonly number[] = [
    0, 0, 0, 0, 0, 0, 40, 110, 200, 300, 420, 500, 550, 600, 540, 490, 380, 250,
    120, 30, 0, 0, 0, 0,
];

const LOAD_MAX_KW = 100_000;
const SITE_KW_MAX = 1_000_000;
const DURATION_MIN = 1;
const DURATION_MAX = 12;

export type SelfConsumptionInput = {
    solarPeakKw: number;
    baseloadKw: number;
    loadKw: number;
    durationHours: number;
    startHour: number;
};

export const DEFAULT_STATE: SelfConsumptionInput = {
    solarPeakKw: BASE_SOLAR_PEAK_KW,
    baseloadKw: 300,
    loadKw: 200,
    durationHours: 3,
    startHour: 8,
};

export type HourEnergyBalance = {
    hour: number;
    solarKw: number;
    baseloadKw: number;
    loadKw: number;
    totalDemandKw: number;
    gridImportKwh: number;
    selfConsumptionKwh: number;
    surplusKwh: number;
    incrementalGridKwh: number;
    incrementalSolarKwh: number;
};

type ScheduleMetrics = {
    hours: readonly HourEnergyBalance[];
    loadWorkKwh: number;
    totalSolarKwh: number;
    totalDemandKwh: number;
    totalGridKwh: number;
    totalSelfKwh: number;
    totalSurplusKwh: number;
    incrementalGridKwh: number;
    incrementalSolarKwh: number;
    solarHeadroomKwh: number;
};

type OptimalSchedule = {
    bestStartHour: number;
    tiedStartHours: readonly number[];
    loadWorkKwh: number;
    incrementalGridKwh: number;
    incrementalSolarKwh: number;
    hours: readonly HourEnergyBalance[];
};

type AllStartsEqualReason = "no-solar" | "solar-below-baseload";

export type SelfConsumptionEvaluation = {
    input: SelfConsumptionInput;
    maxStartHour: number;
    current: ScheduleMetrics;
    optimal: OptimalSchedule;
    avoidableGridKwh: number;
    allStartsEqualReason: AllStartsEqualReason | null;
};

const EPS = 1e-9;

function roundValue(value: number): number {
    const rounded = Math.round(value * 1e6) / 1e6;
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
    const solarPeakKw = Math.min(
        SITE_KW_MAX,
        Math.max(
            0,
            roundValue(finiteOr(input.solarPeakKw, DEFAULT_STATE.solarPeakKw)),
        ),
    );
    const baseloadKw = Math.min(
        SITE_KW_MAX,
        Math.max(
            0,
            roundValue(finiteOr(input.baseloadKw, DEFAULT_STATE.baseloadKw)),
        ),
    );
    const rawLoad = finiteOr(input.loadKw, DEFAULT_STATE.loadKw);
    const loadKw = Math.min(LOAD_MAX_KW, Math.max(0, roundValue(rawLoad)));
    return {
        solarPeakKw,
        baseloadKw,
        loadKw,
        durationHours,
        startHour,
    };
}

function scaledSolarProfile(solarPeakKw: number): readonly number[] {
    if (solarPeakKw === BASE_SOLAR_PEAK_KW) return BASE_SOLAR_KW;
    const scale = Math.max(0, solarPeakKw) / BASE_SOLAR_PEAK_KW;
    return BASE_SOLAR_KW.map((kw) => roundValue(kw * scale));
}

function evaluateSchedule(
    input: SelfConsumptionInput,
    solarProfile: readonly number[],
): ScheduleMetrics {
    const endHour = input.startHour + input.durationHours;
    const hours: HourEnergyBalance[] = [];

    let totalSolar = 0;
    let totalDemand = 0;
    let totalGrid = 0;
    let totalSelf = 0;
    let totalSurplus = 0;
    let incrementalGrid = 0;
    let incrementalSolar = 0;
    let solarHeadroom = 0;

    for (const hour of HOURS) {
        const solarKw = solarProfile[hour]!;
        const inWindow = hour >= input.startHour && hour < endHour;
        const loadKw = inWindow ? input.loadKw : 0;
        const totalDemandKw = roundValue(input.baseloadKw + loadKw);
        totalDemand += totalDemandKw;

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

    return {
        hours,
        loadWorkKwh: roundValue(input.loadKw * input.durationHours),
        totalSolarKwh: roundValue(totalSolar),
        totalDemandKwh: roundValue(totalDemand),
        totalGridKwh: roundValue(totalGrid),
        totalSelfKwh: roundValue(totalSelf),
        totalSurplusKwh: roundValue(totalSurplus),
        incrementalGridKwh: roundValue(incrementalGrid),
        incrementalSolarKwh: roundValue(incrementalSolar),
        solarHeadroomKwh: roundValue(solarHeadroom),
    };
}

export function evaluateSelfConsumption(
    rawInput: SelfConsumptionInput,
): SelfConsumptionEvaluation {
    const input = clampState(rawInput);
    const maxStartHour = maxStartForDuration(input.durationHours);
    const profile = scaledSolarProfile(input.solarPeakKw);
    const current = evaluateSchedule(input, profile);

    let minIncGrid = Number.POSITIVE_INFINITY;
    const candidates: { startHour: number; metrics: ScheduleMetrics }[] = [];

    for (let startHour = 0; startHour <= maxStartHour; startHour++) {
        const metrics =
            startHour === input.startHour
                ? current
                : evaluateSchedule({ ...input, startHour }, profile);
        candidates.push({ startHour, metrics });
        if (metrics.incrementalGridKwh < minIncGrid - EPS) {
            minIncGrid = metrics.incrementalGridKwh;
        }
    }

    const tied = candidates.filter(
        (c) => Math.abs(c.metrics.incrementalGridKwh - minIncGrid) <= EPS,
    );
    // Break ties by highest remaining solar production after covering baseload + load,
    // then earliest start hour.
    let chosen = tied[0]!;
    for (const candidate of tied.slice(1)) {
        const candidateHeadroom = candidate.metrics.solarHeadroomKwh;
        const chosenHeadroom = chosen.metrics.solarHeadroomKwh;
        if (candidateHeadroom > chosenHeadroom + EPS) {
            chosen = candidate;
        }
    }

    const optimal: OptimalSchedule = {
        bestStartHour: chosen.startHour,
        tiedStartHours: tied.map((c) => c.startHour),
        loadWorkKwh: chosen.metrics.loadWorkKwh,
        incrementalGridKwh: chosen.metrics.incrementalGridKwh,
        incrementalSolarKwh: chosen.metrics.incrementalSolarKwh,
        hours: chosen.metrics.hours,
    };

    // The curve always has dark hours, so every start draws alike only when the sun never helps.
    const allStartsEqualReason =
        tied.length <= maxStartHour
            ? null
            : input.solarPeakKw <= EPS && input.baseloadKw <= EPS
              ? "no-solar"
              : "solar-below-baseload";

    const avoidableGridKwh = roundValue(
        Math.max(0, current.incrementalGridKwh - optimal.incrementalGridKwh),
    );

    return {
        input,
        maxStartHour,
        current,
        optimal,
        avoidableGridKwh,
        allStartsEqualReason,
    };
}

function readKw(
    raw: string,
    refusal: string,
    accepts: (kw: number) => boolean,
): { value?: number; problem?: string } {
    const read = readNumber(raw);
    if ("problem" in read)
        return {
            problem: read.problem === "dotUnclear" ? dotUnclearText : refusal,
        };
    const value = roundValue(read.value);
    return accepts(value) ? { value } : { problem: refusal };
}

export function parseLoadKw(raw: string) {
    const read = readKw(
        raw,
        "0'dan büyük bir kW değeri girin.",
        (kw) => kw > 0,
    );
    return (read.value ?? 0) > LOAD_MAX_KW
        ? { problem: "En çok 100.000 kW girebilirsiniz." }
        : read;
}

export function parseDurationHours(raw: string): {
    value?: number;
    problem?: string;
} {
    const trimmed = raw.trim();
    if (!/^\d+$/.test(trimmed)) {
        return { problem: "1 ile 12 arasında tam saat girin." };
    }
    const parsed = Number(trimmed);
    if (parsed < DURATION_MIN || parsed > DURATION_MAX) {
        return { problem: "1 ile 12 arasında tam saat girin." };
    }
    return { value: parsed };
}

export function parseSiteKw(raw: string) {
    const read = readKw(
        raw,
        "0 veya daha büyük bir kW değeri girin.",
        (kw) => kw >= 0,
    );
    return (read.value ?? 0) > SITE_KW_MAX
        ? { problem: "En çok 1.000.000 kW girebilirsiniz." }
        : read;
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

// A small remainder stays visible instead of reading as zero.
const smallNumberTrFormat = new Intl.NumberFormat("tr-TR", {
    maximumSignificantDigits: 1,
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

export function formatNumberTr(value: number, maxDecimals = 2): string {
    if (value !== 0 && Math.abs(value) < 10 ** -maxDecimals)
        return smallNumberTrFormat.format(value);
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

export function formatKwhTr(value: number): string {
    return `${formatNumberTr(value)} kWh`;
}

export function formatKwTr(value: number): string {
    return `${formatNumberTr(value)} kW`;
}

export function formatTieNoteTr(
    bestStartHour: number,
    tiedStartHours: readonly number[],
): string | null {
    const others = tiedStartHours.filter((h) => h !== bestStartHour);
    if (others.length === 0) return null;
    if (others.length === 1) {
        return `${formatHour(others[0]!)} başlangıcı da aynı sonucu verir.`;
    }
    const labels = others.map(formatHour);
    const joined = `${labels.slice(0, -1).join(", ")} ve ${labels[labels.length - 1]!}`;
    return `${joined} başlangıçları da aynı sonucu verir.`;
}

export function equalStartsHeadline(reason: AllStartsEqualReason): string {
    switch (reason) {
        case "no-solar":
            return "Saat fark etmez: güneş üretimi sıfır.";
        case "solar-below-baseload":
            return "Saat fark etmez: güneş sabit yükü karşılamaya yetmiyor.";
    }
}

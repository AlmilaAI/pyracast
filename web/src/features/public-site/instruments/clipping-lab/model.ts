export const AC_CAP_MW = 10;
const DC_AC_MIN = 1.0;
const DC_AC_MAX = 2.0;
export const DEFAULT_DC_AC_RATIO = 1.4;

export const CLOUD_DEPTH_MIN = 0;
export const CLOUD_DEPTH_MAX = 100;
export const DEFAULT_CLOUD_DEPTH = 20;

export const CLOUD_HOUR_MIN = 8;
export const CLOUD_HOUR_MAX = 18;
export const CLOUD_HOUR_STEP = 0.5;
export const DEFAULT_CLOUD_HOUR = 12.5;

export const CLOUD_HOUR_OPTIONS: readonly number[] = Array.from(
    { length: (CLOUD_HOUR_MAX - CLOUD_HOUR_MIN) / CLOUD_HOUR_STEP + 1 },
    (_, i) => CLOUD_HOUR_MIN + i * CLOUD_HOUR_STEP,
);

const DAY_START_HOUR = 6;
const DAY_END_HOUR = 20;
const SAMPLE_STEP_H = 0.25;
const SAMPLE_COUNT = (DAY_END_HOUR - DAY_START_HOUR) / SAMPLE_STEP_H + 1;
const CLOUD_HALF_WIDTH_H = 1.0;

export const CLIP_SVG_W = 560;
export const CLIP_SVG_H = 258;
export const CLIP_LEFT = 46;
export const CLIP_RIGHT = 544;
const CLIP_TOP = 30;
export const CLIP_BOTTOM = 222;
const CLIP_PLOT_W = CLIP_RIGHT - CLIP_LEFT;
const CLIP_PLOT_H = CLIP_BOTTOM - CLIP_TOP;

const SAMPLE_HOURS: readonly number[] = Array.from(
    { length: SAMPLE_COUNT },
    (_, i) => DAY_START_HOUR + i * SAMPLE_STEP_H,
);

const CLEAR_SHAPE: readonly number[] = SAMPLE_HOURS.map((hour) => {
    const u = (hour - DAY_START_HOUR) / (DAY_END_HOUR - DAY_START_HOUR);
    const raw = Math.sin(Math.PI * u);
    return raw <= 0 ? 0 : Math.pow(raw, 1.15);
});

function clampRatio(value: number): number {
    if (!Number.isFinite(value)) return DEFAULT_DC_AC_RATIO;
    return Math.min(DC_AC_MAX, Math.max(DC_AC_MIN, roundTo(value, 100)));
}

function clampCloudDepth(value: number): number {
    if (!Number.isFinite(value)) return DEFAULT_CLOUD_DEPTH;
    return Math.min(
        CLOUD_DEPTH_MAX,
        Math.max(CLOUD_DEPTH_MIN, Math.round(value)),
    );
}

function clampCloudHour(value: number): number {
    if (!Number.isFinite(value)) return DEFAULT_CLOUD_HOUR;
    const snapped = Math.round(value / CLOUD_HOUR_STEP) * CLOUD_HOUR_STEP;
    return Math.min(CLOUD_HOUR_MAX, Math.max(CLOUD_HOUR_MIN, snapped));
}

function yMaxForRatio(dcAcRatio: number): number {
    const dcPeak = AC_CAP_MW * clampRatio(dcAcRatio);
    return dcPeak <= 15 ? 15 : Math.ceil(dcPeak / 5) * 5;
}

export function hourToX(hour: number): number {
    const share = (hour - DAY_START_HOUR) / (DAY_END_HOUR - DAY_START_HOUR);
    return CLIP_LEFT + share * CLIP_PLOT_W;
}

export function hourToPct(hour: number): number {
    return Number(((hourToX(hour) / CLIP_SVG_W) * 100).toFixed(2));
}

export function mwToY(mw: number, yMaxMw = 15): number {
    return CLIP_BOTTOM - (mw / yMaxMw) * CLIP_PLOT_H;
}

function roundTo(value: number, factor: number): number {
    const rounded = Math.round(value * factor) / factor;
    return Object.is(rounded, -0) ? 0 : rounded;
}

function formatCoord(n: number): string {
    return n.toFixed(1);
}

function linePath(
    hours: readonly number[],
    values: readonly number[],
    yMaxMw: number,
): string {
    return hours
        .map(
            (h, i) =>
                `${i === 0 ? "M" : "L"}${formatCoord(hourToX(h))} ${formatCoord(mwToY(values[i]!, yMaxMw))}`,
        )
        .join(" ");
}

function bandPath(
    hours: readonly number[],
    upper: readonly number[],
    lower: readonly number[],
    yMaxMw: number,
): string {
    const segments: string[] = [];
    let i = 0;
    while (i < hours.length) {
        if (upper[i]! - lower[i]! <= 0.0005) {
            i++;
            continue;
        }
        const start = Math.max(0, i - 1);
        while (i < hours.length && upper[i]! - lower[i]! > 0.0005) i++;
        const end = Math.min(hours.length - 1, i);
        const top = [];
        const bottom = [];
        for (let k = start; k <= end; k++) {
            const x = formatCoord(hourToX(hours[k]!));
            top.push(
                `${k === start ? "M" : "L"}${x} ${formatCoord(mwToY(upper[k]!, yMaxMw))}`,
            );
            bottom.push(`L${x} ${formatCoord(mwToY(lower[k]!, yMaxMw))}`);
        }
        bottom.reverse();
        segments.push(`${top.join(" ")} ${bottom.join(" ")} Z`);
    }
    return segments.join(" ");
}

function integrateMwh(values: readonly number[]): number {
    let sum = 0;
    for (let i = 0; i < values.length - 1; i++) {
        sum += (values[i]! + values[i + 1]!) * (SAMPLE_STEP_H / 2);
    }
    return sum;
}

type CoverageKind = "none" | "full" | "partial" | "unprotected";

export type ClippingEvaluation = {
    dcAcRatio: number;
    cloudDepthPct: number;
    cloudHour: number;
    yMaxMw: number;
    peakClippedMw: number;
    peakAbsorbedMw: number;
    peakAcLossMw: number;
    dcDropEnergyMwh: number;
    hasSubHundredthDcDrop: boolean;
    absorbedEnergyMwh: number;
    hasSubHundredthAbsorbed: boolean;
    lostAcEnergyMwh: number;
    hasSubHundredthLoss: boolean;
    clearAcEnergyMwh: number;
    deliveredAcEnergyMwh: number;
    acAtCloudCenterMw: number;
    dcCloudAtCenterMw: number;
    fullyAbsorbed: boolean;
    coverageKind: CoverageKind;
    cloudCenterX: number;
    cloudCenterPct: number;
    clearDcMw: readonly number[];
    cloudDcMw: readonly number[];
    clearDcPath: string;
    cloudDcPath: string;
    clearClipReservePath: string;
    deliveredAcPath: string;
    deliveredAcAreaPath: string;
    absorbedBandPath: string;
    acLossBandPath: string;
};

const EPS = 1e-6;

export function evaluateClipping(
    rawRatio: number,
    rawDepthPct: number,
    rawCloudHour: number,
): ClippingEvaluation {
    const dcAcRatio = clampRatio(rawRatio);
    const cloudDepthPct = clampCloudDepth(rawDepthPct);
    const cloudHour = clampCloudHour(rawCloudHour);
    const yMaxMw = yMaxForRatio(dcAcRatio);
    const dcPeak = AC_CAP_MW * dcAcRatio;
    const depth = cloudDepthPct / 100;

    const clearDcMw: number[] = [];
    const clearAcMw: number[] = [];
    const cloudDcMw: number[] = [];
    const acCloudMw: number[] = [];
    const absorbedMw: number[] = [];
    const absorbedLowerNums: number[] = [];

    let peakAbsorbed = 0;
    let peakAcLoss = 0;

    for (let i = 0; i < SAMPLE_HOURS.length; i++) {
        const h = SAMPLE_HOURS[i]!;
        const dcClear = roundTo(dcPeak * CLEAR_SHAPE[i]!, 10000);
        const acClear = Math.min(dcClear, AC_CAP_MW);
        const dist = Math.abs(h - cloudHour);
        const atten =
            dist < CLOUD_HALF_WIDTH_H && cloudDepthPct > 0
                ? depth *
                  0.5 *
                  (1 + Math.cos((Math.PI * dist) / CLOUD_HALF_WIDTH_H))
                : 0;
        const dcAfter = roundTo(dcClear * (1 - atten), 10000);
        const acAfter = Math.min(dcAfter, AC_CAP_MW);
        const dcDip = Math.max(0, dcClear - dcAfter);
        const loss = Math.max(0, acClear - acAfter);
        const absorbed = Math.max(0, dcDip - loss);

        clearDcMw.push(dcClear);
        clearAcMw.push(acClear);
        cloudDcMw.push(dcAfter);
        acCloudMw.push(acAfter);
        absorbedMw.push(absorbed);

        if (absorbed > peakAbsorbed) peakAbsorbed = absorbed;
        if (loss > peakAcLoss) peakAcLoss = loss;

        absorbedLowerNums.push(
            dcClear > AC_CAP_MW ? Math.max(dcAfter, AC_CAP_MW) : dcClear,
        );
    }

    const deliveredEnergy = integrateMwh(acCloudMw);
    const clearEnergy = integrateMwh(clearAcMw);
    const rawLostEnergy = Math.max(0, clearEnergy - deliveredEnergy);
    const rawAbsorbedEnergy = integrateMwh(absorbedMw);
    const rawDcDropEnergy = rawLostEnergy + rawAbsorbedEnergy;

    const lostRounded = roundTo(rawLostEnergy, 100);
    const absorbedRounded = roundTo(rawAbsorbedEnergy, 100);
    const dcDropRounded = roundTo(rawDcDropEnergy, 100);

    const hasSubHundredthLoss = rawLostEnergy > EPS && lostRounded === 0;
    const hasSubHundredthAbsorbed =
        rawAbsorbedEnergy > EPS && absorbedRounded === 0;
    const hasSubHundredthDcDrop = rawDcDropEnergy > EPS && dcDropRounded === 0;

    const fullyAbsorbed = cloudDepthPct > 0 && rawLostEnergy <= EPS;
    const coverageKind: CoverageKind =
        cloudDepthPct <= 0 || rawDcDropEnergy <= EPS
            ? "none"
            : rawLostEnergy <= EPS
              ? "full"
              : rawAbsorbedEnergy > EPS
                ? "partial"
                : "unprotected";

    const centerIndex = Math.round(
        (cloudHour - DAY_START_HOUR) / SAMPLE_STEP_H,
    );
    const clampedIndex = Math.max(
        0,
        Math.min(SAMPLE_HOURS.length - 1, centerIndex),
    );

    const acPath = linePath(SAMPLE_HOURS, acCloudMw, yMaxMw);
    const acAreaPath = `${acPath} L${formatCoord(CLIP_RIGHT)} ${formatCoord(CLIP_BOTTOM)} L${formatCoord(CLIP_LEFT)} ${formatCoord(CLIP_BOTTOM)} Z`;

    return {
        dcAcRatio,
        cloudDepthPct,
        cloudHour,
        yMaxMw,
        peakClippedMw: Math.max(0, roundTo(dcPeak - AC_CAP_MW, 100)),
        peakAbsorbedMw: roundTo(peakAbsorbed, 100),
        peakAcLossMw: roundTo(peakAcLoss, 100),
        dcDropEnergyMwh: dcDropRounded,
        hasSubHundredthDcDrop,
        absorbedEnergyMwh: absorbedRounded,
        hasSubHundredthAbsorbed,
        lostAcEnergyMwh: lostRounded,
        hasSubHundredthLoss,
        clearAcEnergyMwh: roundTo(clearEnergy, 100),
        deliveredAcEnergyMwh: roundTo(deliveredEnergy, 100),
        acAtCloudCenterMw: roundTo(acCloudMw[clampedIndex]!, 100),
        dcCloudAtCenterMw: roundTo(cloudDcMw[clampedIndex]!, 100),
        fullyAbsorbed,
        coverageKind,
        cloudCenterX: hourToX(cloudHour),
        cloudCenterPct: hourToPct(cloudHour),
        clearDcMw,
        cloudDcMw,
        clearDcPath: linePath(SAMPLE_HOURS, clearDcMw, yMaxMw),
        cloudDcPath: linePath(SAMPLE_HOURS, cloudDcMw, yMaxMw),
        clearClipReservePath: bandPath(
            SAMPLE_HOURS,
            clearDcMw,
            clearAcMw,
            yMaxMw,
        ),
        deliveredAcPath: acPath,
        deliveredAcAreaPath: acAreaPath,
        absorbedBandPath: bandPath(
            SAMPLE_HOURS,
            clearDcMw,
            absorbedLowerNums,
            yMaxMw,
        ),
        acLossBandPath: bandPath(SAMPLE_HOURS, clearAcMw, acCloudMw, yMaxMw),
    };
}

export function parseDcAcRatio(raw: string): {
    value?: number;
    problem?: string;
} {
    const trimmed = raw.trim().replace(",", ".");
    if (!/^\d+(\.\d+)?$/.test(trimmed)) {
        return { problem: "1,0 ile 2,0 arasında bir oran girin." };
    }
    const parsed = Number(trimmed);
    if (!Number.isFinite(parsed) || parsed < DC_AC_MIN || parsed > DC_AC_MAX) {
        return { problem: "1,0 ile 2,0 arasında bir oran girin." };
    }
    return { value: roundTo(parsed, 100) };
}

export function parseCloudDepth(raw: string): {
    value?: number;
    problem?: string;
} {
    const trimmed = raw.trim();
    if (!/^\d+$/.test(trimmed)) {
        return { problem: "0 ile 100 arasında tam yüzde girin." };
    }
    const parsed = Number(trimmed);
    if (parsed < CLOUD_DEPTH_MIN || parsed > CLOUD_DEPTH_MAX) {
        return { problem: "0 ile 100 arasında tam yüzde girin." };
    }
    return { value: parsed };
}

const trTrimmedTwo = new Intl.NumberFormat("tr-TR", {
    minimumFractionDigits: 0,
    maximumFractionDigits: 2,
});
const trOneToTwo = new Intl.NumberFormat("tr-TR", {
    minimumFractionDigits: 1,
    maximumFractionDigits: 2,
});

export function formatRatio(ratio: number): string {
    return trOneToTwo.format(ratio);
}

function formatEnergyMwh(mwh: number, hasSubHundredth = false): string {
    if (hasSubHundredth) return "< 0,01 MWh";
    return `${trTrimmedTwo.format(mwh)} MWh`;
}

export function formatLostEnergy(evalState: ClippingEvaluation): string {
    return formatEnergyMwh(
        evalState.lostAcEnergyMwh,
        evalState.hasSubHundredthLoss,
    );
}

export function formatCoverageSentence(evalState: ClippingEvaluation): string {
    const dropped = formatEnergyMwh(
        evalState.dcDropEnergyMwh,
        evalState.hasSubHundredthDcDrop,
    );
    const covered = formatEnergyMwh(
        evalState.absorbedEnergyMwh,
        evalState.hasSubHundredthAbsorbed,
    );
    switch (evalState.coverageKind) {
        case "none":
            return "Bulut yok; santral açık gün eğrisini izliyor.";
        case "full":
            return `Bulut ${dropped} götürdü; tamamını kırpılan güç karşıladı.`;
        case "partial":
            return `Bulut ${dropped} götürdü; ${covered} kadarını kırpılan güç karşıladı, kalanı sayaçtan eksildi.`;
        case "unprotected":
            return `Bulut ${dropped} götürdü; kırpılan güç olmadığı için tamamı sayaçtan eksildi.`;
    }
}

export function formatHalfHour(hour: number): string {
    const whole = Math.floor(hour);
    const mins = Math.round((hour - whole) * 60);
    return `${String(whole).padStart(2, "0")}:${String(mins).padStart(2, "0")}`;
}

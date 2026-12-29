export const AC_CAP_MW = 10;
export const DC_AC_RATIOS = [1.0, 1.2, 1.4] as const;
export type DcAcRatio = (typeof DC_AC_RATIOS)[number];
export const DEFAULT_DC_AC_RATIO: DcAcRatio = 1.4;

export const CLOUD_DEPTH_MIN = 0;
export const CLOUD_DEPTH_MAX = 45;
export const CLOUD_DEPTH_STEP = 5;
export const DEFAULT_CLOUD_DEPTH = 20;

export const CLOUD_HOUR_MIN = 9;
export const CLOUD_HOUR_MAX = 16;
export const CLOUD_HOUR_STEP = 0.5;
export const DEFAULT_CLOUD_HOUR = 12.5;

const DAY_START_HOUR = 6;
const DAY_END_HOUR = 20;
const SAMPLE_STEP_H = 0.25;
const SAMPLE_COUNT = (DAY_END_HOUR - DAY_START_HOUR) / SAMPLE_STEP_H + 1;
const CLOUD_HALF_WIDTH_H = 1.0;

export const CLIP_SVG_W = 580;
export const CLIP_SVG_H = 276;
export const CLIP_LEFT = 58;
export const CLIP_RIGHT = 562;
export const CLIP_TOP = 42;
export const CLIP_BOTTOM = 232;
const CLIP_PLOT_W = CLIP_RIGHT - CLIP_LEFT;
const CLIP_PLOT_H = CLIP_BOTTOM - CLIP_TOP;
const CLIP_MAX_MW = 15;

export const PLAN_SOLD_MWH = 10;
export const PRODUCED_MIN_MWH = 0;
export const PRODUCED_MAX_MWH = 14;
export const PRODUCED_BUTTON_STEP = 0.5;
export const DEFAULT_PRODUCED_MWH = 8;
export const PRODUCED_QUICK_MWH = [6, 8, 9.2, 10, 12] as const;

export type MarketPresetId = "high-ptf" | "low-ptf-floor" | "noon-surplus";

export type MarketPreset = {
    id: MarketPresetId;
    label: string;
    shortLabel: string;
    dateLabel: string;
    day: string;
    hour: number;
    dayAheadPrice: number;
    systemMarginalPrice: number;
    direction: "deficit" | "surplus" | "balanced";
    directionLabel: string;
    summary: string;
};

// Verified EPİAŞ Transparency Platform 2026 hourly prices from market-days.json.
export const MARKET_PRESETS: readonly MarketPreset[] = [
    {
        id: "high-ptf",
        label: "Yüksek PTF · Açık saat",
        shortLabel: "Yüksek PTF",
        dateLabel: "10 Aralık 2026 · 12:00–13:00",
        day: "2026-12-10",
        hour: 12,
        dayAheadPrice: 2450,
        systemMarginalPrice: 3200,
        direction: "deficit",
        directionLabel: "Sistem açık",
        summary:
            "Yüksek fiyatlı ve sistemin açık olduğu saatte 2 MWh eksik üretimde dengesizlik net kaybı KÜPST'ün yaklaşık 10 katına çıkar.",
    },
    {
        id: "low-ptf-floor",
        label: "Düşük PTF · 750 TL taban",
        shortLabel: "Düşük PTF",
        dateLabel: "8 Kasım 2026 · 14:00–15:00",
        day: "2026-11-08",
        hour: 14,
        dayAheadPrice: 187,
        systemMarginalPrice: 1.39,
        direction: "surplus",
        directionLabel: "Sistem fazla",
        summary:
            "Bu düşük fiyatlı saatte 2 MWh eksik üretimde dengesizlik düşük fiyattan kapanırken KÜPST 750 TL tabanından kesilir ve dengesizlik kaybını geçer.",
    },
    {
        id: "noon-surplus",
        label: "Öğle fazlası · 750 TL taban",
        shortLabel: "Öğle fazlası",
        dateLabel: "1 Kasım 2026 · 12:00–13:00",
        day: "2026-11-01",
        hour: 12,
        dayAheadPrice: 324.99,
        systemMarginalPrice: 100,
        direction: "surplus",
        directionLabel: "Sistem fazla",
        summary:
            "Eksik üretimde 750 TL tabanı KÜPST'ü öne geçirirken, fazla üretime geçildiğinde (12 MWh) dengesizlik kaybı hızla büyür.",
    },
] as const;

export const DEFAULT_PRESET_ID: MarketPresetId = "high-ptf";

type EpiasDirection = "takes" | "pays" | "none";

export type MarketPresetRates = {
    kupstFloorPrice: number;
    kupstToleranceMwh: number;
    kupstBasePrice: number;
    kupstRatePerMwh: number;
    shortLossPerMwh: number;
    shortUnitPrice: number;
    shortEpiasDirection: EpiasDirection;
    surplusLossPerMwh: number;
    surplusUnitPrice: number;
    surplusEpiasDirection: EpiasDirection;
};

export type MarketTable = {
    presets: Record<MarketPresetId, MarketPresetRates>;
};

const SAMPLE_HOURS: readonly number[] = Array.from(
    { length: SAMPLE_COUNT },
    (_, i) => DAY_START_HOUR + i * SAMPLE_STEP_H,
);

const CLEAR_SHAPE: readonly number[] = SAMPLE_HOURS.map((hour) => {
    const u = (hour - DAY_START_HOUR) / (DAY_END_HOUR - DAY_START_HOUR);
    const raw = Math.sin(Math.PI * u);
    return raw <= 0 ? 0 : Math.pow(raw, 1.15);
});

export function hourToX(hour: number): number {
    const share = (hour - DAY_START_HOUR) / (DAY_END_HOUR - DAY_START_HOUR);
    return CLIP_LEFT + share * CLIP_PLOT_W;
}

export function mwToY(mw: number): number {
    return CLIP_BOTTOM - (mw / CLIP_MAX_MW) * CLIP_PLOT_H;
}

function roundTo(value: number, factor: number): number {
    return Math.round(value * factor) / factor;
}

function formatCoord(n: number): string {
    return n.toFixed(1);
}

function linePath(hours: readonly number[], values: readonly number[]): string {
    return hours
        .map(
            (h, i) =>
                `${i === 0 ? "M" : "L"}${formatCoord(hourToX(h))} ${formatCoord(mwToY(values[i]!))}`,
        )
        .join(" ");
}

function bandPath(
    hours: readonly number[],
    upper: readonly number[],
    lower: readonly number[],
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
                `${k === start ? "M" : "L"}${x} ${formatCoord(mwToY(upper[k]!))}`,
            );
            bottom.push(`L${x} ${formatCoord(mwToY(lower[k]!))}`);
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

type StaticClearSkyGeometry = {
    dcAcRatio: DcAcRatio;
    clearDcPath: string;
    clearClipReservePath: string;
    peakClippedMw: number;
    clearAcEnergyMwh: number;
    clearDcMw: readonly number[];
    clearAcMw: readonly number[];
};

function buildStaticClearSky(dcAcRatio: DcAcRatio): StaticClearSkyGeometry {
    const dcPeak = AC_CAP_MW * dcAcRatio;
    const clearDcMw = CLEAR_SHAPE.map((s) => roundTo(dcPeak * s, 10000));
    const clearAcMw = clearDcMw.map((v) => Math.min(v, AC_CAP_MW));
    const peakClippedMw = Math.max(0, roundTo(dcPeak - AC_CAP_MW, 100));
    return {
        dcAcRatio,
        clearDcPath: linePath(SAMPLE_HOURS, clearDcMw),
        clearClipReservePath: bandPath(SAMPLE_HOURS, clearDcMw, clearAcMw),
        peakClippedMw,
        clearAcEnergyMwh: roundTo(integrateMwh(clearAcMw), 100),
        clearDcMw,
        clearAcMw,
    };
}

export const STATIC_CLEAR_SKY: Record<DcAcRatio, StaticClearSkyGeometry> = {
    1.0: buildStaticClearSky(1.0),
    1.2: buildStaticClearSky(1.2),
    1.4: buildStaticClearSky(1.4),
};

export type ClippingEvaluation = {
    dcAcRatio: DcAcRatio;
    cloudDepthPct: number;
    cloudHour: number;
    peakClippedMw: number;
    peakAbsorbedMw: number;
    peakAcLossMw: number;
    lostAcEnergyMwh: number;
    hasSubHundredthLoss: boolean;
    absorbedEnergyMwh: number;
    clearAcEnergyMwh: number;
    deliveredAcEnergyMwh: number;
    lostAcSharePct: number;
    acAtCloudCenterMw: number;
    dcCloudAtCenterMw: number;
    fullyAbsorbed: boolean;
    cloudCenterX: number;
    deliveredAcPath: string;
    deliveredAcAreaPath: string;
    absorbedBandPath: string;
    acLossBandPath: string;
};

export function evaluateClipping(
    dcAcRatio: DcAcRatio,
    cloudDepthPct: number,
    cloudHour: number,
): ClippingEvaluation {
    const base = STATIC_CLEAR_SKY[dcAcRatio];
    const depth = cloudDepthPct / 100;

    const dcCloudMw: number[] = [];
    const acCloudMw: number[] = [];
    const absorbedMw: number[] = [];
    const absorbedLowerNums: number[] = [];

    let peakAbsorbed = 0;
    let peakAcLoss = 0;

    for (let i = 0; i < SAMPLE_HOURS.length; i++) {
        const h = SAMPLE_HOURS[i]!;
        const dcClear = base.clearDcMw[i]!;
        const acClear = base.clearAcMw[i]!;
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

        dcCloudMw.push(dcAfter);
        acCloudMw.push(acAfter);
        absorbedMw.push(absorbed);

        if (absorbed > peakAbsorbed) peakAbsorbed = absorbed;
        if (loss > peakAcLoss) peakAcLoss = loss;

        absorbedLowerNums.push(
            dcClear > AC_CAP_MW ? Math.max(dcAfter, AC_CAP_MW) : dcClear,
        );
    }

    const deliveredEnergy = integrateMwh(acCloudMw);
    const clearEnergy = integrateMwh(base.clearAcMw);
    const rawLostEnergy = Math.max(0, clearEnergy - deliveredEnergy);
    const lostRounded = roundTo(rawLostEnergy, 100);
    const absorbedEnergy = integrateMwh(absorbedMw);
    const lostShare = clearEnergy > 0 ? (rawLostEnergy / clearEnergy) * 100 : 0;

    const centerIndex = Math.round(
        (cloudHour - DAY_START_HOUR) / SAMPLE_STEP_H,
    );
    const clampedIndex = Math.max(
        0,
        Math.min(SAMPLE_HOURS.length - 1, centerIndex),
    );

    const acPath = linePath(SAMPLE_HOURS, acCloudMw);
    const acAreaPath = `${acPath} L${formatCoord(CLIP_RIGHT)} ${formatCoord(CLIP_BOTTOM)} L${formatCoord(CLIP_LEFT)} ${formatCoord(CLIP_BOTTOM)} Z`;

    return {
        dcAcRatio,
        cloudDepthPct,
        cloudHour,
        peakClippedMw: base.peakClippedMw,
        peakAbsorbedMw: roundTo(peakAbsorbed, 100),
        peakAcLossMw: roundTo(peakAcLoss, 100),
        lostAcEnergyMwh: lostRounded,
        hasSubHundredthLoss: rawLostEnergy > 0 && lostRounded === 0,
        absorbedEnergyMwh: roundTo(absorbedEnergy, 100),
        clearAcEnergyMwh: roundTo(clearEnergy, 100),
        deliveredAcEnergyMwh: roundTo(deliveredEnergy, 100),
        lostAcSharePct: roundTo(lostShare, 10),
        acAtCloudCenterMw: roundTo(acCloudMw[clampedIndex]!, 100),
        dcCloudAtCenterMw: roundTo(dcCloudMw[clampedIndex]!, 100),
        fullyAbsorbed: cloudDepthPct > 0 && rawLostEnergy === 0,
        cloudCenterX: hourToX(cloudHour),
        deliveredAcPath: acPath,
        deliveredAcAreaPath: acAreaPath,
        absorbedBandPath: bandPath(
            SAMPLE_HOURS,
            base.clearDcMw,
            absorbedLowerNums,
        ),
        acLossBandPath: bandPath(SAMPLE_HOURS, base.clearAcMw, acCloudMw),
    };
}

type LargerBill = "none" | "imbalance" | "kupst" | "equal";

export type MarketComparisonEvaluation = {
    preset: MarketPreset;
    planSoldMwh: number;
    producedMwh: number;
    kupstAmount: number;
    kupstBasePrice: number;
    kupstBeyondToleranceMwh: number;
    kupstToleranceMwh: number;
    imbalanceNetLoss: number;
    imbalanceUnitPrice: number;
    imbalanceEpiasDirection: EpiasDirection;
    imbalanceKind: "negative" | "positive" | "balanced";
    absImbalanceMwh: number;
    kupstFloorActive: boolean;
    totalNetLossTl: number;
    largerBill: LargerBill;
    ratioLabel: string;
};

function presetById(id: MarketPresetId): MarketPreset {
    return MARKET_PRESETS.find((item) => item.id === id) ?? MARKET_PRESETS[0]!;
}

function kurusFromMwh(mwh: number, ratePerMwh: number): number {
    return Math.round(
        (Math.round(mwh * 1000) * Math.round(ratePerMwh * 1000000)) / 10000000,
    );
}

function formatComparisonRatio(
    larger: number,
    smaller: number,
    winner: string,
): string {
    const ratio = larger / smaller;
    if (ratio < 1.05) {
        const pct = ((larger - smaller) / smaller) * 100;
        return `${winner} +%${trOneDecimal.format(pct)} yüksek`;
    }
    return `${winner} ${trOneDecimal.format(ratio)}× büyük`;
}

export function evaluateMarketComparison(
    presetId: MarketPresetId,
    producedMwh: number,
    table: MarketTable,
): MarketComparisonEvaluation {
    const preset = presetById(presetId);
    const rates = table.presets[preset.id];
    const clampedTenths = Math.max(
        Math.round(PRODUCED_MIN_MWH * 10),
        Math.min(
            Math.round(PRODUCED_MAX_MWH * 10),
            Math.round(producedMwh * 10),
        ),
    );
    const clampedMwh = clampedTenths / 10;
    const diffTenths = clampedTenths - Math.round(PLAN_SOLD_MWH * 10);
    const absDiffMwh = Math.abs(diffTenths) / 10;
    const beyondMwh = Math.max(
        0,
        roundTo(absDiffMwh - rates.kupstToleranceMwh, 1000),
    );

    const kupstKurus = kurusFromMwh(beyondMwh, rates.kupstRatePerMwh);
    const imbalanceKind =
        diffTenths < 0 ? "negative" : diffTenths > 0 ? "positive" : "balanced";
    const imbLossKurus =
        imbalanceKind === "negative"
            ? kurusFromMwh(absDiffMwh, rates.shortLossPerMwh)
            : imbalanceKind === "positive"
              ? kurusFromMwh(absDiffMwh, rates.surplusLossPerMwh)
              : 0;
    const imbalanceUnitPrice =
        imbalanceKind === "negative"
            ? rates.shortUnitPrice
            : imbalanceKind === "positive"
              ? rates.surplusUnitPrice
              : 0;
    const imbalanceEpiasDirection: EpiasDirection =
        imbalanceKind === "negative"
            ? rates.shortEpiasDirection
            : imbalanceKind === "positive"
              ? rates.surplusEpiasDirection
              : "none";
    const totalKurus = kupstKurus + imbLossKurus;
    const kupstFloorActive =
        Math.max(preset.dayAheadPrice, preset.systemMarginalPrice) <
        rates.kupstFloorPrice;

    let largerBill: LargerBill;
    let ratioLabel: string;
    if (kupstKurus === 0 && imbLossKurus === 0) {
        largerBill = "none";
        ratioLabel = "Sapma yok";
    } else if (kupstKurus > imbLossKurus) {
        largerBill = "kupst";
        ratioLabel =
            imbLossKurus > 0
                ? formatComparisonRatio(kupstKurus, imbLossKurus, "KÜPST")
                : "Yalnızca KÜPST";
    } else if (imbLossKurus > kupstKurus) {
        largerBill = "imbalance";
        ratioLabel =
            kupstKurus > 0
                ? formatComparisonRatio(imbLossKurus, kupstKurus, "Dengesizlik")
                : "Yalnızca dengesizlik (KÜPST tolerans içinde)";
    } else {
        largerBill = "equal";
        ratioLabel = "İki kalem eşit";
    }

    return {
        preset,
        planSoldMwh: PLAN_SOLD_MWH,
        producedMwh: clampedMwh,
        kupstAmount: kupstKurus / 100,
        kupstBasePrice: rates.kupstBasePrice,
        kupstBeyondToleranceMwh: beyondMwh,
        kupstToleranceMwh: rates.kupstToleranceMwh,
        imbalanceNetLoss: imbLossKurus / 100,
        imbalanceUnitPrice: roundTo(imbalanceUnitPrice, 100),
        imbalanceEpiasDirection,
        imbalanceKind,
        absImbalanceMwh: absDiffMwh,
        kupstFloorActive,
        totalNetLossTl: totalKurus / 100,
        largerBill,
        ratioLabel,
    };
}

export type PinnedSnapshot = {
    label: string;
    lostAcEnergyMwh: number;
    peakAbsorbedMw: number;
    kupstAmount: number | null;
    imbalanceLoss: number | null;
    totalNetLossTl: number | null;
};

export type BaselineDeltas = {
    lostAcEnergyMwh: number;
    peakAbsorbedMw: number;
    kupstAmount: number | null;
    imbalanceLoss: number | null;
    totalNetLossTl: number | null;
};

export function createSnapshot(
    clip: ClippingEvaluation,
    market: MarketComparisonEvaluation | null,
): PinnedSnapshot {
    const marketPart = market
        ? ` · ${formatMwhOne(market.producedMwh)} (${market.preset.shortLabel})`
        : "";
    return {
        label: `DC/AC ${formatRatio(clip.dcAcRatio)} · %${clip.cloudDepthPct} bulut (${formatHalfHour(clip.cloudHour)})${marketPart}`,
        lostAcEnergyMwh: clip.lostAcEnergyMwh,
        peakAbsorbedMw: clip.peakAbsorbedMw,
        kupstAmount: market ? market.kupstAmount : null,
        imbalanceLoss: market ? market.imbalanceNetLoss : null,
        totalNetLossTl: market ? market.totalNetLossTl : null,
    };
}

function diffHundredths(a: number, b: number): number {
    return (Math.round(a * 100) - Math.round(b * 100)) / 100;
}

function diffNullable(a: number | null, b: number | null): number | null {
    return a !== null && b !== null ? diffHundredths(a, b) : null;
}

export function computeBaselineDeltas(
    current: PinnedSnapshot,
    pinned: PinnedSnapshot,
): BaselineDeltas {
    return {
        lostAcEnergyMwh: diffHundredths(
            current.lostAcEnergyMwh,
            pinned.lostAcEnergyMwh,
        ),
        peakAbsorbedMw: diffHundredths(
            current.peakAbsorbedMw,
            pinned.peakAbsorbedMw,
        ),
        kupstAmount: diffNullable(current.kupstAmount, pinned.kupstAmount),
        imbalanceLoss: diffNullable(
            current.imbalanceLoss,
            pinned.imbalanceLoss,
        ),
        totalNetLossTl: diffNullable(
            current.totalNetLossTl,
            pinned.totalNetLossTl,
        ),
    };
}

const MINUS = "\u2212";

const trTwoDecimals = new Intl.NumberFormat("tr-TR", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
});
const trOneDecimal = new Intl.NumberFormat("tr-TR", {
    minimumFractionDigits: 1,
    maximumFractionDigits: 1,
});

export function formatRatio(ratio: DcAcRatio): string {
    return trOneDecimal.format(ratio);
}

export function formatMw(mw: number): string {
    return `${trTwoDecimals.format(mw)} MW`;
}

export function formatMwh(mwh: number): string {
    return `${trTwoDecimals.format(mwh)} MWh`;
}

export function formatLostEnergy(evalState: ClippingEvaluation): string {
    return evalState.hasSubHundredthLoss
        ? "< 0,01 MWh"
        : formatMwh(evalState.lostAcEnergyMwh);
}

export function formatMwhOne(mwh: number): string {
    return `${trOneDecimal.format(mwh)} MWh`;
}

export function formatTl(amount: number): string {
    const sign = amount < 0 ? MINUS : "";
    return `${sign}${trTwoDecimals.format(Math.abs(amount))} TL`;
}

export function formatSignedTl(delta: number): string {
    if (delta === 0) return "0,00 TL fark";
    const sign = delta > 0 ? "+" : MINUS;
    return `${sign}${trTwoDecimals.format(Math.abs(delta))} TL fark`;
}

export function formatSignedMwh(delta: number): string {
    if (delta === 0) return "0,00 MWh";
    const sign = delta > 0 ? "+" : MINUS;
    return `${sign}${trTwoDecimals.format(Math.abs(delta))} MWh`;
}

export function formatSignedMw(delta: number): string {
    if (delta === 0) return "0,00 MW";
    const sign = delta > 0 ? "+" : MINUS;
    return `${sign}${trTwoDecimals.format(Math.abs(delta))} MW`;
}

export function formatHalfHour(hour: number): string {
    const whole = Math.floor(hour);
    const mins = Math.round((hour - whole) * 60);
    return `${String(whole).padStart(2, "0")}:${String(mins).padStart(2, "0")}`;
}

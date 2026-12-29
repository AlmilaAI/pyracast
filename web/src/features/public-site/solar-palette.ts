import { skyTone } from "@/styles/tokens";

export type RGB = readonly [number, number, number];
type SolarPhase = "day" | "low" | "dusk" | "night";
type SolarPolarity = "light" | "dark";

export const TWILIGHT_HOP_ALTITUDE = -4;

export type SolarPalette = Readonly<{
    phase: SolarPhase;
    polarity: SolarPolarity;
    warm: number;
    twilight: number;
    starsAlpha: number;
    lampAlpha: number;
    sunAlpha: number;
    skyTop: RGB;
    skyMid: RGB;
    skyLow: RGB;
    horizon: RGB;
    ink: RGB;
    muted: RGB;
    accent: RGB;
    stripBg: RGB;
    stripCurve: RGB;
    stripFill: RGB;
    stripFillAlpha: number;
}>;

const P = {
    skyDay: [249, 248, 239] as RGB,
    skyLow6: [248, 234, 207] as RGB,
    skyLow0: [235, 203, 169] as RGB,
    skyLowNeg4: [210, 171, 155] as RGB,
    skyDarkNeg4: [67, 73, 106] as RGB,
    skyDarkNeg8: [42, 66, 96] as RGB,
    skyDarkNeg12: [25, 55, 78] as RGB,
    skyDarkNeg18: [13, 37, 55] as RGB,
    inkLight: [9, 56, 58] as RGB,
    inkDark: [244, 242, 232] as RGB,
    mutedDay: [88, 104, 91] as RGB,
    mutedLow: [47, 71, 64] as RGB,
    mutedDark: [211, 228, 216] as RGB,
    accentDay: [35, 100, 103] as RGB,
    accentLow: [20, 69, 71] as RGB,
    accentDark: [255, 181, 69] as RGB,
    stripDayBg: [255, 255, 255] as RGB,
    stripLowBg: [251, 243, 230] as RGB,
    stripDarkBg: [15, 46, 64] as RGB,
    stripDayCurve: [35, 100, 103] as RGB,
    stripLowCurve: [20, 69, 71] as RGB,
    stripDarkCurve: [255, 181, 69] as RGB,
    stripDayFill: [247, 187, 95] as RGB,
    stripLowFill: [217, 138, 30] as RGB,
    stripDarkFill: [255, 181, 69] as RGB,
    skyMidCool: [219, 238, 236] as RGB,
    skyMidWarm: [252, 233, 205] as RGB,
    skyMidNight: [25, 55, 78] as RGB,
    skyLowCool: [207, 229, 229] as RGB,
    skyLowWarm: [255, 205, 152] as RGB,
    skyLowNight: [54, 83, 116] as RGB,
    horizonCool: [255, 238, 197] as RGB,
    horizonWarm: [253, 167, 98] as RGB,
    horizonNight: [158, 140, 154] as RGB,
} as const;

export const landscapeRgb = {
    star: [255, 250, 232] as RGB,
    starlight: [255, 239, 203] as RGB,
    cloud: [255, 253, 244] as RGB,
    pathDay: [146, 83, 35] as RGB,
    pathNight: [251, 209, 135] as RGB,
    markDay: [153, 83, 35] as RGB,
    markNight: [255, 215, 144] as RGB,
    hourDay: [99, 71, 39] as RGB,
    hourNight: [255, 235, 203] as RGB,
    peakCool: [193, 202, 185] as RGB,
    peakWarm: [229, 172, 129] as RGB,
    peakNight: [85, 84, 105] as RGB,
    slopeCool: [154, 181, 169] as RGB,
    slopeWarm: [194, 147, 116] as RGB,
    slopeNight: [57, 69, 96] as RGB,
    ridgeCool: [103, 148, 142] as RGB,
    ridgeWarm: [137, 129, 108] as RGB,
    ridgeNight: [32, 60, 80] as RGB,
    hillDay: [83, 124, 114] as RGB,
    hillNight: [20, 47, 66] as RGB,
    fieldCool: [194, 175, 115] as RGB,
    fieldWarm: [202, 150, 81] as RGB,
    fieldNight: [35, 59, 67] as RGB,
    steelDay: [39, 78, 78] as RGB,
    steelNight: [13, 36, 52] as RGB,
    treeDay: [58, 100, 86] as RGB,
    treeNight: [23, 45, 57] as RGB,
    lampGlow: [255, 187, 84] as RGB,
    lamp: [255, 185, 88] as RGB,
    shadowDay: [87, 59, 29] as RGB,
    shadowNight: [7, 27, 37] as RGB,
    reflectedSkyDay: [101, 152, 164] as RGB,
    reflectedSkyDusk: [189, 152, 144] as RGB,
    reflectedSkyNight: [71, 103, 130] as RGB,
    glintCool: [182, 224, 225] as RGB,
    glintWarm: [255, 202, 114] as RGB,
    glintNight: [135, 160, 180] as RGB,
    glassDay: [44, 96, 114] as RGB,
    glassNight: [44, 73, 104] as RGB,
    rimDay: [255, 225, 161] as RGB,
    rimNight: [109, 137, 148] as RGB,
} as const;

const clamp01 = (value: number) => Math.max(0, Math.min(1, value));

export function solarRgba([r, g, b]: RGB, alpha = 1): string {
    if (alpha >= 1) return skyTone([r, g, b]);
    return skyTone([r, g, b, Number(clamp01(alpha).toFixed(3))]);
}

function smoothstep(value: number): number {
    const t = clamp01(value);
    return t * t * (3 - 2 * t);
}

export function mixRgb(a: RGB, b: RGB, factor: number): RGB {
    const t = clamp01(factor);
    return [
        Math.round(a[0] + (b[0] - a[0]) * t),
        Math.round(a[1] + (b[1] - a[1]) * t),
        Math.round(a[2] + (b[2] - a[2]) * t),
    ];
}

function lightSkyTop(altitude: number): RGB {
    if (altitude >= 28) return P.skyDay;
    if (altitude >= 6)
        return mixRgb(P.skyDay, P.skyLow6, smoothstep((28 - altitude) / 22));
    if (altitude >= 0)
        return mixRgb(P.skyLow6, P.skyLow0, smoothstep((6 - altitude) / 6));
    return mixRgb(P.skyLow0, P.skyLowNeg4, smoothstep((0 - altitude) / 4));
}

function darkSkyTop(altitude: number): RGB {
    if (altitude >= -8)
        return mixRgb(
            P.skyDarkNeg4,
            P.skyDarkNeg8,
            smoothstep((-4 - altitude) / 4),
        );
    if (altitude >= -12)
        return mixRgb(
            P.skyDarkNeg8,
            P.skyDarkNeg12,
            smoothstep((-8 - altitude) / 4),
        );
    if (altitude > -18)
        return mixRgb(
            P.skyDarkNeg12,
            P.skyDarkNeg18,
            smoothstep((-12 - altitude) / 6),
        );
    return P.skyDarkNeg18;
}

export function skyState(altitude: number): SolarPalette {
    const warm = smoothstep((28 - altitude) / 28);
    const twilight = smoothstep((0 - altitude) / 12);
    const starsAlpha = smoothstep((-6 - altitude) / 6);
    const lampAlpha = smoothstep((-2 - altitude) / 4);
    const sunAlpha = smoothstep((altitude + 2) / 4);

    const skyMid = mixRgb(
        mixRgb(P.skyMidCool, P.skyMidWarm, warm),
        P.skyMidNight,
        twilight,
    );
    const skyLow = mixRgb(
        mixRgb(P.skyLowCool, P.skyLowWarm, warm),
        P.skyLowNight,
        twilight,
    );
    const horizon = mixRgb(
        mixRgb(P.horizonCool, P.horizonWarm, warm),
        P.horizonNight,
        twilight,
    );

    if (altitude >= TWILIGHT_HOP_ALTITUDE) {
        const phase: SolarPhase = altitude >= 10 ? "day" : "low";
        const lowBlend = smoothstep((28 - altitude) / 22);
        return {
            phase,
            polarity: "light",
            warm,
            twilight,
            starsAlpha,
            lampAlpha,
            sunAlpha,
            skyTop: lightSkyTop(altitude),
            skyMid,
            skyLow,
            horizon,
            ink: P.inkLight,
            muted: mixRgb(P.mutedDay, P.mutedLow, lowBlend),
            accent: mixRgb(P.accentDay, P.accentLow, lowBlend),
            stripBg: mixRgb(P.stripDayBg, P.stripLowBg, lowBlend),
            stripCurve: mixRgb(P.stripDayCurve, P.stripLowCurve, lowBlend),
            stripFill: mixRgb(P.stripDayFill, P.stripLowFill, lowBlend),
            stripFillAlpha: Number((0.2 + 0.05 * lowBlend).toFixed(3)),
        };
    }

    const phase: SolarPhase = altitude > -12 ? "dusk" : "night";
    return {
        phase,
        polarity: "dark",
        warm,
        twilight,
        starsAlpha,
        lampAlpha,
        sunAlpha,
        skyTop: darkSkyTop(altitude),
        skyMid,
        skyLow,
        horizon,
        ink: P.inkDark,
        muted: P.mutedDark,
        accent: P.accentDark,
        stripBg: P.stripDarkBg,
        stripCurve: P.stripDarkCurve,
        stripFill: P.stripDarkFill,
        stripFillAlpha: 0.15,
    };
}

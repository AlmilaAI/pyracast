import { skyTone } from "@/styles/tokens";

export type RGB = readonly [number, number, number];
type OKLab = readonly [number, number, number];
type SolarPhase = "day" | "low" | "dusk" | "night";
type SolarPolarity = "light" | "dark";

export const DUSK_INK_SWITCH_ALTITUDE = -3;

export type SolarPalette = Readonly<{
    polarity: SolarPolarity;
    veil: RGB;
    skyTop: RGB;
    ink: RGB;
    muted: RGB;
    accent: RGB;
    stripBg: RGB;
    stripInk: RGB;
    stripMuted: RGB;
    stripCurve: RGB;
    _: readonly [
        phase: SolarPhase,
        warm: number,
        twilight: number,
        starsAlpha: number,
        lampAlpha: number,
        sunAlpha: number,
        skyMid: RGB,
        skyLow: RGB,
        horizon: RGB,
    ];
}>;

export const clamp01 = (v: number) => Math.max(0, Math.min(1, v));
const toLin = (c: number) => {
    const s = c / 255;
    return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
};
const toSrgb = (v: number) => {
    const c = clamp01(v);
    return Math.round(
        clamp01(c <= 0.0031308 ? 12.92 * c : 1.055 * c ** (1 / 2.4) - 0.055) *
            255,
    );
};

function rgbToOklab([r, g, b]: RGB): OKLab {
    const rl = toLin(r),
        gl = toLin(g),
        bl = toLin(b);
    const l = Math.cbrt(
        0.4122214708 * rl + 0.5363325363 * gl + 0.0514459929 * bl,
    );
    const m = Math.cbrt(
        0.2119034982 * rl + 0.6806995451 * gl + 0.1073969566 * bl,
    );
    const s = Math.cbrt(
        0.0883024619 * rl + 0.2817188376 * gl + 0.6299787005 * bl,
    );
    return [
        0.2104542553 * l + 0.793617785 * m - 0.0040720468 * s,
        1.9779984951 * l - 2.428592205 * m + 0.4505937099 * s,
        0.0259040371 * l + 0.7827717662 * m - 0.808675766 * s,
    ];
}

function oklabToRgb([L, a, b]: OKLab): RGB {
    const l = (L + 0.3963377774 * a + 0.2158037573 * b) ** 3;
    const m = (L - 0.1055613458 * a - 0.0638541728 * b) ** 3;
    const s = (L - 0.0894841775 * a - 1.291485548 * b) ** 3;
    return [
        toSrgb(4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s),
        toSrgb(-1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s),
        toSrgb(-0.0041960863 * l - 0.7034186147 * m + 1.707614701 * s),
    ];
}

export function solarRgba([r, g, b]: RGB, alpha = 1): string {
    return alpha >= 1
        ? skyTone([r, g, b])
        : skyTone([r, g, b, Number(clamp01(alpha).toFixed(3))]);
}

const smoothstep = (v: number) => {
    const t = clamp01(v);
    return t * t * (3 - 2 * t);
};

export function mixRgb(a: RGB, b: RGB, factor: number): RGB {
    const t = clamp01(factor);
    if (t <= 0) return a;
    if (t >= 1) return b;
    const la = rgbToOklab(a),
        lb = rgbToOklab(b);
    return oklabToRgb([
        la[0] + (lb[0] - la[0]) * t,
        la[1] + (lb[1] - la[1]) * t,
        la[2] + (lb[2] - la[2]) * t,
    ]);
}

type SkyStop = readonly [number, OKLab];
const stops = (list: readonly (readonly [number, RGB])[]): SkyStop[] =>
    list.map(([alt, c]) => [alt, rgbToOklab(c)] as const);

const TOP = stops([
    [-18, [13, 37, 55]],
    [-12, [25, 55, 78]],
    [-8, [42, 66, 96]],
    [-6, [78, 80, 108]],
    [-4, [141, 115, 128]],
    [-2, [188, 152, 145]],
    [0, [232, 199, 168]],
    [6, [246, 232, 206]],
    [12, [247, 240, 222]],
    [28, [248, 246, 235]],
    [75, [249, 248, 239]],
]);
const MID = stops([
    [-12, [25, 55, 78]],
    [-6, [68, 82, 110]],
    [2, [246, 224, 196]],
    [28, [219, 238, 236]],
]);
const LOW = stops([
    [-12, [54, 83, 116]],
    [-6, [84, 94, 120]],
    [2, [250, 201, 152]],
    [28, [207, 229, 229]],
]);
const HOR = stops([
    [-18, [112, 108, 130]],
    [-12, [128, 118, 138]],
    [-6, [148, 126, 138]],
    [1, [250, 168, 102]],
    [28, [255, 238, 197]],
]);
const VEIL_LIGHT = stops([
    [-3, [232, 206, 192]],
    [0, [245, 228, 208]],
    [6, [249, 248, 239]],
]);
const VEIL_DARK = stops([
    [-18, [13, 37, 55]],
    [-8, [24, 50, 72]],
    [-3, [56, 62, 86]],
]);
const MUTED_LIGHT = stops([
    [-3, [62, 72, 66]],
    [6, [88, 104, 91]],
]);
const ACCENT_LIGHT = stops([
    [-3, [22, 78, 82]],
    [6, [35, 100, 103]],
]);

function ladder(s: readonly SkyStop[], alt: number): RGB {
    if (alt <= s[0]![0]) return oklabToRgb(s[0]![1]);
    for (let i = 1; i < s.length; i++) {
        const [a0, c0] = s[i - 1]!,
            [a1, c1] = s[i]!;
        if (alt <= a1) {
            const t = clamp01((alt - a0) / (a1 - a0));
            return oklabToRgb([
                c0[0] + (c1[0] - c0[0]) * t,
                c0[1] + (c1[1] - c0[1]) * t,
                c0[2] + (c1[2] - c0[2]) * t,
            ]);
        }
    }
    return oklabToRgb(s.at(-1)![1]);
}

const STRIP_BG: RGB = [15, 46, 64];
const INK_LIGHT: RGB = [9, 56, 58];
const INK_DARK: RGB = [244, 242, 232];
const MUTED_DARK: RGB = [211, 228, 216];
const AMBER: RGB = [255, 181, 69];

export function skyState(altitude: number): SolarPalette {
    const isLight = altitude >= DUSK_INK_SWITCH_ALTITUDE;
    const phase: SolarPhase =
        altitude >= 10
            ? "day"
            : isLight
              ? "low"
              : altitude > -12
                ? "dusk"
                : "night";
    return {
        polarity: isLight ? "light" : "dark",
        veil: ladder(isLight ? VEIL_LIGHT : VEIL_DARK, altitude),
        skyTop: ladder(TOP, altitude),
        ink: isLight ? INK_LIGHT : INK_DARK,
        muted: isLight ? ladder(MUTED_LIGHT, altitude) : MUTED_DARK,
        accent: isLight ? ladder(ACCENT_LIGHT, altitude) : AMBER,
        stripBg: STRIP_BG,
        stripInk: INK_DARK,
        stripMuted: MUTED_DARK,
        stripCurve: AMBER,
        _: [
            phase,
            smoothstep((28 - altitude) / 28),
            smoothstep((1 - altitude) / 10.5),
            smoothstep((-3.5 - altitude) / 7.5),
            smoothstep((-1.5 - altitude) / 5),
            smoothstep((altitude + 2.5) / 4.5),
            ladder(MID, altitude),
            ladder(LOW, altitude),
            ladder(HOR, altitude),
        ],
    };
}

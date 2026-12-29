import { fromPlantInput } from "@/lib/format/time";
import type { components } from "@/lib/schema";

export type TimestampEdge = "start" | "end";
export type DaylightSample = NonNullable<
    components["schemas"]["ProductionImportOutput"]["review"]["daylight_sample"]
>;

type SunriseStatus = "aligned" | "wrong_edge" | "shifted";

type SunrisePoint = readonly [
    startFrac: number,
    endFrac: number,
    powerMw: number,
    leaking: boolean,
];

type AxisTick = readonly [label: string, frac: number];

export type SunriseEvaluation = {
    day: string;
    sunriseMs: number;
    sunsetMs: number;
    sunriseFrac: number;
    sunsetFrac: number;
    peak: number;
    points: readonly SunrisePoint[];
    ticks: readonly AxisTick[];
    status: SunriseStatus;
    darkCount: number;
};

const HOUR_MS = 3_600_000;
const MIN_MS = 60_000;
const { max } = Math;
const clamp = (v: number) => (v < 0 ? 0 : v > 1 ? 1 : v);

function computeFloor(
    parsed: readonly (readonly [number, number, number])[],
): number {
    let covered = 0;
    const powers: number[] = [];
    for (const [s, e, p] of parsed) {
        covered += e - s;
        powers.push(p);
    }
    if (covered < 18 * HOUR_MS || !powers.length) return 0;
    powers.sort((a, b) => a - b);
    const pos = (powers.length - 1) * 0.1;
    const lo = Math.floor(pos);
    const hi = Math.min(powers.length - 1, lo + 1);
    const q = powers[lo]! + (powers[hi]! - powers[lo]!) * (pos - lo);
    return max(0, q);
}

function evalMode(
    parsed: readonly (readonly [number, number, number])[],
    sample: DaylightSample,
    mode: TimestampEdge | "explicit",
    d0: number,
    d1: number,
    rise: number,
    set: number,
    floor: number,
    noise: number,
    tail: number,
) {
    const span = d1 - d0;
    const step = sample.interval_minutes * MIN_MS;
    const shift =
        mode === "explicit" || !sample.base_edge || mode === sample.base_edge
            ? 0
            : mode === "end"
              ? -step
              : step;
    let totalEnergy = 0;
    let darkEnergy = 0;
    let darkCount = 0;
    const points: SunrisePoint[] = [];
    for (const [rawS, rawE, power] of parsed) {
        const s = rawS + shift;
        const e = rawE + shift;
        const mid = (s + e) / 2;
        const energy = max(0, power - floor) * ((e - s) / HOUR_MS);
        totalEnergy += energy;
        const leak =
            power > noise &&
            (e <= rise - 600_000 ||
                s >= set + 600_000 ||
                (power >= tail &&
                    (mid < rise - 900_000 || mid > set + 900_000)));
        if (leak) {
            darkCount++;
            darkEnergy += energy;
        }
        if (e > d0 && s < d1) {
            points.push([
                clamp((s - d0) / span),
                clamp((e - d0) / span),
                power,
                leak,
            ]);
        }
    }
    const significant =
        darkCount > 0 && totalEnergy > 0 && darkEnergy / totalEnergy >= 0.005;
    return { points, darkCount, significant };
}

function buildTicks(
    day: string,
    d0: number,
    d1: number,
    timeZone: string,
): readonly AxisTick[] {
    const span = d1 - d0;
    const marks: readonly [string, number][] = [
        ["00:00", 0],
        ...(["06", "12", "18"] as const).map((hh, i): [string, number] => {
            const ms = Date.parse(
                fromPlantInput(`${day}T${hh}:00`, timeZone) ?? "",
            );
            const frac =
                Number.isFinite(ms) && ms > d0 && ms < d1
                    ? (ms - d0) / span
                    : (i + 1) / 4;
            return [`${hh}:00`, frac];
        }),
        ["24:00", 1],
    ];
    return marks;
}

export function evaluateDaylightSample(
    sample: DaylightSample,
    activeEdge: TimestampEdge,
    warnings: readonly string[],
    timeZone: string,
): SunriseEvaluation | null {
    const d0 = Date.parse(sample.day_start);
    const d1 = Date.parse(sample.day_end);
    const rise = Date.parse(sample.sunrise);
    const set = Date.parse(sample.sunset);
    if (!(d1 > d0 && set > rise && rise >= d0 && set <= d1)) return null;

    const parsed: [number, number, number][] = [];
    let peak = 0;
    for (const pt of sample.points) {
        const s = Date.parse(pt.start);
        const e = Date.parse(pt.end);
        if (!(e > s && Number.isFinite(pt.power_mw) && pt.power_mw >= 0))
            continue;
        parsed.push([s, e, pt.power_mw]);
        peak = max(peak, pt.power_mw);
    }
    if (!parsed.length || peak <= 0) return null;

    const floor = computeFloor(parsed);
    const swing = peak - floor;
    if (swing <= 1e-6) return null;
    const noise = floor + max(swing * 0.015, 1e-6);
    const tail = floor + swing * 0.05;

    const mode: TimestampEdge | "explicit" = sample.explicit
        ? "explicit"
        : activeEdge;
    const cur = evalMode(
        parsed,
        sample,
        mode,
        d0,
        d1,
        rise,
        set,
        floor,
        noise,
        tail,
    );

    let status: SunriseStatus = "aligned";
    if (warnings.includes("timestamp_edge_sun_mismatch")) {
        status = "wrong_edge";
    } else if (warnings.includes("sun_offset_warning")) {
        status = "shifted";
    } else if (cur.significant) {
        const alt: TimestampEdge = activeEdge === "start" ? "end" : "start";
        status =
            !sample.explicit &&
            !evalMode(
                parsed,
                sample,
                alt,
                d0,
                d1,
                rise,
                set,
                floor,
                noise,
                tail,
            ).significant
                ? "wrong_edge"
                : "shifted";
    }

    const points =
        status === "aligned"
            ? cur.points.map(([sf, ef, p]): SunrisePoint => [sf, ef, p, false])
            : cur.points;
    const span = d1 - d0;
    return {
        day: sample.day,
        sunriseMs: rise,
        sunsetMs: set,
        sunriseFrac: clamp((rise - d0) / span),
        sunsetFrac: clamp((set - d0) / span),
        peak,
        points,
        ticks: buildTicks(sample.day, d0, d1, timeZone),
        status,
        darkCount: status === "aligned" ? 0 : cur.darkCount,
    };
}

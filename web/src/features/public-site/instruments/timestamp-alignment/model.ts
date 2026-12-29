import { getPosition, getTimes } from "suncalc";

export type CityId = "berlin" | "madrid" | "konya" | "london";
export type ProfileMode = "clear-day" | "midday-counterexample";
type DstKind = "spring-forward" | "standard" | "fall-back";
type AlignmentVerdict =
    "aligned" | "dark-leak" | "silent-shift" | "subtle-shift";

export type CityPreset = {
    readonly id: CityId;
    readonly name: string;
    readonly shortLabel: string;
    readonly latitude: number;
    readonly longitude: number;
    readonly timeZone: string;
};

export type DatePreset = {
    readonly date: string;
    readonly label: string;
};

type QuarterSlot = {
    readonly index: number;
    readonly startFrac: number;
    readonly endFrac: number;
    readonly powerMw: number;
    readonly referenceMw: number;
    readonly altitudeDeg: number;
    readonly leaking: boolean;
};

type AxisTick = {
    readonly label: string;
    readonly frac: number;
};

export type SunriseEvaluation = {
    readonly city: CityPreset;
    readonly date: string;
    readonly mode: ProfileMode;
    readonly shiftMinutes: number;
    readonly durationHours: number;
    readonly quarterCount: number;
    readonly dstKind: DstKind;
    readonly dstMarkerFrac: number | null;
    readonly dstMarkerLabel: string | null;
    readonly startOffsetLabel: string;
    readonly endOffsetLabel: string;
    readonly sunriseClock: string;
    readonly sunsetClock: string;
    readonly sunriseFrac: number;
    readonly sunsetFrac: number;
    readonly maxAltitudeDeg: number;
    readonly dailyEnergyMwh: number;
    readonly referenceDailyMwh: number;
    readonly dailyErrorPct: number;
    readonly darkEnergyMwh: number;
    readonly darkQuarterCount: number;
    readonly daylightHourCount: number;
    readonly daylightNmaePct: number;
    readonly baselineNmaePct: number;
    readonly singleDayCheckPasses: boolean;
    readonly verdict: AlignmentVerdict;
    readonly quarters: readonly QuarterSlot[];
    readonly ticks: readonly AxisTick[];
    readonly elevationPath: string;
    readonly referencePath: string;
    readonly daylightBarsPath: string;
    readonly leakBarsPath: string;
};

const CAPACITY_MW = 10;
export const MIN_SHIFT_MIN = -60;
export const MAX_SHIFT_MIN = 60;
export const SHIFT_STEP_MIN = 15;
export const QUICK_SHIFTS = [-60, -30, 0, 30, 60] as const;

export const MIN_DATE = "2020-01-01";
export const MAX_DATE = "2030-12-31";
export const DEFAULT_CITY: CityId = "berlin";
export const DEFAULT_DATE = "2026-06-21";
export const DEFAULT_SHIFT_MIN = 60;

export const SVG_W = 860;
export const SVG_H = 340;
export const PLOT_LEFT = 58;
export const PLOT_RIGHT = 834;
export const PLOT_TOP = 42;
export const PLOT_BOTTOM = 286;
const PLOT_W = PLOT_RIGHT - PLOT_LEFT;
export const PLOT_H = PLOT_BOTTOM - PLOT_TOP;

const DAY_MS = 86_400_000;
const HOUR_MS = 3_600_000;
const QUARTER_MS = 900_000;
const MIN_MS = 60_000;
const DARK_POWER_THRESHOLD_MW = 0.05;

// Synthetic midday-only generation for Berlin 2026-06-21 (08:00-17:00 CEST, 50.0 MWh).
const MIDDAY_HOURLY_MW = [2, 4, 6, 8, 10, 8, 6, 4, 2] as const;
const MIDDAY_START_HOUR = 8;

export const CITY_PRESETS: readonly CityPreset[] = [
    {
        id: "berlin",
        name: "Berlin",
        shortLabel: "Berlin (52.5°N)",
        latitude: 52.52,
        longitude: 13.405,
        timeZone: "Europe/Berlin",
    },
    {
        id: "madrid",
        name: "Madrid",
        shortLabel: "Madrid (40.4°N)",
        latitude: 40.4168,
        longitude: -3.7038,
        timeZone: "Europe/Madrid",
    },
    {
        id: "konya",
        name: "Konya",
        shortLabel: "Konya (37.9°N)",
        latitude: 37.8746,
        longitude: 32.4932,
        timeZone: "Europe/Istanbul",
    },
    {
        id: "london",
        name: "London",
        shortLabel: "London (51.5°N)",
        latitude: 51.5074,
        longitude: -0.1278,
        timeZone: "Europe/London",
    },
] as const;

export const DATE_PRESETS: readonly DatePreset[] = [
    { date: "2026-03-29", label: "Spring DST (23h)" },
    { date: "2026-06-21", label: "Summer solstice" },
    { date: "2026-10-25", label: "Fall DST (25h)" },
    { date: "2026-12-21", label: "Winter solstice" },
] as const;

const wallFormatters = new Map<string, Intl.DateTimeFormat>();

function getWallFormatter(timeZone: string): Intl.DateTimeFormat {
    let fmt = wallFormatters.get(timeZone);
    if (!fmt) {
        fmt = new Intl.DateTimeFormat("en-US", {
            timeZone,
            hourCycle: "h23",
            year: "numeric",
            month: "2-digit",
            day: "2-digit",
            hour: "2-digit",
            minute: "2-digit",
            second: "2-digit",
        });
        wallFormatters.set(timeZone, fmt);
    }
    return fmt;
}

function wallParts(ms: number, timeZone: string) {
    const parts = getWallFormatter(timeZone).formatToParts(new Date(ms));
    const num = (type: Intl.DateTimeFormatPartTypes) =>
        Number(parts.find((item) => item.type === type)?.value);
    return {
        year: num("year"),
        month: num("month"),
        day: num("day"),
        hour: num("hour"),
        minute: num("minute"),
        second: num("second"),
    };
}

function offsetMsAt(ms: number, timeZone: string): number {
    const p = wallParts(ms, timeZone);
    return (
        Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second) -
        Math.floor(ms / 1000) * 1000
    );
}

function pad2(n: number): string {
    return String(n).padStart(2, "0");
}

function formatOffsetLabel(offsetMin: number): string {
    if (offsetMin === 0) return "UTC";
    const sign = offsetMin < 0 ? "−" : "+";
    const abs = Math.abs(offsetMin);
    const hh = Math.floor(abs / 60);
    const mm = abs % 60;
    return mm ? `UTC${sign}${hh}:${pad2(mm)}` : `UTC${sign}${hh}`;
}

function formatLocalClock(ms: number, timeZone: string): string {
    const p = wallParts(ms, timeZone);
    return `${pad2(p.hour)}:${pad2(p.minute)}`;
}

function nextIsoDay(day: string): string {
    const d = new Date(`${day}T00:00:00Z`);
    d.setUTCDate(d.getUTCDate() + 1);
    return d.toISOString().slice(0, 10);
}

export function isValidDateInRange(value: string): boolean {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
    const parsed = Date.parse(`${value}T00:00:00Z`);
    if (!Number.isFinite(parsed)) return false;
    const iso = new Date(parsed).toISOString().slice(0, 10);
    return iso === value && value >= MIN_DATE && value <= MAX_DATE;
}

export function sanitizeDate(value: string): string {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return DEFAULT_DATE;
    const parsed = Date.parse(`${value}T00:00:00Z`);
    if (!Number.isFinite(parsed)) return DEFAULT_DATE;
    const iso = new Date(parsed).toISOString().slice(0, 10);
    if (iso !== value) return DEFAULT_DATE;
    if (value < MIN_DATE) return MIN_DATE;
    if (value > MAX_DATE) return MAX_DATE;
    return value;
}

function clampShift(minutes: number): number {
    const snapped = Math.round(minutes / SHIFT_STEP_MIN) * SHIFT_STEP_MIN;
    return Math.max(MIN_SHIFT_MIN, Math.min(MAX_SHIFT_MIN, snapped));
}

function localWallInstant(
    day: string,
    hour: number,
    timeZone: string,
): number | null {
    const wall = Date.parse(`${day}T${pad2(hour)}:00:00Z`);
    const matches = [wall - DAY_MS, wall, wall + DAY_MS]
        .map((probe) => wall - offsetMsAt(probe, timeZone))
        .filter((ms) => {
            const p = wallParts(ms, timeZone);
            const iso = `${String(p.year).padStart(4, "0")}-${pad2(p.month)}-${pad2(p.day)}`;
            return iso === day && p.hour === hour && p.minute === 0;
        });
    return matches.length > 0 ? Math.min(...matches) : null;
}

function localDayBounds(day: string, timeZone: string): [number, number] {
    const start = localWallInstant(day, 0, timeZone);
    const end = localWallInstant(nextIsoDay(day), 0, timeZone);
    if (start !== null && end !== null && end > start) return [start, end];
    const fallbackStart = Date.parse(`${day}T00:00:00Z`);
    return [fallbackStart, fallbackStart + DAY_MS];
}

function detectDstTransition(
    dayStartMs: number,
    dayEndMs: number,
    timeZone: string,
): {
    dstKind: DstKind;
    dstMarkerFrac: number | null;
    dstMarkerLabel: string | null;
    startOffsetLabel: string;
    endOffsetLabel: string;
} {
    const startOff = Math.round(offsetMsAt(dayStartMs, timeZone) / MIN_MS);
    const endOff = Math.round(offsetMsAt(dayEndMs - MIN_MS, timeZone) / MIN_MS);
    const startOffsetLabel = formatOffsetLabel(startOff);
    const endOffsetLabel = formatOffsetLabel(endOff);
    if (startOff === endOff) {
        return {
            dstKind: "standard",
            dstMarkerFrac: null,
            dstMarkerLabel: null,
            startOffsetLabel,
            endOffsetLabel,
        };
    }

    const span = dayEndMs - dayStartMs;
    const dstKind: DstKind = endOff > startOff ? "spring-forward" : "fall-back";
    let markerFrac: number | null = null;
    let markerLabel: string | null = null;

    for (let ms = dayStartMs + HOUR_MS; ms < dayEndMs; ms += HOUR_MS) {
        const prevOff = Math.round(offsetMsAt(ms - MIN_MS, timeZone) / MIN_MS);
        const currOff = Math.round(offsetMsAt(ms, timeZone) / MIN_MS);
        if (prevOff !== currOff) {
            markerFrac = (ms - dayStartMs) / span;
            const after = wallParts(ms, timeZone);
            const before = wallParts(ms - MIN_MS, timeZone);
            markerLabel =
                dstKind === "spring-forward"
                    ? `DST ${pad2(before.hour + 1)}→${pad2(after.hour)}`
                    : `DST ${pad2(after.hour)}:00 repeats`;
            break;
        }
    }

    return {
        dstKind,
        dstMarkerFrac: markerFrac,
        dstMarkerLabel: markerLabel,
        startOffsetLabel,
        endOffsetLabel,
    };
}

function buildTicks(
    day: string,
    dayStartMs: number,
    dayEndMs: number,
    timeZone: string,
): readonly AxisTick[] {
    const span = dayEndMs - dayStartMs;
    const interior = ([6, 12, 18] as const).map((hour, idx): AxisTick => {
        const ms = localWallInstant(day, hour, timeZone);
        const frac =
            ms !== null && ms > dayStartMs && ms < dayEndMs
                ? (ms - dayStartMs) / span
                : (idx + 1) / 4;
        return { label: `${pad2(hour)}:00`, frac };
    });
    return [
        { label: "00:00", frac: 0 },
        ...interior,
        { label: "24:00", frac: 1 },
    ];
}

function clearSkyMw(city: CityPreset, ms: number): number {
    const pos = getPosition(new Date(ms), city.latitude, city.longitude);
    if (pos.altitude <= 0) return 0;
    const sinA = Math.sin((pos.altitude * Math.PI) / 180);
    const transmittance = 0.7 ** (1 / Math.max(0.15, sinA) ** 0.678);
    return Math.min(CAPACITY_MW, 13.5 * Math.pow(sinA, 0.75) * transmittance);
}

function middayProfileMw(hourIndex: number): number {
    return MIDDAY_HOURLY_MW[hourIndex - MIDDAY_START_HOUR] ?? 0;
}

export function fracToX(frac: number): number {
    return PLOT_LEFT + Math.max(0, Math.min(1, frac)) * PLOT_W;
}

export function mwToY(mw: number): number {
    return (
        PLOT_BOTTOM -
        (Math.max(0, Math.min(CAPACITY_MW, mw)) / CAPACITY_MW) * PLOT_H
    );
}

function cityById(id: CityId): CityPreset {
    return CITY_PRESETS.find((c) => c.id === id) ?? CITY_PRESETS[0]!;
}

function buildLinePath(points: readonly [number, number][], step = 1): string {
    if (points.length === 0) return "";
    const parts: string[] = [];
    for (let i = 0; i < points.length; i++) {
        if (i !== 0 && i !== points.length - 1 && i % step !== 0) continue;
        const [x, y] = points[i]!;
        parts.push(
            `${parts.length === 0 ? "M" : "L"}${Math.round(x)},${Math.round(y)}`,
        );
    }
    return parts.join("");
}

function buildAreaPath(
    slots: readonly QuarterSlot[],
    leakingOnly: boolean,
): string {
    const parts: string[] = [];
    let i = 0;
    while (i < slots.length) {
        const slot = slots[i]!;
        if (slot.powerMw <= 0.005 || slot.leaking !== leakingOnly) {
            i++;
            continue;
        }
        const startX = Math.round(fracToX(slot.startFrac));
        parts.push(`M${startX},${PLOT_BOTTOM}`);
        while (
            i < slots.length &&
            slots[i]!.powerMw > 0.005 &&
            slots[i]!.leaking === leakingOnly
        ) {
            const cur = slots[i]!;
            const x0 = Math.round(fracToX(cur.startFrac));
            const endX = Math.round(fracToX(cur.endFrac));
            const y = Math.round(mwToY(cur.powerMw));
            parts.push(`L${x0},${y}H${endX}`);
            i++;
        }
        parts.push(`V${PLOT_BOTTOM}Z`);
    }
    return parts.join("");
}

function evaluateHourlyNmae(
    truthQuarters: readonly number[],
    shiftedQuarters: readonly number[],
    forecastFactor: number,
    dayStartMs: number,
    sunriseMs: number,
    sunsetMs: number,
    hoursCount: number,
): {
    daylightHourCount: number;
    daylightNmaePct: number;
    baselineNmaePct: number;
} {
    let daylightHourCount = 0;
    let absErr = 0;
    let baseAbsErr = 0;

    for (let h = 0; h < hoursCount; h++) {
        const hs = dayStartMs + h * HOUR_MS;
        const he = hs + HOUR_MS;
        if (!(hs < sunsetMs && he > sunriseMs)) continue;
        daylightHourCount++;
        let truthAvg = 0;
        let shiftedAvg = 0;
        for (let k = 0; k < 4; k++) {
            truthAvg += (truthQuarters[h * 4 + k] ?? 0) / 4;
            shiftedAvg += (shiftedQuarters[h * 4 + k] ?? 0) / 4;
        }
        const forecastMw = truthAvg * forecastFactor;
        absErr += Math.abs(forecastMw - shiftedAvg);
        baseAbsErr += Math.abs(forecastMw - truthAvg);
    }

    const denom = Math.max(1, daylightHourCount) * CAPACITY_MW;
    return {
        daylightHourCount,
        daylightNmaePct: (100 * absErr) / denom,
        baselineNmaePct: (100 * baseAbsErr) / denom,
    };
}

export function evaluateSunriseTest(
    cityId: CityId,
    rawDate: string,
    mode: ProfileMode,
    rawShiftMinutes: number,
): SunriseEvaluation {
    const city =
        mode === "midday-counterexample"
            ? cityById("berlin")
            : cityById(cityId);
    const date =
        mode === "midday-counterexample" ? "2026-06-21" : sanitizeDate(rawDate);
    const shiftMinutes = clampShift(rawShiftMinutes);

    const [dayStartMs, dayEndMs] = localDayBounds(date, city.timeZone);
    const spanMs = dayEndMs - dayStartMs;
    const durationHours = Math.round(spanMs / HOUR_MS);
    const quarterCount = Math.round(spanMs / QUARTER_MS);
    const dst = detectDstTransition(dayStartMs, dayEndMs, city.timeZone);

    const times = getTimes(
        new Date(`${date}T12:00:00Z`),
        city.latitude,
        city.longitude,
    );
    const sunriseMs = times.sunrise?.getTime() ?? dayStartMs + 6 * HOUR_MS;
    const sunsetMs = times.sunset?.getTime() ?? dayStartMs + 18 * HOUR_MS;
    const sunriseFrac = Math.max(
        0,
        Math.min(1, (sunriseMs - dayStartMs) / spanMs),
    );
    const sunsetFrac = Math.max(
        0,
        Math.min(1, (sunsetMs - dayStartMs) / spanMs),
    );

    const truthQuarters: number[] = [];
    const altitudes: number[] = [];
    let maxAltitudeDeg = 0;

    for (let q = 0; q < quarterCount; q++) {
        const midMs = dayStartMs + q * QUARTER_MS + QUARTER_MS / 2;
        const pos = getPosition(new Date(midMs), city.latitude, city.longitude);
        const alt = Math.max(0, pos.altitude);
        altitudes.push(alt);
        if (alt > maxAltitudeDeg) maxAltitudeDeg = alt;
        truthQuarters.push(
            mode === "midday-counterexample"
                ? middayProfileMw(Math.floor(q / 4))
                : clearSkyMw(city, midMs),
        );
    }

    const qShift = shiftMinutes / 15;
    const shiftedQuarters: number[] = [];
    const quarters: QuarterSlot[] = [];
    let dailyEnergyMwh = 0;
    let referenceDailyMwh = 0;
    let darkEnergyMwh = 0;
    let darkQuarterCount = 0;

    for (let q = 0; q < quarterCount; q++) {
        const startMs = dayStartMs + q * QUARTER_MS;
        const endMs = startMs + QUARTER_MS;
        const midMs = startMs + QUARTER_MS / 2;
        const srcQ = q - qShift;
        let powerMw: number;
        if (mode === "midday-counterexample") {
            powerMw = middayProfileMw(Math.floor(srcQ / 4));
        } else if (srcQ >= 0 && srcQ < quarterCount) {
            powerMw = truthQuarters[srcQ]!;
        } else {
            powerMw = clearSkyMw(city, midMs - shiftMinutes * MIN_MS);
        }

        const referenceMw = truthQuarters[q]!;
        const leaking =
            powerMw >= DARK_POWER_THRESHOLD_MW &&
            (midMs < sunriseMs || midMs > sunsetMs);
        if (leaking) {
            darkQuarterCount++;
            darkEnergyMwh += powerMw * 0.25;
        }
        dailyEnergyMwh += powerMw * 0.25;
        referenceDailyMwh += referenceMw * 0.25;
        shiftedQuarters.push(powerMw);
        quarters.push({
            index: q,
            startFrac: (startMs - dayStartMs) / spanMs,
            endFrac: (endMs - dayStartMs) / spanMs,
            powerMw,
            referenceMw,
            altitudeDeg: altitudes[q]!,
            leaking,
        });
    }

    const forecastFactor = mode === "midday-counterexample" ? 0.82 : 0.92;
    const nmae = evaluateHourlyNmae(
        truthQuarters,
        shiftedQuarters,
        forecastFactor,
        dayStartMs,
        sunriseMs,
        sunsetMs,
        durationHours,
    );

    const dailyErrorPct =
        referenceDailyMwh > 0
            ? (100 * (dailyEnergyMwh - referenceDailyMwh)) / referenceDailyMwh
            : 0;
    const singleDayCheckPasses = darkQuarterCount === 0;
    let verdict: AlignmentVerdict = "aligned";
    if (!singleDayCheckPasses) {
        verdict = "dark-leak";
    } else if (shiftMinutes !== 0) {
        verdict =
            mode === "midday-counterexample" ? "silent-shift" : "subtle-shift";
    }

    const elevationScale = maxAltitudeDeg > 0 ? 9.2 / maxAltitudeDeg : 0;
    const elevationPoints: [number, number][] = [
        [fracToX(sunriseFrac), PLOT_BOTTOM],
        ...quarters
            .filter((slot) => slot.altitudeDeg > 0)
            .map((slot): [number, number] => [
                fracToX((slot.startFrac + slot.endFrac) / 2),
                mwToY(slot.altitudeDeg * elevationScale),
            ]),
        [fracToX(sunsetFrac), PLOT_BOTTOM],
    ];
    const referencePoints: [number, number][] = quarters
        .filter((slot, idx) => {
            if (slot.referenceMw > 0.005) return true;
            const prev = quarters[idx - 1]?.referenceMw ?? 0;
            const next = quarters[idx + 1]?.referenceMw ?? 0;
            return prev > 0.005 || next > 0.005;
        })
        .map((slot) => [
            fracToX((slot.startFrac + slot.endFrac) / 2),
            mwToY(slot.referenceMw),
        ]);

    return {
        city,
        date,
        mode,
        shiftMinutes,
        durationHours,
        quarterCount,
        dstKind: dst.dstKind,
        dstMarkerFrac: dst.dstMarkerFrac,
        dstMarkerLabel: dst.dstMarkerLabel,
        startOffsetLabel: dst.startOffsetLabel,
        endOffsetLabel: dst.endOffsetLabel,
        sunriseClock: formatLocalClock(sunriseMs, city.timeZone),
        sunsetClock: formatLocalClock(sunsetMs, city.timeZone),
        sunriseFrac,
        sunsetFrac,
        maxAltitudeDeg,
        dailyEnergyMwh,
        referenceDailyMwh,
        dailyErrorPct,
        darkEnergyMwh,
        darkQuarterCount,
        daylightHourCount: nmae.daylightHourCount,
        daylightNmaePct: nmae.daylightNmaePct,
        baselineNmaePct: nmae.baselineNmaePct,
        singleDayCheckPasses,
        verdict,
        quarters,
        ticks: buildTicks(date, dayStartMs, dayEndMs, city.timeZone),
        elevationPath: buildLinePath(elevationPoints, 2),
        referencePath: buildLinePath(referencePoints, 2),
        daylightBarsPath: buildAreaPath(quarters, false),
        leakBarsPath: buildAreaPath(quarters, true),
    };
}

export function formatShiftLabel(minutes: number): string {
    if (minutes === 0) return "0 min";
    return minutes > 0 ? `+${minutes} min` : `−${Math.abs(minutes)} min`;
}

export function formatShiftDescription(minutes: number): string {
    if (minutes === 0) return "0 minutes (aligned with astronomical daylight)";
    if (minutes > 0) {
        return `+${minutes} minutes (meter shifted later, typical interval-end label read as interval-start)`;
    }
    return `−${Math.abs(minutes)} minutes (meter shifted earlier, typical UTC or wrong timezone offset)`;
}

export function formatMwh(value: number, decimals = 1): string {
    return `${value.toFixed(decimals)} MWh`;
}

export function formatPct(value: number, decimals = 2): string {
    return `${value.toFixed(decimals)}%`;
}

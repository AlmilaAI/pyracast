import { getPosition } from "suncalc";

export type Place = {
    name: string;
    latitude: number;
    longitude: number;
    zone: string;
};
export type Sun = ReturnType<typeof getPosition>;

const DAY_MS = 86_400_000;
const zoneFormatters = new Map<string, Intl.DateTimeFormat>();

function wallParts(atMs: number, timeZone: string) {
    let fmt = zoneFormatters.get(timeZone);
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
        zoneFormatters.set(timeZone, fmt);
    }
    const parts = fmt.formatToParts(new Date(atMs));
    const num = (type: Intl.DateTimeFormatPartTypes) =>
        Number(parts.find((item) => item.type === type)?.value);
    return [
        num("year"),
        num("month"),
        num("day"),
        num("hour"),
        num("minute"),
        num("second"),
    ] as const;
}

const pad2 = (n: number) => String(n).padStart(2, "0");

function toWallMinute(atMs: number, timeZone: string): string {
    const [y, m, d, h, min] = wallParts(atMs, timeZone);
    return `${String(y).padStart(4, "0")}-${pad2(m)}-${pad2(d)}T${pad2(h)}:${pad2(min)}`;
}

// A 24-hour civil-minute dial (0..1439) maps ambiguous autumn fall-back wall minutes
// to their first occurrence; live rendering queries sunAt(place, now) directly in UTC.
function wallInstantMs(shown: string, timeZone: string): number | null {
    const wall = Date.parse(`${shown}:00Z`);
    if (!Number.isFinite(wall)) return null;
    let best: number | null = null;
    for (const probe of [wall - DAY_MS, wall, wall + DAY_MS]) {
        const [y, m, d, h, min, s] = wallParts(probe, timeZone);
        const offset =
            Date.UTC(y, m - 1, d, h, min, s) - Math.floor(probe / 1000) * 1000;
        const candidate = wall - offset;
        if (
            toWallMinute(candidate, timeZone) === shown &&
            (best === null || candidate < best)
        ) {
            best = candidate;
        }
    }
    return best;
}

export function nextIsoDay(day: string): string {
    return new Date(Date.parse(`${day}T00:00:00Z`) + DAY_MS)
        .toISOString()
        .slice(0, 10);
}

export function clock(minute: number) {
    return [Math.floor(minute / 60), minute % 60].map(pad2).join(":");
}

export function sunAt(place: Place, instant: number) {
    return getPosition(new Date(instant), place.latitude, place.longitude);
}

export function tilt(sun: Sun) {
    if (sun.altitude <= 0) return 0;
    const rad = Math.PI / 180;
    const alt = sun.altitude * rad;
    const ideal = Math.atan2(
        Math.cos(alt) * Math.sin(sun.azimuth * rad),
        Math.sin(alt),
    );
    const correction = Math.acos(Math.min(1, 3 * Math.cos(ideal)));
    return (
        Math.sign(ideal) *
            Math.min(60, Math.max(0, (Math.abs(ideal) - correction) / rad)) || 0
    );
}

const RAD = Math.PI / 180;

function beamCos(sun: Sun, slopeDeg: number, bearingDeg: number) {
    const a = sun.altitude * RAD;
    const s = slopeDeg * RAD;
    return (
        Math.sin(a) * Math.cos(s) +
        Math.cos(a) * Math.sin(s) * Math.cos((sun.azimuth - bearingDeg) * RAD)
    );
}

export function fixedIncidence(sun: Sun, south: boolean, fixedTilt = 30) {
    return beamCos(sun, fixedTilt, south ? 0 : 180);
}

export function exampleMW(
    sun: Sun,
    tracker: boolean,
    south: boolean,
    fixedTilt = 30,
) {
    if (sun.altitude <= 0) return 0;
    const incidence = tracker
        ? beamCos(sun, tilt(sun), 90)
        : fixedIncidence(sun, south, fixedTilt);
    return (
        10 *
        Math.max(0, incidence) *
        Math.exp(0.12 * (1 - 1 / Math.sin(sun.altitude * RAD)))
    );
}

function dayInstantMapper(date: string, zone: string) {
    const startMs = wallInstantMs(`${date}T00:00`, zone);
    const endMs = wallInstantMs(`${date}T23:59`, zone);
    if (
        startMs !== null &&
        endMs !== null &&
        endMs - startMs === 1439 * 60_000
    ) {
        return (minute: number) => startMs + minute * 60_000;
    }
    const table = new Float64Array(1440);
    let fallback = endMs ?? Date.parse(`${date}T00:00:00Z`);
    for (let h = 23; h >= 0; h--) {
        const hh = pad2(h);
        const h0 = wallInstantMs(`${date}T${hh}:00`, zone);
        const h1 = wallInstantMs(`${date}T${hh}:59`, zone);
        const steady = h0 !== null && h1 !== null && h1 - h0 === 59 * 60_000;
        for (let m = 59; m >= 0; m--) {
            const idx = h * 60 + m;
            const hit = steady
                ? h0 + m * 60_000
                : wallInstantMs(`${date}T${clock(idx)}`, zone);
            if (hit !== null) fallback = hit;
            table[idx] = hit ?? fallback;
        }
    }
    return (minute: number) => {
        if (minute <= 0) return table[0]! + minute * 60_000;
        if (minute >= 1439) return table[1439]! + (minute - 1439) * 60_000;
        const w = Math.floor(minute);
        const f = minute - w;
        if (!f) return table[w]!;
        const d = table[w + 1]! - table[w]!;
        return table[w]! + f * (d > 0 && d <= 120_000 ? d : 60_000);
    };
}

export function solarDay(place: Place, date: string, fixedTilt = 30) {
    const instantAt = dayInstantMapper(date, place.zone);
    const at = (minute: number) => sunAt(place, instantAt(minute));
    const samples: [number, number][] = [];
    const curve = [];
    const hours = Array.from({ length: 24 }, () => ({ fixed: 0, tracker: 0 }));
    const daylight = Array.from({ length: 24 }, () => false);
    let high = 0;
    const south = place.latitude < 0;
    for (let t = 0; t < 1440; t += 5) {
        const sun = at(t);
        curve.push({
            fixed: exampleMW(sun, false, south, fixedTilt),
            tracker: exampleMW(sun, true, south),
        });
        if (sun.altitude >= 0) {
            samples.push([t, sun.altitude]);
            high = Math.max(high, sun.altitude);
        }
        const middle = at(t + 2.5);
        const h = Math.floor(t / 60);
        const hour = hours[h]!;
        if (middle.altitude > 0) daylight[h] = true;
        hour.fixed += exampleMW(middle, false, south, fixedTilt) / 12;
        hour.tracker += exampleMW(middle, true, south) / 12;
    }
    let rise = samples[0]?.[0] ?? 0,
        set = samples.at(-1)?.[0] ?? 1439;
    while (rise > 0 && at(rise - 1).altitude >= -0.267) rise--;
    while (set < 1439 && at(set + 1).altitude >= -0.267) set++;

    return { samples, high, rise, set, hours, daylight, curve, at };
}

export function localTime(place: Place, now: number) {
    const local = toWallMinute(now, place.zone);
    return {
        date: local.slice(0, 10),
        minute: Number(local.slice(11, 13)) * 60 + Number(local.slice(14, 16)),
    };
}
export type SolarDay = ReturnType<typeof solarDay>;

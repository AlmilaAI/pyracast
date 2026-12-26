import { getPosition } from "suncalc";
import { fromPlantInput, toPlantInput } from "@/lib/format/time";

export type Place = {
    name: string;
    latitude: number;
    longitude: number;
    zone: string;
};
export type Sun = ReturnType<typeof getPosition>;

export function clock(minute: number) {
    return [Math.floor(minute / 60), minute % 60]
        .map((n) => String(n).padStart(2, "0"))
        .join(":");
}

export function sunAt(place: Place, instant: number) {
    return getPosition(new Date(instant), place.latitude, place.longitude);
}

// Clear-sky illustration, 10 MW AC. Fixed panels face the equator.
// A horizontal north-south tracker rotates up to 60° each way.
export function tilt(sun: Sun) {
    const rad = Math.PI / 180;
    const ideal = Math.atan2(
        Math.sin(sun.azimuth * rad),
        Math.tan(sun.altitude * rad),
    );
    // Flat ground, row pitch three times module width. Backtrack to avoid self-shading.
    const correction = Math.acos(Math.min(1, 3 * Math.cos(ideal)));
    return (
        Math.sign(ideal) * Math.min(60, (Math.abs(ideal) - correction) / rad)
    );
}
export function exampleMW(
    sun: Sun,
    tracker: boolean,
    south: boolean,
    fixedTilt = 30,
) {
    if (sun.altitude <= 0) return 0;
    const rad = Math.PI / 180;
    const a = sun.altitude * rad;
    const slope = (tracker ? tilt(sun) : fixedTilt) * rad;
    const bearing = tracker ? 90 : south ? 0 : 180;
    const incidence =
        Math.sin(a) * Math.cos(slope) +
        Math.cos(a) * Math.sin(slope) * Math.cos((sun.azimuth - bearing) * rad);
    return 10 * Math.max(0, incidence) * Math.exp(0.12 * (1 - 1 / Math.sin(a)));
}

export function solarDay(place: Place, date: string, fixedTilt = 30) {
    // Sample by civil time so the horizontal scale keeps the same clock labels on DST days.
    const noon = Date.parse(fromPlantInput(date + "T12:00", place.zone)!);
    const at = (minute: number) => sunAt(place, noon + (minute - 720) * 60000);
    const samples: [number, number][] = [];
    const curve = [];
    const hours = Array.from({ length: 24 }, () => ({ fixed: 0, tracker: 0 }));
    let high = 0;
    for (let t = 0; t < 1440; t += 5) {
        const sun = at(t);
        curve.push({
            fixed: exampleMW(sun, false, place.latitude < 0, fixedTilt),
            tracker: exampleMW(sun, true, place.latitude < 0),
        });
        if (sun.altitude >= 0) {
            samples.push([t, sun.altitude]);
            high = Math.max(high, sun.altitude);
        }
        const middle = at(t + 2.5);
        const hour = hours[Math.floor(t / 60)]!;
        hour.fixed +=
            exampleMW(middle, false, place.latitude < 0, fixedTilt) / 12;
        hour.tracker += exampleMW(middle, true, place.latitude < 0) / 12;
    }
    let rise = samples[0]?.[0] ?? 0,
        set = samples.at(-1)?.[0] ?? 1439;
    while (rise > 0 && at(rise - 1).altitude >= -0.267) rise--;
    while (set < 1439 && at(set + 1).altitude >= -0.267) set++;

    return { samples, high, rise, set, hours, curve, at };
}

export function localTime(place: Place, now: number) {
    const local = toPlantInput(now, place.zone);
    return {
        date: local.slice(0, 10),
        minute: Number(local.slice(11, 13)) * 60 + Number(local.slice(14, 16)),
    };
}
export type SolarDay = ReturnType<typeof solarDay>;

import { getPosition } from "suncalc";

// Konya, on Türkiye time all year.
const konya = { latitude: 37.87, longitude: 32.48 };
const radians = Math.PI / 180;
/** Ground covered by the panels of a tracking plant. */
const coverage = 1 / 3;
const steepest = Math.PI / 3;

/**
 * `alt`: altitude above the horizon in degrees, refraction included. `tilt`: angle of a
 * backtracking north-south row in radians, above zero when it faces east.
 * `east`, `north`, `up`: unit vector to the sun.
 */
export type Sun = {
    alt: number;
    tilt: number;
    east: number;
    north: number;
    up: number;
};

function rowTilt(alt: number, east: number, up: number) {
    if (alt <= 0) return 0;
    const facing = Math.atan2(east, up);
    const shading = Math.acos(Math.min(1, Math.cos(facing) / coverage));
    return (
        Math.sign(facing) *
        Math.min(steepest, Math.max(0, Math.abs(facing) - shading))
    );
}

function sunAt(midnight: number, minute: number): Sun {
    const { altitude: alt, azimuth } = getPosition(
        new Date(midnight + minute * 60_000),
        konya.latitude,
        konya.longitude,
    );
    const level = Math.cos(alt * radians);
    const east = level * Math.sin(azimuth * radians);
    const north = level * Math.cos(azimuth * radians);
    const up = Math.sin(alt * radians);
    return { alt, tilt: rowTilt(alt, east, up), east, north, up };
}

/** The sun over Konya on a day; minutes count from midnight in Türkiye. */
export function solarDay(date: string) {
    const midnight = Date.parse(`${date}T00:00:00+03:00`);
    const at = (minute: number) => sunAt(midnight, minute);
    let rise = 720;
    let set = 720;
    while (at(rise - 1).alt >= -0.267) rise--;
    while (at(set + 1).alt >= -0.267) set++;
    return { date, rise, set, sunAt: at };
}
export type SolarDay = ReturnType<typeof solarDay>;

/** Clear-sky W/m² on a surface whose normal points to `facing`, a unit vector like the sun's. */
export function irradiance(
    { alt, east, north, up }: Sun,
    facing: Pick<Sun, "east" | "north" | "up">,
) {
    if (alt <= 0) return 0;
    // Kasten–Young air mass and Meinel clear-sky beam, in W/m².
    const mass = 1 / (up + 0.50572 * (alt + 6.07995) ** -1.6364);
    const beam = 1361 * 0.7 ** (mass ** 0.678);
    const incidence =
        east * facing.east + north * facing.north + up * facing.up;
    const sky = (1 + facing.up) / 2;
    const diffuse = 0.1 * beam;
    const ground = 0.2 * (beam * up + diffuse);
    return beam * Math.max(0, incidence) + diffuse * sky + ground * (1 - sky);
}

/** Mean of a value over each clock hour, from its twelve five-minute midpoints. */
export function hourlyMeans(day: SolarDay, valueAt: (sun: Sun) => number) {
    return Array.from({ length: 24 }, (_, hour) => {
        let sum = 0;
        for (let step = 0; step < 12; step++)
            sum += valueAt(day.sunAt(hour * 60 + step * 5 + 2.5));
        return sum / 12;
    });
}

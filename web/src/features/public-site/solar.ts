// Konya, on Türkiye time all year.
const latitude = 37.87 * (Math.PI / 180);
const longitude = 32.48;
const radians = Math.PI / 180;
/** Width of the glass over the distance between rows of a tracking plant; the drawn field has it too. */
export const groundCover = 0.5;
const steepest = Math.PI / 3;

/**
 * `alt`: altitude above the horizon in degrees, refraction included. `hourAngle`: radians from
 * the sun's highest point, below zero before it. `tilt`: angle of a backtracking north-south row
 * in radians, above zero when it faces east. `east`, `north`, `up`: unit vector to the sun.
 */
export type Sun = {
    alt: number;
    hourAngle: number;
    tilt: number;
    east: number;
    north: number;
    up: number;
};

function rowTilt(alt: number, east: number, up: number) {
    if (alt <= 0) return 0;
    const facing = Math.atan2(east, up);
    const shading = Math.acos(Math.min(1, Math.cos(facing) / groundCover));
    return (
        Math.sign(facing) *
        Math.min(steepest, Math.max(0, Math.abs(facing) - shading))
    );
}

/** `epoch`: days from 2000-01-01 12:00 UTC to midnight in Türkiye. */
function sunAt(epoch: number, minute: number): Sun {
    const { sin, cos, asin, atan2 } = Math;
    // Meeus, Astronomical Algorithms, chapter 25; the orbit runs on terrestrial time.
    const days = epoch + minute / 1440 + 67 / 86_400;
    const anomaly = (357.5291 + 0.98560028 * days) * radians;
    const mean = (280.46646 + 0.98564736 * days) * radians;
    const node = (125.04 - 0.052954 * days) * radians;
    const ecliptic =
        mean +
        radians *
            ((1.914602 - 0.000000132 * days) * sin(anomaly) +
                0.01999 * sin(2 * anomaly) +
                0.000289 * sin(3 * anomaly) -
                0.00569 -
                0.00478 * sin(node));
    const obliquity =
        (23.439291 - 0.000000356 * days + 0.00256 * cos(node)) * radians;
    const declination = asin(sin(obliquity) * sin(ecliptic));
    const ascension = atan2(cos(obliquity) * sin(ecliptic), cos(ecliptic));
    // A minute turns the sky by a quarter of a degree; Türkiye's clock is that of 45° east.
    const angle =
        (minute / 4 - 180 - 45 + longitude) * radians +
        mean -
        radians * (0.0057183 + 0.00478 * sin(node) * cos(obliquity)) -
        ascension;
    const elevation =
        asin(
            sin(declination) * sin(latitude) +
                cos(declination) * cos(angle) * cos(latitude),
        ) / radians;
    const azimuth = atan2(
        -cos(declination) * sin(angle),
        sin(declination) * cos(latitude) -
            cos(declination) * cos(angle) * sin(latitude),
    );
    // Parallax and refraction; below the horizon it keeps the horizon's.
    const above = Math.max(0, elevation);
    const alt =
        elevation -
        0.00244 * cos(elevation * radians) +
        0.01694 / Math.tan((above + 10.3 / (above + 5.11)) * radians);
    const level = cos(alt * radians);
    const east = level * sin(azimuth);
    const up = sin(alt * radians);
    return {
        alt,
        hourAngle: atan2(sin(angle), cos(angle)),
        tilt: rowTilt(alt, east, up),
        east,
        north: level * cos(azimuth),
        up,
    };
}

/** The sun over Konya on a day; minutes count from midnight in Türkiye. */
export function solarDay(date: string) {
    const epoch =
        (Date.parse(`${date}T00:00:00+03:00`) - Date.UTC(2000, 0, 1, 12)) /
        86_400_000;
    const at = (minute: number) => sunAt(epoch, minute);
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

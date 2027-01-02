import type { Language } from "@/i18n/language";
import { formatClock, formatClockMinutes, plantDay } from "@/lib/format/time";
import { hourlyMeans, irradiance, solarDay, type SolarDay } from "../solar";

const istanbul = "Europe/Istanbul";
const gridLimit = 10_000;
/** 10 MW AC; the panels would reach 12 MW after losses at 1,000 W/m². */
const kwhPerIrradiance = 12;
/** Opening time while the sun over the example plant is down. */
const morning = 10 * 60 + 30;
export const outageHours: readonly number[] = [13, 14];

/** The example shows tomorrow's date at the visitor's present time in Türkiye. */
export type Moment = { day: string; minute: number };

export function momentAt(now: Date): Moment {
    const [hour, minute] = formatClock(now, istanbul).split(":").map(Number);
    return { day: plantDay(istanbul, 1, now), minute: hour! * 60 + minute! };
}

export type ExampleDay = {
    solar: SolarDay;
    /** Energy of each clock hour in whole kWh: clock, table, copy and Excel all read these. */
    kwh: readonly number[];
    /** False for the hours in which the sun stays down. */
    daylight: readonly boolean[];
};

export function exampleDay(date: string): ExampleDay {
    const solar = solarDay(date);
    const row = ({ tilt }: { tilt: number }) => ({
        east: Math.sin(tilt),
        north: 0,
        up: Math.cos(tilt),
    });
    return {
        solar,
        kwh: hourlyMeans(solar, (sun) =>
            Math.min(gridLimit, kwhPerIrradiance * irradiance(sun, row(sun))),
        ).map(Math.round),
        daylight: hourlyMeans(solar, ({ alt }) => (alt > 0 ? 1 : 0)).map(
            (share) => share > 0,
        ),
    };
}

export function withOutage(kwh: readonly number[]): readonly number[] {
    return kwh.map((value, hour) => (outageHours.includes(hour) ? 0 : value));
}

export function openingMinute({ rise, set }: SolarDay, minute: number) {
    return minute < rise || minute > set ? morning : minute;
}

export type Sky = "am" | "day" | "pm" | "night";

export function skyAt({ rise, set, sunAt }: SolarDay, minute: number): Sky {
    if (minute < rise || minute > set) return "night";
    if (sunAt(minute).alt >= 6) return "day";
    return minute < 720 ? "am" : "pm";
}

export const clockHour = (hour: number) => formatClockMinutes(hour * 60);

/** The hours of the example's outage: 13:00–15:00. */
export const outageSpan = `${clockHour(outageHours[0]!)}–${clockHour(outageHours.at(-1)! + 1)}`;

export function mwhFormat(language: Language) {
    const format = new Intl.NumberFormat(language, {
        minimumFractionDigits: 3,
        maximumFractionDigits: 3,
    });
    return (kwh: number) => format.format(kwh / 1000);
}

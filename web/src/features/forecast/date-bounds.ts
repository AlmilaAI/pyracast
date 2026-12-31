import { shiftDay } from "@/lib/format/time";

export type DateBounds = { min: string; max: string };

const HISTORY_DAYS = 366;
const OUTLOOK_DAYS = 2;
// `INITIAL_FIRST_DAY` of the server: past days are shown at least from here.
const OLDEST_DAY = "2026-01-01";

export function firstShownDay(today: string): string {
    const yearBack = shiftDay(today, -HISTORY_DAYS);
    return yearBack < OLDEST_DAY ? yearBack : OLDEST_DAY;
}

export function dateBounds(today: string): DateBounds {
    return {
        min: firstShownDay(today),
        max: shiftDay(today, OUTLOOK_DAYS),
    };
}

export function clampDate(day: string, bounds: DateBounds): string {
    if (!day || day < bounds.min) return bounds.min;
    return day > bounds.max ? bounds.max : day;
}

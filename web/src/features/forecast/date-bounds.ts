import { shiftDay } from "@/lib/format/time";

export type DateBounds = { min: string; max: string };

const HISTORY_DAYS = 366;
const OUTLOOK_DAYS = 2;

export function dateBounds(today: string): DateBounds {
    return {
        min: shiftDay(today, -HISTORY_DAYS),
        max: shiftDay(today, OUTLOOK_DAYS),
    };
}

export function clampDate(day: string, bounds: DateBounds): string {
    if (!day || day < bounds.min) return bounds.min;
    return day > bounds.max ? bounds.max : day;
}

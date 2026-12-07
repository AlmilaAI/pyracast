export type DateBounds = { min: string; max: string };

const HISTORY_DAYS = 366;
const OUTLOOK_DAYS = 2;

export function shiftDay(day: string, offset: number): string {
    const date = new Date(`${day}T00:00:00Z`);
    date.setUTCDate(date.getUTCDate() + offset);
    return date.toISOString().slice(0, 10);
}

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

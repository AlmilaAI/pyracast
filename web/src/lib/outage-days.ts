import { DisplayError } from "./api/errors";
import { fromPlantDay } from "./format/time";

export function dayAfter(day: string): string {
    const millisecondsPerDay = 86_400_000;
    return new Date(Date.parse(`${day}T00:00:00Z`) + millisecondsPerDay)
        .toISOString()
        .slice(0, 10);
}

// The plant midnight that starts a chosen day; the day field's own maximum refuses a day after today.
export function plantMidnight(
    data: FormData,
    name: "starts_at" | "ends_at",
    timezone: string,
    t: (key: "nonexistentTime") => string,
): string | null {
    const day = data.get(name);
    if (typeof day !== "string" || !day) return null;
    const start = fromPlantDay(day, timezone);
    if (!start) throw new DisplayError(t("nonexistentTime"));
    return start;
}

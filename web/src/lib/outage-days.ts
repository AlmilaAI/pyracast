import { DisplayError } from "./api/errors";
import { fromPlantDay, plantDay, toPlantInput } from "./format/time";
import { isPartial } from "./outages";
import type { components } from "./schema";

export function dayAfter(day: string): string {
    const millisecondsPerDay = 86_400_000;
    return new Date(Date.parse(`${day}T00:00:00Z`) + millisecondsPerDay)
        .toISOString()
        .slice(0, 10);
}

// A partial loss covers whole plant days, so its earliest valid return day is the day after its start; a stop ends at an hour.
export function returnOpen(
    outage: Pick<
        components["schemas"]["IncidentOutput"],
        "effect" | "starts_at"
    >,
    timezone: string,
    today = plantDay(timezone),
): boolean {
    return isPartial(outage.effect)
        ? toPlantInput(outage.starts_at, timezone).slice(0, 10) < today
        : Date.parse(outage.starts_at) < Date.now();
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

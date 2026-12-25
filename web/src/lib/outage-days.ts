import { DisplayError } from "./api/errors";
import { fromPlantDay } from "./format/time";
import { isPartial } from "./outages";
import type { components } from "./schema";

export function dayAfter(day: string): string {
    const millisecondsPerDay = 86_400_000;
    return new Date(Date.parse(`${day}T00:00:00Z`) + millisecondsPerDay)
        .toISOString()
        .slice(0, 10);
}

// A partial loss reported back from tomorrow stays ongoing until midnight, with its return already recorded.
export function returnOpen(
    outage: Pick<
        components["schemas"]["IncidentOutput"],
        "effect" | "starts_at" | "ends_at"
    >,
): boolean {
    return (
        Date.parse(outage.starts_at) < Date.now() &&
        !(isPartial(outage.effect) && outage.ends_at)
    );
}

// The plant midnight that starts a chosen day; the day field's own maximum refuses a later day than the server takes.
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

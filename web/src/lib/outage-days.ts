import { DisplayError } from "./api/errors";
import { fromPlantDay, plantDay, toPlantInput } from "./format/time";
import { isPartial } from "./outages";
import type { components } from "./schema";

type Outage = components["schemas"]["IncidentOutput"];

// How many days after today a plan may reach.
export const PLANNING_DAYS = 14;

export function dayAfter(day: string): string {
    const millisecondsPerDay = 86_400_000;
    return new Date(Date.parse(`${day}T00:00:00Z`) + millisecondsPerDay)
        .toISOString()
        .slice(0, 10);
}

// A partial loss reported back from tomorrow stays ongoing until midnight, with its return already recorded; a full
// stop can be ended until its stated end.
export function returnOpen(
    outage: Pick<Outage, "effect" | "starts_at" | "ends_at">,
): boolean {
    return (
        Date.parse(outage.starts_at) < Date.now() &&
        !(
            outage.ends_at &&
            (isPartial(outage.effect) ||
                Date.parse(outage.ends_at) <= Date.now())
        )
    );
}

// A job on some stations names its last day before that day begins; a return is reported for tomorrow at the latest.
export function endsAhead(
    outage: Pick<Outage, "effect" | "ends_at" | "status">,
    timezone: string,
): boolean {
    return (
        isPartial(outage.effect) &&
        !!outage.ends_at &&
        (outage.status === "planned" ||
            toPlantInput(outage.ends_at, timezone).slice(0, 10) >
                plantDay(timezone, 1))
    );
}

export type StopTomorrow = "zero" | "unaffected";

// What a full stop that is going on does to tomorrow's forecast; null where it ends in the course of a later day.
export function stopTomorrow(
    outage: Pick<Outage, "effect" | "ends_at" | "status">,
    timezone: string,
): StopTomorrow | null {
    if (outage.status !== "active" || outage.effect !== "plant_stopped")
        return null;
    if (!outage.ends_at) return "zero";
    const lastDay = toPlantInput(
        Date.parse(outage.ends_at) - 1,
        timezone,
    ).slice(0, 10);
    return lastDay <= plantDay(timezone) ? "unaffected" : null;
}

// The whole plant days from a start to an end; without either, tomorrow alone.
export function plannedDays(
    outage: Pick<Outage, "starts_at" | "ends_at"> | undefined,
    timezone: string,
): { first: string; last: string } {
    const tomorrow = plantDay(timezone, 1);
    if (!outage?.ends_at) return { first: tomorrow, last: tomorrow };
    const dayOf = (at: string | number) =>
        toPlantInput(at, timezone).slice(0, 10);
    return {
        first: dayOf(outage.starts_at),
        last: dayOf(Date.parse(outage.ends_at) - 1),
    };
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

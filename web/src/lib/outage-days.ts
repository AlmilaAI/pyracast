import {
    fromPlantDay,
    fromPlantInput,
    plantDay,
    toPlantInput,
} from "./format/time";
import { isPartial } from "./outages";
import type { components } from "./schema";

type Outage = components["schemas"]["IncidentOutput"];

// How many days after today a job may begin.
export const PLANNING_DAYS = 14;
export const MS_PER_HOUR = 3_600_000;
const MS_PER_DAY = 24 * MS_PER_HOUR;

export function dayAfter(day: string): string {
    return new Date(Date.parse(`${day}T00:00:00Z`) + MS_PER_DAY)
        .toISOString()
        .slice(0, 10);
}

export const isAhead = (moment: string) => Date.parse(moment) > Date.now();

// A stated end can be moved up to a return while it lies ahead. A partial loss returns at the coming midnight at the
// latest, so one that ends then has nothing left to report.
export function returnOpen(
    outage: Pick<Outage, "effect" | "starts_at" | "ends_at">,
): boolean {
    if (isAhead(outage.starts_at)) return false;
    if (!outage.ends_at) return true;
    const left = Date.parse(outage.ends_at) - Date.now();
    return left > (isPartial(outage.effect) ? MS_PER_DAY : 0);
}

// The last plant day that a period ending at `end` covers.
export function lastDayOf(end: string, timezone: string): string {
    return toPlantInput(Date.parse(end) - 1, timezone).slice(0, 10);
}

// A partial loss that ends later than at the coming midnight reads as its days, first to last.
export function endsAhead(
    outage: Pick<Outage, "effect" | "ends_at" | "status">,
    timezone: string,
): boolean {
    return (
        isPartial(outage.effect) &&
        !!outage.ends_at &&
        (outage.status === "planned" ||
            lastDayOf(outage.ends_at, timezone) > plantDay(timezone))
    );
}

// The end a person starts from when there is none yet: for whole days the later of today and the first day, otherwise
// a whole hour that lies at least one hour after both now and the start.
export function firstEnd(
    starts: string,
    partial: boolean,
    timezone: string,
    now: number,
): string {
    const from = Math.max(Date.parse(starts), now);
    if (partial)
        return (
            fromPlantDay(
                dayAfter(toPlantInput(from, timezone).slice(0, 10)),
                timezone,
            ) ?? ""
        );
    const latest = toPlantInput(from + 2 * MS_PER_HOUR - 1, timezone);
    return fromPlantInput(`${latest.slice(0, 13)}:00`, timezone) ?? "";
}

import { fromPlantDay, fromPlantInput, toPlantInput } from "./format/time";
import type { components } from "./schema";

type Outage = components["schemas"]["IncidentOutput"];

export const MS_PER_HOUR = 3_600_000;
const MS_PER_DAY = 24 * MS_PER_HOUR;

export function addDays(day: string, days: number): string {
    return new Date(Date.parse(`${day}T00:00:00Z`) + days * MS_PER_DAY)
        .toISOString()
        .slice(0, 10);
}

export function dayAfter(day: string): string {
    return addDays(day, 1);
}

export function wholeDayCount(
    startsAt: string,
    endsAt: string,
    timezone: string,
): number | undefined {
    if (!startsAt || !endsAt) return undefined;
    const startDay = toPlantInput(startsAt, timezone).slice(0, 10);
    const endDay = toPlantInput(endsAt, timezone).slice(0, 10);
    if (!startDay || !endDay || endDay <= startDay) return undefined;
    const dayStart = fromPlantDay(startDay, timezone);
    const dayEnd = fromPlantDay(endDay, timezone);
    if (
        !dayStart ||
        !dayEnd ||
        Date.parse(startsAt) !== Date.parse(dayStart) ||
        Date.parse(endsAt) !== Date.parse(dayEnd)
    )
        return undefined;
    return Math.round(
        (Date.parse(`${endDay}T00:00:00Z`) -
            Date.parse(`${startDay}T00:00:00Z`)) /
            MS_PER_DAY,
    );
}

export const isAhead = (moment: string) => Date.parse(moment) > Date.now();

// A stated end can be moved up to a return while it lies ahead.
export function returnOpen(
    outage: Pick<Outage, "starts_at" | "ends_at">,
): boolean {
    if (isAhead(outage.starts_at)) return false;
    return !outage.ends_at || isAhead(outage.ends_at);
}

// The end a person starts from when there is none yet: a whole plant hour at least one hour after
// both now and the start, stepping past a repeated clock hour on fall-back days.
export function firstEnd(
    starts: string,
    timezone: string,
    now: number,
): string {
    const from = Math.max(Date.parse(starts), now);
    for (let step = 2; step <= 3; step += 1) {
        const latest = toPlantInput(from + step * MS_PER_HOUR - 1, timezone);
        const candidate = fromPlantInput(`${latest.slice(0, 13)}:00`, timezone);
        if (candidate && Date.parse(candidate) > from) return candidate;
    }
    return "";
}

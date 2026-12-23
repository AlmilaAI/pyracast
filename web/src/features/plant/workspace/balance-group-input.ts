import { plantDay } from "@/lib/format/time";

const ISO_DAY = /^\d{4}-\d{2}-\d{2}$/;

function shiftIsoDay(day: string, offset: number): string | null {
    if (!ISO_DAY.test(day)) return null;
    const parsed = new Date(`${day}T00:00:00Z`);
    if (Number.isNaN(parsed.getTime()) || !parsed.toISOString().startsWith(day))
        return null;
    return plantDay("UTC", offset, parsed);
}

// The API stores ends_before as exclusive, while the form asks for the inclusive last day.
export function lastDayFromEndsBefore(endsBefore: string | null): string {
    if (!endsBefore) return "";
    return shiftIsoDay(endsBefore, -1) ?? endsBefore;
}

export function endsBeforeFromLastDay(lastDay: string): string | null {
    const trimmed = lastDay.trim();
    if (trimmed === "") return null;
    return shiftIsoDay(trimmed, 1) ?? trimmed;
}

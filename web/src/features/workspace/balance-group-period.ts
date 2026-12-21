import { plantDay } from "@/lib/format/time";

export type BalanceGroupDates = {
    starts_on: string;
    ends_before: string | null;
};

export type PeriodMessages = (
    key: "periodRange" | "periodOngoing" | "periodUpcoming",
    values: Record<string, string>,
) => string;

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

export function balanceGroupPeriodLabel(
    group: BalanceGroupDates,
    formatDay: (day: string) => string,
    today: string,
    t: PeriodMessages,
): string {
    const start = formatDay(group.starts_on);
    if (group.ends_before) {
        const lastIncluded = lastDayFromEndsBefore(group.ends_before);
        return lastIncluded === group.starts_on
            ? start
            : t("periodRange", { start, end: formatDay(lastIncluded) });
    }
    return t(group.starts_on > today ? "periodUpcoming" : "periodOngoing", {
        start,
    });
}

import { shiftDay } from "@/lib/format/time";

export type ExportPreset =
    "this_month" | "last_month" | "this_year" | "everything" | "custom";

export type ExportDateRange = { start: string; end: string };

export type ExportRangeProblem = {
    field: keyof ExportDateRange;
    message:
        | "enterStart"
        | "enterEnd"
        | "endBeforeStart"
        | "outsideRecord"
        | "overTenYears";
};

export const EARLIEST_EXPORT_DATE = "2000-01-01";
const MAX_EXPORT_DAYS = 3660;
export const MAX_EXPORT_AHEAD_DAYS = 14;

export function presetRange(
    preset: Exclude<ExportPreset, "custom">,
    today: string,
): ExportDateRange | undefined {
    const monthStart = `${today.slice(0, 7)}-01`;
    switch (preset) {
        case "this_month":
            return { start: monthStart, end: today };
        case "last_month": {
            const lastMonthEnd = shiftDay(monthStart, -1);
            return {
                start: `${lastMonthEnd.slice(0, 7)}-01`,
                end: lastMonthEnd,
            };
        }
        case "this_year":
            return { start: `${today.slice(0, 4)}-01-01`, end: today };
        case "everything":
            return undefined;
    }
}

function daysBetween(start: string, end: string): number {
    const startMs = Date.parse(`${start}T00:00:00Z`);
    const endMs = Date.parse(`${end}T00:00:00Z`);
    return Math.round((endMs - startMs) / 86_400_000);
}

export function validateCustomRange(
    { start, end }: ExportDateRange,
    today: string,
): ExportRangeProblem | undefined {
    if (start.length !== 10) return { field: "start", message: "enterStart" };
    if (end.length !== 10) return { field: "end", message: "enterEnd" };
    if (end < start) return { field: "end", message: "endBeforeStart" };
    const maxEnd = shiftDay(today, MAX_EXPORT_AHEAD_DAYS);
    if (start < EARLIEST_EXPORT_DATE)
        return { field: "start", message: "outsideRecord" };
    if (end > maxEnd) return { field: "end", message: "outsideRecord" };
    if (daysBetween(start, end) >= MAX_EXPORT_DAYS)
        return { field: "end", message: "overTenYears" };
    return undefined;
}

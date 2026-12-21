import { plantDay } from "@/lib/format/time";

export type BalanceGroupDates = {
    starts_on: string;
    ends_before: string | null;
};

export type PeriodMessages = (
    key: "periodRange" | "periodOngoing" | "periodUpcoming",
    values: Record<string, string>,
) => string;

export function balanceGroupPeriodLabel(
    group: BalanceGroupDates,
    formatDay: (day: string) => string,
    today: string,
    t: PeriodMessages,
): string {
    const start = formatDay(group.starts_on);
    if (group.ends_before) {
        const lastIncluded = plantDay(
            "UTC",
            -1,
            new Date(`${group.ends_before}T00:00:00Z`),
        );
        return lastIncluded === group.starts_on
            ? start
            : t("periodRange", { start, end: formatDay(lastIncluded) });
    }
    return t(group.starts_on > today ? "periodUpcoming" : "periodOngoing", {
        start,
    });
}

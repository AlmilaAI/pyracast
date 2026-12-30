import { formatDay, shiftDay } from "@/lib/format/time";
import type { MarketRuleBook } from "@/lib/market-rules";

export const sampleDay = "2026-12-10";
export const noon = 12;

export type DayRange = { start: string; end: string | undefined };

/** Both charges are settled by the hour until quarter-hour balancing starts, if a day is set for it. */
export function hourlyDays(
    rules: MarketRuleBook,
    firstRule: string | readonly string[],
): DayRange {
    const quarterHour = rules["balancing.quarterHour"]?.[0];
    return {
        start: (typeof firstRule === "string" ? [firstRule] : firstRule)
            .filter((id) => id !== "balancing.quarterHour")
            .map((id) => rules[id]![0].validFrom)
            .sort()
            .at(-1)!,
        end: quarterHour && shiftDay(quarterHour.validFrom, -1),
    };
}

export function dayProblem(
    day: string,
    { start, end }: DayRange,
    canPrice: (day: string) => boolean,
) {
    const from = formatDay("tr", start);
    if (day < start || (end && day > end)) {
        const range = end
            ? `${from} – ${formatDay("tr", end)} arasında`
            : `${from} veya sonrasında`;
        const later = end && day > end ? "Bu dönemin hesabı henüz yok. " : "";
        return `${later}${range} bir gün seçin.`;
    }
    return canPrice(day) ? undefined : "Bu dönemin oranı henüz açıklanmadı.";
}

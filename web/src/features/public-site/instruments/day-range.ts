import type { PlantKind } from "@/lib/kupst";
import { formatDay, shiftDay } from "@/lib/format/time";
import { ruleOn, type MarketRuleBook } from "@/lib/market-rules";

export const sampleDay = "2026-12-10";
export const noon = 12;

export type DayRange = { start: string; end: string | undefined };

/** Both charges are settled by the hour until quarter-hour balancing starts, if a day is set for it. */
export function hourlyDays(
    rules: MarketRuleBook,
    required: readonly string[],
): DayRange {
    const quarterHour = rules["balancing.quarterHour"]?.[0];
    return {
        start: required
            .filter((id) => id !== "balancing.quarterHour")
            .flatMap((id) => rules[id]?.[0].validFrom ?? [])
            .sort((a, b) => a.localeCompare(b))
            .at(-1)!,
        end: quarterHour && shiftDay(quarterHour.validFrom, -1),
    };
}

export function kupstDays(rules: MarketRuleBook, kind: PlantKind) {
    return hourlyDays(rules, [
        `kupst.tolerance.${kind}`,
        `kupst.coefficient.${kind}`,
        "kupst.priceFloor",
        "market.priceFloor",
        "market.priceCeiling",
    ]);
}

// A page opens on today's rules, or on the last ones that priced a whole hour.
export function openingDay(
    book: MarketRuleBook,
    today: string,
    canPrice: (day: string) => boolean,
) {
    const quarter = ruleOn(book, "balancing.quarterHour", today)?.validFrom;
    return [today, quarter && shiftDay(quarter, -1)].find(
        (day): day is string => !!day && canPrice(day),
    );
}

export const yearOf = (day: string) => Number(day.slice(0, 4));

// The hour's own year keeps the hour's day. Another year is stood for by today,
// or by its day nearest today.
export function dayFor(year: number, today: string, hourDay: string) {
    if (year === yearOf(hourDay)) return hourDay;
    const now = yearOf(today);
    if (year === now) return today;
    return `${year}-${year > now ? "01-01" : "12-31"}`;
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

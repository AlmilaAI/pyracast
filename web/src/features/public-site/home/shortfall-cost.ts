import type { Language } from "@/i18n/language";
import {
    formatClockMinutes,
    formatDay,
    turkishClockLocative,
    turkishYearLocative,
} from "@/lib/format/time";
import { imbalanceOfHour, imbalanceRules } from "@/lib/imbalance";
import { kupstOfHour, kupstRules } from "@/lib/kupst";
import type { MarketRuleBook } from "@/lib/market-rules";
import { dateLocales } from "../date-locales";
import {
    marketHours,
    marketSample,
    type MarketHour,
} from "../instruments/market-days";

const soldMwh = 4;
const producedMwh = 3;

function costed(rules: MarketRuleBook, day: string, price: MarketHour) {
    const settlement = imbalanceRules(rules, price.direction, day);
    if (!settlement) return null;
    const hour = imbalanceOfHour(
        { ...price, soldMwh, producedMwh, inGroup: false },
        settlement,
    );
    return hour.netLoss === null || hour.open
        ? null
        : {
              ...price,
              cost: hour.netLoss,
              settled: hour,
              k: settlement.k.value,
          };
}

/**
 * What one missing MWh cost in each hour of the sample's dearest day, under the rules of that
 * day. Days with an hour that has no final amount do not count. Null without a day.
 */
export function shortfallDay(rules: MarketRuleBook) {
    const { firstHour, lastHour } = marketSample.period;
    const days = marketSample.dates.flatMap((day) => {
        const hours = marketHours(day).flatMap(
            (price) => costed(rules, day, price) ?? [],
        );
        return hours.length === lastHour - firstHour + 1
            ? [{ day, hours }]
            : [];
    });
    const dearestOf = ({ hours }: (typeof days)[number]) =>
        hours.toSorted((a, b) => b.cost - a.cost)[0];
    const chosen = days.toSorted(
        (a, b) => dearestOf(b)!.cost - dearestOf(a)!.cost,
    )[0];
    if (!chosen) return null;
    const { day, hours } = chosen;
    const dearest = dearestOf(chosen)!;
    const cheapest = hours.toSorted((a, b) => a.cost - b.cost)[0]!;
    const deviation = kupstRules(rules, "licensed", false, day);
    if (!deviation) return null;
    const charge = (planMwh: number) =>
        kupstOfHour({ ...dearest, planMwh, producedMwh }, deviation).amount;
    return {
        day,
        hours,
        dearest,
        cheapest,
        charges: { planned: charge(soldMwh), revised: charge(producedMwh) },
        tolerance: deviation.tolerance.value,
        coefficient: deviation.coefficient.value,
    };
}
export type ShortfallDay = NonNullable<ReturnType<typeof shortfallDay>>;

/** How the dearest hour's cost comes about, with every digit that counts. */
export function shortfallEquation(
    { dearest }: ShortfallDay,
    language: Language,
) {
    const exact = new Intl.NumberFormat(language, { maximumFractionDigits: 8 });
    const money = new Intl.NumberFormat(language, {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
    });
    const { settled, k, dayAheadPrice, cost } = dearest;
    return `${exact.format(settled.basePrice)} × ${exact.format(1 + k)} − ${exact.format(dayAheadPrice)} = ${money.format(cost)} TL`;
}

const turkish = (ending: string) => ending.replaceAll("'", "’");

/** The day, then what the cheapest and the dearest hour cost. */
export function shortfallHeading(
    { day, dearest, cheapest }: ShortfallDay,
    language: Language,
) {
    const date = formatDay(dateLocales[language], day, "long");
    const money = new Intl.NumberFormat(language, { maximumFractionDigits: 0 });
    const clock = (hour: number) => formatClockMinutes(hour * 60);
    const [first, second] = [cheapest, dearest].toSorted(
        (a, b) => a.hour - b.hour,
    );
    if (language === "tr") {
        const at = ({ hour, cost }: typeof dearest) =>
            `${clock(hour)}${turkish(turkishClockLocative(clock(hour)))} ${money.format(cost)} TL`;
        return [
            `${date}${turkish(turkishYearLocative(day))}`,
            "1 MWh eksik.",
            `${at(first!)},`,
            `${at(second!)}.`,
        ] as const;
    }
    const at = ({ hour, cost }: typeof dearest) =>
        `${money.format(cost)} TL at ${hour === 12 ? "noon" : clock(hour)}`;
    return [
        `On ${date},`,
        "1 MWh short.",
        `${at(first!)},`,
        `${at(second!)}.`,
    ] as const;
}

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
    return hour.netLoss === null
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
 * day. Null without those rules.
 */
export function shortfallDay(rules: MarketRuleBook) {
    const days = marketSample.dates.map((day) => ({
        day,
        hours: marketHours(day).flatMap(
            (price) => costed(rules, day, price) ?? [],
        ),
    }));
    const dearestOf = ({ hours }: (typeof days)[number]) =>
        hours.toSorted((a, b) => b.cost - a.cost)[0];
    const chosen = days
        .filter(({ hours }) => hours.length > 0)
        .toSorted((a, b) => dearestOf(b)!.cost - dearestOf(a)!.cost)[0];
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

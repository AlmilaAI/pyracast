import { decimal, energy } from "@/lib/content/figures";
import { requestBundle } from "@/lib/content/request";
import { formatDay, shiftDay } from "@/lib/format/time";
import { imbalanceOfHour, imbalanceRules } from "@/lib/imbalance";
import { kupstOfHour, kupstRules } from "@/lib/kupst";
import {
    gateRuleIds,
    kupstCalculatorRuleIds,
    selectRules,
    type MarketRuleBook,
} from "@/lib/market-rules";
import type { InstrumentProps } from "@/features/public-site/guide-route";
import { marketHours, marketSample } from "../market-days";
import Calculator from "./calculator";
import { PlanTime } from "./plan-time";

function comparison(book: MarketRuleBook) {
    const day = "2026-12-10";
    const market = marketHours(day, 12, 12)[0]!;
    const rules = kupstRules(book, "licensed", false, day);
    const prices = imbalanceRules(book, market.direction, day);
    if (!rules || !prices) return null;
    const hour = { ...market, planMwh: 10, producedMwh: 8 };
    const cost = kupstOfHour(hour, rules);
    const loss = imbalanceOfHour(
        { ...hour, soldMwh: hour.planMwh, inGroup: false },
        prices,
    );
    return (
        <>
            Dengesizlik KÜPST'den ayrıdır. Lisanslı GES, 10 Aralık 2026,
            12:00–13:00, {energy(cost.deviationMwh)} eksik: KÜPST{" "}
            {decimal(cost.amount)} TL, dengesizliğin net kaybı{" "}
            {decimal(loss.netLoss)} TL.
        </>
    );
}

export default function Instrument({
    day,
    ruleData: { rules },
}: InstrumentProps) {
    const { period, source } = marketSample;
    const start = rules["kupst.tolerance.licensed"]![0].validFrom;
    const end = shiftDay(rules["balancing.quarterHour"]![0].validFrom, -1);
    const plan = requestBundle().articles.find(
        ({ meta }) => meta.slug === "kgup",
    );
    return (
        <Calculator
            today={day}
            start={start}
            end={end}
            book={selectRules(rules, kupstCalculatorRuleIds)}
            prices={marketHours("2026-11-15")}
            comparison={comparison(rules)}
        >
            <PlanTime book={selectRules(rules, Object.values(gateRuleIds))} />
            {plan && (
                <a href={plan.meta.path}>KGÜP bildirim saatlerine bakın →</a>
            )}
            <small>
                <a href={source.url}>{source.title}</a> ·{" "}
                {formatDay("tr", period.from)} –{" "}
                {formatDay("tr", period.through)} ·{" "}
                {period.firstHour.toString().padStart(2, "0")}:00–
                {period.lastHour + 1}:00
            </small>
        </Calculator>
    );
}

import { checkedOnDay, type MarketRuleId } from "@/lib/market-rules";
import { formatDay } from "@/lib/format/time";

export function CheckedOn({
    rules,
    day,
}: {
    rules: readonly [MarketRuleId, ...MarketRuleId[]];
    day: string;
}) {
    const readOn = checkedOnDay(rules, day);
    return (
        <>
            Metinlerle son karşılaştırma:{" "}
            <time dateTime={readOn}>{formatDay("tr", readOn)}</time>
        </>
    );
}

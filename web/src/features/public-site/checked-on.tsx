import { checkedOnDay } from "@/lib/market-rules";
import { formatDay } from "@/lib/format/time";

export function CheckedOn({ day }: { day: string }) {
    const readOn = checkedOnDay(day);
    return (
        <>
            Metinlerle son karşılaştırma:{" "}
            <time dateTime={readOn}>{formatDay("tr", readOn)}</time>
        </>
    );
}

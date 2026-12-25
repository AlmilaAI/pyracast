import { deviationDecision } from "@/lib/market-rules";
import { formatDay } from "@/lib/format/time";

export function CheckedOn() {
    const { readOn } = deviationDecision;
    return (
        <>
            Metinlerle son karşılaştırma:{" "}
            <time dateTime={readOn}>{formatDay("tr", readOn)}</time>
        </>
    );
}

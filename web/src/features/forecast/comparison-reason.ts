import { useCodeLabel } from "@/ui/vocabulary";
import type { ComparisonDayData } from "./comparison-figures";

export function useComparisonReason() {
    const reasonLabel = useCodeLabel("ForecastPerformance.reasons");
    return (reason: ComparisonDayData["reason"]) =>
        reason ? reasonLabel(reason, "") : "";
}

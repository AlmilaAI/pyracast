import { useCodeLabel } from "@/ui/vocabulary";
import type { ComparisonDayData, Performance } from "./comparison-figures";

export function useComparisonReason() {
    const reasonLabel = useCodeLabel("ForecastPerformance.reasons");
    return (
        reason: ComparisonDayData["reason"],
        name: Performance["forecast_name"] = "forecast",
    ) => (reason ? reasonLabel(reason, "", { name }) : "");
}

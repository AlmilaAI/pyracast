import { useTranslations } from "next-intl";
import type { ComparisonDayData, Performance } from "./comparison-figures";

export function useComparisonReason() {
    const t = useTranslations("ForecastPerformance.reasons");
    return (
        reason: ComparisonDayData["reason"],
        name: Performance["forecast_name"] = "forecast",
    ) => (reason && t.has(reason) ? t(reason, { name }) : "");
}

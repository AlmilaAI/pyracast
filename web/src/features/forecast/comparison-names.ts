import { useTranslations } from "next-intl";
import type { Performance } from "./comparison-figures";

type ForecastName = Performance["forecast_name"];

/** What the compared forecast and the figure beside it are called. */
export function useComparisonNames() {
    const t = useTranslations("ForecastPerformance");
    return {
        forecast: (name: ForecastName) => t(`names.${name}`),
        beside: (beside: Performance["beside"]) =>
            beside === "plan_forecast" ? t("names.plan") : t("kgup"),
    };
}

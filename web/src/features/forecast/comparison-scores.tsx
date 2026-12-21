import { useTranslations } from "next-intl";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import type { ComparisonSide, PlanComparisonState } from "./comparison-figures";

export function ErrorCard({
    headingLevel,
    intervalMinutes,
    planState,
    forecastTotal,
    forecastAverage,
    planTotal,
    planAverage,
    lowerError,
}: {
    headingLevel: "h3" | "h4";
    intervalMinutes: number;
    planState: PlanComparisonState;
    forecastTotal: number | null;
    forecastAverage: number | null;
    planTotal: number | null;
    planAverage: number | null;
    lowerError: ComparisonSide | null;
}) {
    const t = useTranslations("ForecastPerformance");
    const interval = useTranslations("ForecastIntervals");
    const format = useFormat();
    const units = usePlantUnits();
    const Heading = headingLevel;
    const title = t(
        intervalMinutes === 15 ? "quarter_error_title" : "hourly_error_title",
        { unit: units.energy },
    );

    function valueCell(value: number | null) {
        return value == null ? (
            <>
                <span aria-hidden="true">{MISSING}</span>
                <span className="sr-only">{interval("data_unavailable")}</span>
            </>
        ) : (
            format.summary(value, units)
        );
    }

    return (
        <section className="comparison-score">
            <Heading>{title}</Heading>
            <table className="comparison-values comparison-error-card">
                <thead>
                    <tr>
                        <td />
                        <th scope="col">{t("total")}</th>
                        <th scope="col">{t("average")}</th>
                    </tr>
                </thead>
                <tbody>
                    <tr
                        className={
                            lowerError === "forecast"
                                ? "comparison-lower-error"
                                : undefined
                        }
                    >
                        <th scope="row">
                            {t("pyracast")}
                            {lowerError === "forecast" && (
                                <span className="sr-only">
                                    {" "}
                                    {t("lower_error")}
                                </span>
                            )}
                        </th>
                        <td>{valueCell(forecastTotal)}</td>
                        <td>{valueCell(forecastAverage)}</td>
                    </tr>
                    {planState !== "none" && (
                        <tr
                            className={
                                lowerError === "plan"
                                    ? "comparison-lower-error"
                                    : undefined
                            }
                        >
                            <th scope="row">
                                {t("plant_plan")}
                                {lowerError === "plan" && (
                                    <span className="sr-only">
                                        {" "}
                                        {t("lower_error")}
                                    </span>
                                )}
                            </th>
                            {planState === "late" ? (
                                <td colSpan={2} className="fine">
                                    {t("after_1530")}
                                </td>
                            ) : (
                                <>
                                    <td>
                                        {valueCell(
                                            planState === "paired"
                                                ? planTotal
                                                : null,
                                        )}
                                    </td>
                                    <td>
                                        {valueCell(
                                            planState === "paired"
                                                ? planAverage
                                                : null,
                                        )}
                                    </td>
                                </>
                            )}
                        </tr>
                    )}
                </tbody>
            </table>
        </section>
    );
}

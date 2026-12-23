import { useTranslations } from "next-intl";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import type { Performance } from "./comparison-figures";

type ErrorSource = Pick<
    Performance,
    | "plan_state"
    | "forecast_error_total_mwh"
    | "forecast_error_average_mwh"
    | "forecast_error_share"
    | "plan_error_total_mwh"
    | "plan_error_average_mwh"
    | "lower_error"
>;

export function MissingCell() {
    const interval = useTranslations("ForecastIntervals");
    return (
        <>
            <span aria-hidden="true">{MISSING}</span>
            <span className="sr-only">{interval("data_unavailable")}</span>
        </>
    );
}

export function ErrorCard({
    headingLevel: Heading,
    intervalMinutes,
    source,
    sameAsCompared = false,
}: {
    headingLevel: "h3" | "h4";
    intervalMinutes: number;
    source: ErrorSource;
    sameAsCompared?: boolean;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const units = usePlantUnits();
    const quarterly = intervalMinutes === 15;
    const {
        plan_state: planState,
        forecast_error_total_mwh: forecastTotal,
        forecast_error_average_mwh: forecastAverage,
        forecast_error_share: share,
        lower_error: lowerError,
    } = source;

    if (planState === "none") {
        const average = format.summaryQuantity(forecastAverage, units);
        return (
            <section className="comparison-score">
                <Heading>
                    {t(quarterly ? "quarter_error" : "hourly_error")}
                </Heading>
                <p className="comparison-error-summary">
                    {share != null
                        ? t("error_average_with_share", {
                              average,
                              share: format.percent(share, 1, 1),
                          })
                        : t("error_average", { average })}
                </p>
            </section>
        );
    }

    const cell = (value: number | null) =>
        value == null ? <MissingCell /> : format.summary(value, units);

    const row = (
        label: string,
        marked: boolean,
        total: number | null,
        average: number | null,
        late = false,
    ) => (
        <tr className={marked ? "comparison-lower-error" : undefined}>
            <th scope="row">
                {label}
                {marked && <span className="sr-only"> {t("lower_error")}</span>}
            </th>
            {late ? (
                <td colSpan={2} className="fine">
                    {t("after_1530")}
                </td>
            ) : (
                <>
                    <td>{cell(total)}</td>
                    <td>{cell(average)}</td>
                </>
            )}
        </tr>
    );

    const paired = planState === "paired";
    return (
        <section className="comparison-score">
            <Heading>
                {t(quarterly ? "quarter_error_title" : "hourly_error_title", {
                    unit: units.energy,
                })}
            </Heading>
            <table className="comparison-values comparison-error-card">
                <thead>
                    <tr>
                        <td />
                        <th scope="col">{t("total")}</th>
                        <th scope="col">{t("average")}</th>
                    </tr>
                </thead>
                <tbody>
                    {sameAsCompared ? (
                        row(
                            t("pyracast_and_plan"),
                            false,
                            forecastTotal,
                            forecastAverage,
                        )
                    ) : (
                        <>
                            {row(
                                t("pyracast"),
                                lowerError === "forecast",
                                forecastTotal,
                                forecastAverage,
                            )}
                            {row(
                                t("plant_plan"),
                                lowerError === "plan",
                                paired ? source.plan_error_total_mwh : null,
                                paired ? source.plan_error_average_mwh : null,
                                planState === "late",
                            )}
                        </>
                    )}
                </tbody>
            </table>
        </section>
    );
}

import { useLocale, useTranslations } from "next-intl";
import { shiftDay } from "@/lib/format/time";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import type { ComparisonDayData, Performance } from "./comparison-figures";
import { useComparisonNames } from "./comparison-names";

type Month = Performance["months"][number];
type Shares = Pick<
    Month,
    "forecast_error_share" | "plan_error_share" | "lower_error"
>;
type ErrorSource = Shares &
    Pick<
        Performance,
        | "forecast_name"
        | "plan_state"
        | "forecast_error_total_mwh"
        | "plan_error_total_mwh"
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
    beside,
    coverage,
}: {
    headingLevel: "h3" | "h4";
    intervalMinutes: number;
    source: ErrorSource &
        Pick<ComparisonDayData, "evidence" | "compared_intervals">;
    beside: Performance["beside"];
    coverage: string;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const units = usePlantUnits();
    const names = useComparisonNames();
    const { forecast_error_total_mwh: forecast, plan_error_total_mwh: plan } =
        source;
    const locale = useLocale();
    const evidence = source.evidence;
    const gap = evidence.gap_mwh;
    const paired =
        source.plan_state === "paired" &&
        source.compared_intervals > 0 &&
        forecast != null &&
        plan != null;
    const winner = paired && gap != null && gap > 0 ? source.lower_error : null;
    const decimals = units.summary_decimals + (units.scale === 1000 ? 3 : 0);
    const verdict =
        winner && gap != null
            ? t(evidence.per_interval ? "closer_average" : "closer", {
                  side:
                      winner === "forecast"
                          ? names.forecast(source.forecast_name)
                          : names.beside(beside),
                  gap: new Intl.NumberFormat(locale, {
                      minimumFractionDigits: decimals,
                      maximumFractionDigits: decimals,
                  }).format(gap),
              })
            : paired && gap === 0
              ? t("equal_errors")
              : null;
    const row = (
        side: "forecast" | "plan",
        label: string,
        maker: "pyracast" | "plant",
        total: number | null,
        share: number | null,
    ) => {
        const marked = winner === side && !evidence.per_interval;
        return (
            <tr className={marked ? "comparison-lower-error" : undefined}>
                <th scope="row">
                    {label}
                    {marked && (
                        <span className="sr-only"> {t("lower_error")}</span>
                    )}
                    <span className="comparison-maker"> {t(maker)}</span>
                </th>
                <td>
                    {total == null ? (
                        <MissingCell />
                    ) : (
                        format.summary(total, units)
                    )}
                </td>
                <td>
                    {share == null ? (
                        <MissingCell />
                    ) : (
                        format.percent(share, 1, 1)
                    )}
                </td>
            </tr>
        );
    };
    return (
        <section className="comparison-score">
            <p
                className={
                    "date" in source ? "fine" : "fine comparison-coverage"
                }
            >
                {coverage}
            </p>
            {verdict && (
                <p className="comparison-verdict">
                    <strong>{verdict}</strong>
                </p>
            )}
            <Heading>
                {t(
                    intervalMinutes === 15
                        ? "quarter_error_title"
                        : "hourly_error_title",
                    { unit: units.energy },
                )}
            </Heading>
            <table className="comparison-values comparison-error-card">
                <thead>
                    <tr>
                        <td />
                        <th scope="col">{t("total")}</th>
                        <th scope="col">{t("error_share")}</th>
                    </tr>
                </thead>
                <tbody>
                    {row(
                        "forecast",
                        names.forecast(source.forecast_name),
                        "pyracast",
                        forecast,
                        source.forecast_error_share,
                    )}
                    {source.plan_state !== "none" &&
                        row(
                            "plan",
                            names.beside(beside),
                            beside === "plan_forecast" ? "pyracast" : "plant",
                            plan,
                            source.plan_error_share,
                        )}
                </tbody>
            </table>
        </section>
    );
}

export function ShareCells({
    source,
    showPlan,
}: {
    source: Shares;
    showPlan: boolean;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const { forecast_error_share: forecast, plan_error_share: plan } = source;
    const cell = (side: "forecast" | "plan", share: number | null) => {
        if (share == null)
            return (
                <td>
                    <MissingCell />
                </td>
            );
        const value = format.percent(share, 1, 1);
        const marked =
            forecast != null &&
            plan != null &&
            forecast !== plan &&
            source.lower_error === side;
        return (
            <td>
                {marked ? (
                    <strong>
                        {value}
                        <span className="sr-only"> {t("lower_error")}</span>
                    </strong>
                ) : (
                    value
                )}
            </td>
        );
    };
    return (
        <>
            {cell("forecast", forecast)}
            {showPlan && cell("plan", plan)}
        </>
    );
}

export function useCoverage() {
    const t = useTranslations("ForecastPerformance");
    return (score: Month, intervalMinutes: number) => {
        const values = {
            coverage:
                score.compared_days < score.requested_days ? "partial" : "all",
            intervals:
                score.compared_intervals < score.daylight_intervals
                    ? "partial"
                    : "all",
            daylight: score.daylight_intervals,
            days: score.compared_days,
            requested: score.requested_days,
        };
        const counts =
            intervalMinutes === 15
                ? t("coverage_quarters", {
                      ...values,
                      count: score.compared_intervals,
                  })
                : t("coverage_hours", {
                      ...values,
                      hours: score.compared_intervals,
                  });
        return score.plan_state === "paired"
            ? [t("paired_coverage"), counts].join(" · ")
            : counts;
    };
}

export function ComparisonMonths({ data }: { data: Performance }) {
    const t = useTranslations("ForecastPerformance");
    const locale = useLocale();
    const coverage = useCoverage();
    const names = useComparisonNames();
    if (!data.months?.length) return null;
    const showPlan = data.plan_state !== "none";
    const month = new Intl.DateTimeFormat(locale, {
        month: "short",
        year: "numeric",
        timeZone: "UTC",
    });
    const dates = new Intl.DateTimeFormat(locale, {
        day: "numeric",
        month: "short",
        year: "numeric",
        timeZone: "UTC",
    });
    return (
        <table className="comparison-values comparison-months">
            <caption>{t("error_share")}</caption>
            <thead>
                <tr>
                    <th scope="col">{t("month")}</th>
                    <th scope="col">{names.forecast(data.forecast_name)}</th>
                    {showPlan && (
                        <th scope="col">{names.beside(data.beside)}</th>
                    )}
                </tr>
            </thead>
            <tbody>
                {data.months.map((score) => {
                    const { start_date: start, end_date: end } = score;
                    const whole =
                        start.endsWith("-01") &&
                        shiftDay(end, 1).endsWith("-01");
                    return (
                        <tr key={start}>
                            <th scope="row">
                                {whole
                                    ? month.format(new Date(start))
                                    : dates.formatRange(
                                          new Date(start),
                                          new Date(end),
                                      )}
                                <div className="fine">
                                    {coverage(
                                        score,
                                        data.comparison_interval_minutes,
                                    )}
                                </div>
                            </th>
                            <ShareCells source={score} showPlan={showPlan} />
                        </tr>
                    );
                })}
            </tbody>
        </table>
    );
}

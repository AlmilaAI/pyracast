import { useTranslations } from "next-intl";
import type { ReactNode } from "react";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import { ScrollRegion } from "@/ui/scroll-region";
import {
    closer,
    headToHead,
    hourlyErrorShare,
    hourlyScores,
    planDayCoverage,
    rangeCoverage,
    rangeTotals,
    type Closer,
    type ComparisonDayData,
    type Performance,
} from "./comparison-figures";

export function CloserValue({
    marked,
    children,
}: {
    marked: boolean;
    children: ReactNode;
}) {
    const t = useTranslations("ForecastPerformance");
    return marked ? (
        <strong>
            {children}
            <span className="sr-only"> {t("closer")}</span>
        </strong>
    ) : (
        children
    );
}

function Verdict({
    result,
    measure,
    share,
}: {
    result: Closer | null;
    measure: "hourly" | "daily" | "total";
    share?: number;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const units = usePlantUnits();
    if (!result) return null;
    const unit = measure === "hourly" ? units.power : units.energy;
    const values = {
        closer: result.kind,
        margin:
            result.kind === "equal" ? "" : format.summary(result.margin, units),
        unit,
    };
    if (share !== undefined && share >= 1) {
        return (
            <p>
                {t("hourly_verdict_share", {
                    ...values,
                    share: format.percent(share / 100, 0),
                })}
            </p>
        );
    }
    const key =
        measure === "hourly"
            ? "hourly_verdict"
            : measure === "daily"
              ? "daily_error_verdict"
              : "day_total_verdict";
    return <p>{t(key, values)}</p>;
}

function ScoreBlock({
    measure,
    forecast,
    plan,
    coverage,
    counts,
    showShare = false,
    heading: Heading,
}: {
    measure: "hourly" | "daily";
    forecast: number | null;
    plan: number | null;
    coverage: string;
    counts?: string;
    showShare?: boolean;
    heading: "h3" | "h4";
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const units = usePlantUnits();
    if (forecast == null) return null;
    const unit = measure === "hourly" ? units.power : units.energy;
    const outcome = closer(forecast, plan, units);
    const share =
        showShare && plan != null && outcome && outcome.kind !== "equal"
            ? hourlyErrorShare(outcome.margin, forecast, plan, units)
            : undefined;
    return (
        <section className="comparison-score">
            <Heading>
                {t(
                    measure === "hourly"
                        ? "hourly_error"
                        : "daylight_energy_error",
                )}
            </Heading>
            <dl className="comparison-score-values">
                <dt>{t("daily_forecast")}</dt>
                <dd>
                    <CloserValue marked={outcome?.kind === "forecast"}>
                        {format.summary(forecast, units)}
                        {"\u00a0"}
                        {unit}
                    </CloserValue>
                </dd>
                {plan != null && (
                    <>
                        <dt>{t("plant_plan")}</dt>
                        <dd>
                            <CloserValue marked={outcome?.kind === "plan"}>
                                {format.summary(plan, units)}
                                {"\u00a0"}
                                {unit}
                            </CloserValue>
                        </dd>
                    </>
                )}
            </dl>
            <Verdict result={outcome} measure={measure} share={share} />
            {counts && <p className="fine">{counts}</p>}
            <p className="fine">{coverage}</p>
        </section>
    );
}

function RangeHourlyTotals({
    totals: { forecast, plan, hours, days, requested },
    counts,
}: {
    totals: NonNullable<ReturnType<typeof rangeTotals>>;
    counts: string | undefined;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const units = usePlantUnits();
    const title = t("hourly_error_range");
    const average = closer(forecast.average, plan.average, units);
    const total = closer(forecast.total, plan.total, units);
    const coverage = rangeCoverage(hours, days, requested);
    const rows: (typeof forecast & {
        side: Exclude<Closer["kind"], "equal">;
        label: string;
    })[] = [
        { side: "forecast", label: t("daily_forecast"), ...forecast },
        { side: "plan", label: t("plant_plan"), ...plan },
    ];

    return (
        <section className="comparison-score">
            <h3>{title}</h3>
            <ScrollRegion label={title}>
                <table className="comparison-values comparison-totals comparison-range-totals">
                    <caption className="sr-only">{title}</caption>
                    <thead>
                        <tr>
                            <td />
                            <th scope="col">
                                {t("average_column", { unit: units.power })}
                            </th>
                            <th scope="col">
                                {t("total_column", { unit: units.energy })}
                            </th>
                        </tr>
                    </thead>
                    <tbody>
                        {rows.map((row) => (
                            <tr key={row.side}>
                                <th scope="row">{row.label}</th>
                                <td>
                                    <CloserValue
                                        marked={average.kind === row.side}
                                    >
                                        {format.summary(row.average, units)}
                                    </CloserValue>
                                </td>
                                <td>{format.summary(row.total, units)}</td>
                            </tr>
                        ))}
                    </tbody>
                </table>
            </ScrollRegion>
            {average.kind === "equal" ? (
                <p>
                    {t("hourly_average_tie", {
                        value: format.summary(forecast.average, units),
                        unit: units.power,
                    })}
                </p>
            ) : (
                <Verdict
                    result={average}
                    measure="hourly"
                    share={hourlyErrorShare(
                        average.margin,
                        forecast.average,
                        plan.average,
                        units,
                    )}
                />
            )}
            {total.kind !== "equal" && (
                <p>
                    {t("hourly_total_verdict", {
                        ...coverage,
                        closer: total.kind,
                        margin: format.summary(total.margin, units),
                        unit: units.energy,
                    })}
                </p>
            )}
            {counts && <p className="fine">{counts}</p>}
            {total.kind === "equal" && (
                <p className="fine">{t("compared_hours_days", coverage)}</p>
            )}
        </section>
    );
}

export function RangeScores({ data }: { data: Performance }) {
    const t = useTranslations("ForecastPerformance");
    const plan = data.plan_comparison;
    const hourly = plan && plan.compared_hour_days > 0 ? plan : null;
    const daily = plan && plan.compared_plan_days > 0 ? plan : null;
    const totals = rangeTotals(data);
    const planDays = planDayCoverage(data);
    const hours = hourly?.matched_hours ?? data.matched_hours;
    const days = hourly
        ? hourly.compared_hour_days
        : data.days.filter((day) => day.matched_hours > 0).length;
    const counts =
        hourly &&
        hourly.forecast_closer_days +
            hourly.plan_closer_days +
            hourly.equal_days >
            0
            ? t("closer_days", {
                  forecast: hourly.forecast_closer_days,
                  plan: hourly.plan_closer_days,
                  equal: hourly.equal_days,
              })
            : undefined;
    return (
        <div className="comparison-score-grid">
            {totals ? (
                <RangeHourlyTotals totals={totals} counts={counts} />
            ) : (
                (hourly || !daily) && (
                    <ScoreBlock
                        heading="h3"
                        measure="hourly"
                        forecast={
                            hourly
                                ? hourly.forecast_hourly_mae_mwh
                                : data.hourly_mae_mwh
                        }
                        plan={hourly?.plan_hourly_mae_mwh ?? null}
                        coverage={t(
                            "compared_hours_days",
                            rangeCoverage(hours, days, data.days.length),
                        )}
                        counts={counts}
                        showShare
                    />
                )
            )}
            {(daily || !hourly) && (
                <ScoreBlock
                    heading="h3"
                    measure="daily"
                    forecast={
                        daily
                            ? daily.forecast_daily_mae_mwh
                            : data.daily_mae_mwh
                    }
                    plan={daily?.plan_daily_mae_mwh ?? null}
                    coverage={
                        planDays
                            ? t("compared_days_of", planDays)
                            : t("compared_days", {
                                  count:
                                      daily?.compared_plan_days ??
                                      data.matched_days,
                              })
                    }
                />
            )}
        </div>
    );
}

function DayTotals({
    day,
    hasPlan,
}: {
    day: ComparisonDayData;
    hasPlan: boolean;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const units = usePlantUnits();
    const plan = day.plan_comparison;
    if (
        day.measured_energy_mwh == null &&
        day.predicted_energy_mwh == null &&
        plan?.planned_energy_mwh == null
    )
        return null;
    const difference = plan?.plan_error_mwh ?? null;
    const outcome = headToHead(day)
        ? closer(day.error_mwh, difference, units)
        : null;
    const title = t("day_total", { unit: units.energy });

    return (
        <section className="comparison-score">
            <h4>{title}</h4>
            <ScrollRegion label={title}>
                <table className="comparison-values comparison-totals">
                    <caption className="sr-only">{title}</caption>
                    <thead>
                        <tr>
                            <td />
                            <th scope="col">{t("total")}</th>
                            <th scope="col">{t("from_actual")}</th>
                        </tr>
                    </thead>
                    <tbody>
                        <tr>
                            <th scope="row">{t("daily_actual")}</th>
                            <td>
                                {format.summary(day.measured_energy_mwh, units)}
                            </td>
                            <td />
                        </tr>
                        <tr>
                            <th scope="row">{t("daily_forecast")}</th>
                            <td>
                                {format.summary(
                                    day.predicted_energy_mwh,
                                    units,
                                )}
                            </td>
                            <td>
                                <CloserValue
                                    marked={outcome?.kind === "forecast"}
                                >
                                    {format.signedSummary(day.error_mwh, units)}
                                </CloserValue>
                            </td>
                        </tr>
                        {hasPlan && plan && (
                            <tr>
                                <th scope="row">{t("plant_plan")}</th>
                                <td>
                                    {format.summary(
                                        plan.planned_energy_mwh,
                                        units,
                                    )}
                                </td>
                                <td>
                                    <CloserValue
                                        marked={outcome?.kind === "plan"}
                                    >
                                        {difference == null
                                            ? MISSING
                                            : format.signedSummary(
                                                  difference,
                                                  units,
                                              )}
                                    </CloserValue>
                                </td>
                            </tr>
                        )}
                    </tbody>
                </table>
            </ScrollRegion>
            <Verdict result={outcome} measure="total" />
        </section>
    );
}

export function DayScores({
    day,
    hasPlan,
}: {
    day: ComparisonDayData;
    hasPlan: boolean;
}) {
    const t = useTranslations("ForecastPerformance");
    const scores = hourlyScores(day);
    return (
        <div className="comparison-score-grid">
            <ScoreBlock
                heading="h4"
                measure="hourly"
                forecast={scores.forecast}
                plan={scores.plan}
                coverage={t("compared_hours", { count: scores.hours })}
            />
            <DayTotals day={day} hasPlan={hasPlan} />
        </div>
    );
}

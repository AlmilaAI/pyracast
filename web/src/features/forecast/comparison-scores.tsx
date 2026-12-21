import { useTranslations } from "next-intl";
import type { ReactNode } from "react";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { usePlantUnits } from "@/ui/plant-units";
import { ScrollRegion } from "@/ui/scroll-region";
import {
    headToHead,
    hourlyScores,
    planDayCoverage,
    rangeCoverage,
    rangeTotals,
    type ComparisonCloser,
    type ComparisonDayData,
    type ComparisonVerdict,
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
    showShare = false,
}: {
    result: ComparisonVerdict | null;
    measure: "hourly" | "daily" | "total";
    showShare?: boolean;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const units = usePlantUnits();
    if (!result) return null;
    const unit = measure === "hourly" ? units.power : units.energy;
    const values = {
        closer: result.closer,
        margin:
            result.closer === "equal"
                ? ""
                : format.summary(result.margin_mwh, units),
        unit,
    };
    const share =
        showShare &&
        result.closer !== "equal" &&
        result.error_reduction_percent != null &&
        result.error_reduction_percent >= 1
            ? result.error_reduction_percent
            : undefined;
    if (share !== undefined) {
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
    title,
    forecast,
    plan,
    forecastLabel,
    planLabel,
    verdict = null,
    coverage,
    counts,
    caption,
    showShare = false,
    heading: Heading,
}: {
    measure: "hourly" | "daily";
    title?: string;
    forecast: number | null;
    plan: number | null;
    forecastLabel?: string;
    planLabel?: string;
    verdict?: ComparisonVerdict | null;
    coverage: string;
    counts?: string;
    caption?: string;
    showShare?: boolean;
    heading: "h3" | "h4";
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const units = usePlantUnits();
    if (forecast == null) return null;
    const unit = measure === "hourly" ? units.power : units.energy;
    return (
        <section className="comparison-score">
            <Heading>
                {title ??
                    t(
                        measure === "hourly"
                            ? "hourly_error"
                            : "daylight_energy_error",
                    )}
            </Heading>
            <dl className="comparison-score-values">
                <dt>{forecastLabel ?? t("daily_forecast")}</dt>
                <dd>
                    <CloserValue marked={verdict?.closer === "forecast"}>
                        {format.summary(forecast, units)}
                        {"\u00a0"}
                        {unit}
                    </CloserValue>
                </dd>
                {plan != null && (
                    <>
                        <dt>{planLabel ?? t("plant_plan")}</dt>
                        <dd>
                            <CloserValue marked={verdict?.closer === "plan"}>
                                {format.summary(plan, units)}
                                {"\u00a0"}
                                {unit}
                            </CloserValue>
                        </dd>
                    </>
                )}
            </dl>
            <Verdict result={verdict} measure={measure} showShare={showShare} />
            {counts && <p className="fine">{counts}</p>}
            <p className="fine">{coverage}</p>
            {caption && <p className="fine">{caption}</p>}
        </section>
    );
}

function RangeHourlyTotals({
    totals: {
        forecast,
        plan,
        averageVerdict,
        totalVerdict,
        hours,
        days,
        requested,
    },
    counts,
    forecastLabel,
    planLabel,
}: {
    totals: NonNullable<ReturnType<typeof rangeTotals>>;
    counts: string | undefined;
    forecastLabel?: string;
    planLabel?: string;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const units = usePlantUnits();
    const title = t("hourly_error_range");
    const coverage = rangeCoverage(hours, days, requested);
    const rows: (typeof forecast & {
        side: Exclude<ComparisonCloser, "equal">;
        label: string;
    })[] = [
        {
            side: "forecast",
            label: forecastLabel ?? t("daily_forecast"),
            ...forecast,
        },
        { side: "plan", label: planLabel ?? t("plant_plan"), ...plan },
    ];
    const showAverageTieValue =
        averageVerdict?.closer === "equal" && forecast.average === plan.average;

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
                                        marked={
                                            averageVerdict?.closer === row.side
                                        }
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
            {showAverageTieValue ? (
                <p>
                    {t("hourly_average_tie", {
                        value: format.summary(forecast.average, units),
                        unit: units.power,
                    })}
                </p>
            ) : (
                <Verdict result={averageVerdict} measure="hourly" showShare />
            )}
            {totalVerdict && totalVerdict.closer !== "equal" && (
                <p>
                    {t("hourly_total_verdict", {
                        ...coverage,
                        closer: totalVerdict.closer,
                        margin: format.summary(totalVerdict.margin_mwh, units),
                        unit: units.energy,
                    })}
                </p>
            )}
            {counts && <p className="fine">{counts}</p>}
            {(!totalVerdict || totalVerdict.closer === "equal") && (
                <p className="fine">{t("compared_hours_days", coverage)}</p>
            )}
        </section>
    );
}

export function RangeScores({ data }: { data: Performance }) {
    const t = useTranslations("ForecastPerformance");
    const isQuarter = data.comparison_interval_minutes === 15;
    const plan = data.plan_comparison;
    const hourly = plan && plan.compared_hour_days > 0 ? plan : null;
    const daily = plan && plan.compared_plan_days > 0 ? plan : null;
    const totals = rangeTotals(data);
    const planDays = planDayCoverage(data);
    const intervalDays = data.days.filter(
        (day) => day.matched_intervals > 0,
    ).length;
    const hours = hourly?.matched_hours ?? data.matched_intervals;
    const days = hourly ? hourly.compared_hour_days : intervalDays;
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
    const licensedDays = data.days.filter(
        (day) => day.counted_forecasts != null,
    );
    const hasLicensed = licensedDays.length > 0;
    const allLicensed = hasLicensed && licensedDays.length === data.days.length;
    const mixedLicensed = hasLicensed && !allLicensed;
    const pairedForecastLabel = allLicensed ? t("gates.planGate") : undefined;
    const pairedPlanLabel = allLicensed ? t("gates.firstPlan") : undefined;
    const showMixedCaption =
        mixedLicensed && (totals != null || hourly != null || daily != null);
    const quarterCoverage = {
        quarters: data.matched_intervals,
        days: intervalDays,
        requested: data.days.length,
        coverage: intervalDays < data.days.length ? "partial" : "all",
    };
    return (
        <>
            {showMixedCaption && (
                <p className="fine">{t("gates.mixedRangeBasis")}</p>
            )}
            <div className="comparison-score-grid">
                {isQuarter && data.interval_mae_mw != null && (
                    <ScoreBlock
                        heading="h3"
                        measure="hourly"
                        title={t("quarter_error")}
                        forecast={data.interval_mae_mw}
                        plan={null}
                        verdict={null}
                        coverage={t("compared_quarters_days", quarterCoverage)}
                        caption={
                            totals || hourly
                                ? t("plan_compared_hourly")
                                : undefined
                        }
                    />
                )}
                {hasLicensed &&
                    !isQuarter &&
                    (totals != null || hourly != null) &&
                    data.interval_mae_mw != null && (
                        <ScoreBlock
                            heading="h3"
                            measure="hourly"
                            forecast={data.interval_mae_mw}
                            plan={null}
                            verdict={null}
                            coverage={t(
                                "compared_hours_days",
                                rangeCoverage(
                                    data.matched_intervals,
                                    intervalDays,
                                    data.days.length,
                                ),
                            )}
                        />
                    )}
                {totals ? (
                    <RangeHourlyTotals
                        totals={totals}
                        counts={counts}
                        forecastLabel={pairedForecastLabel}
                        planLabel={pairedPlanLabel}
                    />
                ) : (
                    (hourly || (!isQuarter && !daily)) && (
                        <ScoreBlock
                            heading="h3"
                            measure="hourly"
                            forecast={
                                hourly
                                    ? hourly.forecast_hourly_mae_mwh
                                    : data.interval_mae_mw
                            }
                            plan={hourly?.plan_hourly_mae_mwh ?? null}
                            forecastLabel={
                                hourly ? pairedForecastLabel : undefined
                            }
                            planLabel={hourly ? pairedPlanLabel : undefined}
                            verdict={hourly?.hourly_verdict ?? null}
                            coverage={t(
                                "compared_hours_days",
                                rangeCoverage(hours, days, data.days.length),
                            )}
                            counts={counts}
                            showShare
                        />
                    )
                )}
                {hasLicensed && daily != null && data.daily_mae_mwh != null && (
                    <ScoreBlock
                        heading="h3"
                        measure="daily"
                        forecast={data.daily_mae_mwh}
                        plan={null}
                        verdict={null}
                        coverage={t("compared_days", {
                            count: data.matched_days,
                        })}
                    />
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
                        forecastLabel={daily ? pairedForecastLabel : undefined}
                        planLabel={daily ? pairedPlanLabel : undefined}
                        verdict={daily?.daily_verdict ?? null}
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
        </>
    );
}

function DayTotals({
    day,
    hasPlan,
    timezone,
}: {
    day: ComparisonDayData;
    hasPlan: boolean;
    timezone: string;
}) {
    const t = useTranslations("ForecastPerformance");
    const format = useFormat();
    const units = usePlantUnits();
    const plan = day.plan_comparison;
    const counted = day.counted_forecasts;
    if (
        day.measured_energy_mwh == null &&
        day.predicted_energy_mwh == null &&
        plan?.planned_energy_mwh == null &&
        counted == null
    )
        return null;
    const difference = plan?.plan_error_mwh ?? null;
    const planForecastError = plan?.forecast_error_mwh ?? null;
    const outcome = headToHead(day) ? (plan?.daily_verdict ?? null) : null;
    const title = t("day_total", { unit: units.energy });

    function gateHeader(label: string, slotAt: string | null) {
        return (
            <>
                {label}
                {slotAt ? (
                    <time className="comparison-gate-meta" dateTime={slotAt}>
                        {t("gates.sourceTime", {
                            when: format.time(slotAt, timezone),
                        })}
                    </time>
                ) : (
                    <span className="comparison-gate-meta">
                        {t("gates.unavailable")}
                    </span>
                )}
            </>
        );
    }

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
                                {counted ? (
                                    format.signedSummary(day.error_mwh, units)
                                ) : (
                                    <CloserValue
                                        marked={outcome?.closer === "forecast"}
                                    >
                                        {format.signedSummary(
                                            day.error_mwh,
                                            units,
                                        )}
                                    </CloserValue>
                                )}
                            </td>
                        </tr>
                        {counted && (
                            <>
                                <tr>
                                    <th scope="row">
                                        {gateHeader(
                                            t("gates.saleGate"),
                                            counted.sale.forecast_slot_at,
                                        )}
                                    </th>
                                    <td>
                                        {format.summary(
                                            counted.sale.energy_mwh,
                                            units,
                                        )}
                                    </td>
                                    <td />
                                </tr>
                                <tr>
                                    <th scope="row">
                                        {gateHeader(
                                            t("gates.planGate"),
                                            counted.plan.forecast_slot_at,
                                        )}
                                    </th>
                                    <td>
                                        {format.summary(
                                            counted.plan.energy_mwh,
                                            units,
                                        )}
                                    </td>
                                    <td>
                                        {hasPlan && plan ? (
                                            <CloserValue
                                                marked={
                                                    outcome?.closer ===
                                                    "forecast"
                                                }
                                            >
                                                {planForecastError == null
                                                    ? MISSING
                                                    : format.signedSummary(
                                                          planForecastError,
                                                          units,
                                                      )}
                                            </CloserValue>
                                        ) : null}
                                    </td>
                                </tr>
                            </>
                        )}
                        {hasPlan && plan && (
                            <tr>
                                <th scope="row">
                                    {counted
                                        ? t("gates.firstPlan")
                                        : t("plant_plan")}
                                </th>
                                <td>
                                    {format.summary(
                                        plan.planned_energy_mwh,
                                        units,
                                    )}
                                </td>
                                <td>
                                    <CloserValue
                                        marked={outcome?.closer === "plan"}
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
    timezone,
}: {
    day: ComparisonDayData;
    hasPlan: boolean;
    timezone: string;
}) {
    const t = useTranslations("ForecastPerformance");
    const isQuarter = day.comparison_interval_minutes === 15;
    const isLicensed = day.counted_forecasts != null;
    const scores = hourlyScores(day);
    return (
        <div className="comparison-score-grid">
            {isQuarter && (
                <ScoreBlock
                    heading="h4"
                    measure="hourly"
                    title={t("quarter_error")}
                    forecast={day.interval_mae_mw}
                    plan={null}
                    coverage={t("compared_quarters", {
                        count: day.matched_intervals,
                    })}
                    caption={
                        scores.plan != null
                            ? t("plan_compared_hourly")
                            : undefined
                    }
                />
            )}
            {isLicensed && !isQuarter && scores.plan != null && (
                <ScoreBlock
                    heading="h4"
                    measure="hourly"
                    forecast={day.interval_mae_mw}
                    plan={null}
                    coverage={t("compared_hours", {
                        count: day.matched_intervals,
                    })}
                />
            )}
            {(!isQuarter || scores.plan != null) && (
                <ScoreBlock
                    heading="h4"
                    measure="hourly"
                    forecast={scores.forecast}
                    plan={scores.plan}
                    forecastLabel={
                        isLicensed && scores.plan != null
                            ? t("gates.planGate")
                            : undefined
                    }
                    planLabel={
                        isLicensed && scores.plan != null
                            ? t("gates.firstPlan")
                            : undefined
                    }
                    verdict={scores.verdict}
                    coverage={t("compared_hours", { count: scores.hours })}
                />
            )}
            <DayTotals day={day} hasPlan={hasPlan} timezone={timezone} />
        </div>
    );
}

"use client";
import { ForecastWait } from "@/features/plant/forecast-wait";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";
import type { Forecast } from "@/lib/api";
import type { Loaded } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";
import { contactEmail } from "@/lib/public-metadata";
import { ContactText } from "@/ui/contact-email";
import type { Performance } from "./comparison-figures";
import {
    ForecastIntervals,
    type ForecastInterval as Interval,
} from "./forecast-intervals";
import { PastDayHours, resolvePastDayComparison } from "./past-day-comparison";
import { ForecastChart } from "./panel/forecast-chart";
import { ForecastHeading, ForecastSummary } from "./panel/forecast-summary";
import { RetrospectiveSummary } from "./panel/retrospective-summary";
import {
    ReturnHourTrial,
    useReturnHourTrial,
    type ReturnHourTrialData,
} from "./panel/return-hour-trial";
import {
    chartIntervals,
    daylightIntervals,
    forecastIntervals,
    forecastResult,
    OTHER_FIGURE,
    quarterHourGroups,
    shownDay,
} from "./panel/model";

function ForecastMissing({
    forecast,
    afterTotal,
    pastDay,
}: {
    forecast: Forecast;
    afterTotal?: ReactNode;
    pastDay: ReturnType<typeof resolvePastDayComparison>;
}) {
    const t = useTranslations("Forecast");
    const freshness = useTranslations("Enums.Freshness");
    const format = useFormat();
    return (
        <>
            <ForecastHeading date={forecast.date}>
                {forecast.forecasts_off_since ? (
                    <p>
                        <ContactText
                            text={t("offSince", {
                                day: format.weekdayDay(
                                    forecast.forecasts_off_since,
                                    forecast.date,
                                ),
                                contact: contactEmail,
                            })}
                        />
                    </p>
                ) : forecast.forecast_reasons.length ? (
                    <ForecastWait reasons={forecast.forecast_reasons} />
                ) : (
                    <>
                        <p>{freshness("missing")}</p>
                        {forecast.readings_unavailable && (
                            <p className="fine">{t("waitUnavailable")}</p>
                        )}
                    </>
                )}
            </ForecastHeading>
            {afterTotal}
            <PastDayHours state={pastDay} />
        </>
    );
}

function trialChoiceSummary(trial: ReturnHourTrialData): string {
    const labelOf = new Map(trial.choices.map((c) => [c.value, c.label]));
    if (trial.outages.length === 1)
        return labelOf.get(trial.outages[0]!.choice) ?? "";
    return trial.outages
        .map((o) => `${o.label}: ${labelOf.get(o.choice) ?? ""}`)
        .join(", ");
}

function intervalTimeBounds(
    isQuarter: boolean,
    figure: { start?: string | null; end?: string | null },
    allRows: Interval[],
    rows: Interval[],
    hourGroups?: ReturnType<typeof quarterHourGroups>,
): Array<readonly [string, string]> {
    if (!isQuarter) return rows.map((row) => [row.start, row.end] as const);
    return [
        ...(typeof figure.start === "string" && typeof figure.end === "string"
            ? ([[figure.start, figure.end]] as const)
            : []),
        ...allRows.map((row) => [row.start, row.end] as const),
        ...(hourGroups ?? []).map((group) => [group.start, group.end] as const),
    ];
}

export function ForecastPanel({
    forecast,
    retrying = false,
    refreshing = false,
    readFailed = false,
    productionFromFiles = false,
    afterTotal,
    comparison,
    onToggleAsIssued,
    onRefresh,
}: {
    forecast: Forecast;
    retrying?: boolean;
    refreshing?: boolean;
    readFailed?: boolean;
    productionFromFiles?: boolean;
    afterTotal?: ReactNode;
    comparison?: Loaded<Performance>;
    onToggleAsIssued?: () => void;
    onRefresh?: () => void;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const day = shownDay(forecast);
    const pastDay = resolvePastDayComparison(comparison, forecast.date);
    const figure =
        day.kind === "none"
            ? null
            : day.kind === "issued"
              ? day.result
              : day.value;
    const isQuarter = figure?.resolution_minutes === 15;
    const trial = useReturnHourTrial({
        forecast,
        issued: day.kind === "issued",
        resolutionMinutes: isQuarter ? 15 : 60,
        onRefresh,
    });

    if (day.kind === "none" || !figure) {
        return (
            <ForecastMissing
                forecast={forecast}
                afterTotal={afterTotal}
                pastDay={pastDay}
            />
        );
    }

    const displayForecast: Forecast = trial.data
        ? {
              ...forecast,
              other_figure: {
                  assumption: "outage_over",
                  result: trial.data.result,
              },
          }
        : forecast;
    const intervals: Interval[] = figure.intervals ?? [];
    const allRows =
        day.kind === "issued" ? forecastIntervals(displayForecast) : intervals;
    const other =
        day.kind === "issued" ? (displayForecast.other_figure ?? null) : null;
    const otherName = trial.data
        ? t("trial")
        : other && t(OTHER_FIGURE[other.assumption]);
    const hourGroups = isQuarter
        ? quarterHourGroups(
              allRows,
              {
                  date: forecast.date,
                  timezone: forecast.timezone,
                  start: figure.start,
                  end: figure.end,
              },
              intervals,
          )
        : undefined;
    const rows = hourGroups
        ? hourGroups.flatMap((group) => group.rows)
        : chartIntervals(allRows, intervals);
    const time = format.intervals(
        forecast.timezone,
        intervalTimeBounds(isQuarter, figure, allRows, rows, hourGroups),
    );
    const resetKey = `${forecast.plant_id}|${forecast.date}|${day.kind}|${forecast.issue?.slot_at ?? ""}`;

    return (
        <>
            {day.kind === "issued" ? (
                <ForecastSummary
                    forecast={displayForecast}
                    retrying={retrying}
                    refreshing={refreshing}
                    readFailed={readFailed}
                    productionFromFiles={productionFromFiles}
                    result={forecastResult(displayForecast) ?? day.result}
                    otherName={otherName}
                    trial={
                        trial.data
                            ? {
                                  planText: trial.data.plan_column,
                                  choiceSummary: trialChoiceSummary(trial.data),
                              }
                            : null
                    }
                    trialPending={trial.pending}
                    pastDay={pastDay}
                    onToggleAsIssued={onToggleAsIssued}
                    onRefresh={onRefresh}
                    onTrialConflict={trial.retire}
                />
            ) : (
                <RetrospectiveSummary
                    date={forecast.date}
                    value={day.value}
                    rows={daylightIntervals(
                        day.value.intervals ?? [],
                        day.value.daylight,
                    )}
                    productionFromFiles={productionFromFiles}
                    pastDay={pastDay}
                />
            )}
            {trial.allowed && (
                <ReturnHourTrial
                    open={trial.open}
                    retired={trial.retired}
                    refreshing={refreshing}
                    pending={trial.pending}
                    failed={trial.failed}
                    shell={trial.shell}
                    choices={trial.choices}
                    trial={trial.data}
                    onToggle={trial.toggle}
                    onSelect={trial.select}
                    onRetry={trial.retry}
                    onRefresh={onRefresh}
                />
            )}
            {afterTotal}
            {rows.length > 0 && (
                <ForecastChart
                    rows={rows}
                    outlined={day.kind === "retrospective"}
                    quarter={isQuarter}
                    otherName={otherName}
                    time={time}
                    timezone={forecast.timezone}
                />
            )}
            <PastDayHours state={pastDay}>
                {rows.length > 0 && (
                    <ForecastIntervals
                        rows={rows}
                        hourGroups={hourGroups}
                        resetKey={resetKey}
                        otherName={otherName}
                        label={t("hourly_values")}
                        formatTime={time}
                    />
                )}
            </PastDayHours>
        </>
    );
}

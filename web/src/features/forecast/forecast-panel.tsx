"use client";
import { ForecastWait } from "@/features/plant/forecast-wait";
import { useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";
import type { ReactNode } from "react";
import type { Forecast } from "@/lib/api";
import type { Loaded } from "@/lib/api/query";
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
    chartIntervals,
    daylightIntervals,
    forecastIntervals,
    forecastResult,
    OTHER_FIGURE,
    quarterHourGroups,
    shownDay,
} from "./panel/model";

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
    const freshness = useTranslations("Enums.Freshness");
    const format = useFormat();
    const day = shownDay(forecast);
    const pastDay = resolvePastDayComparison(comparison, forecast.date);
    if (day.kind === "none")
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
    const figure = day.kind === "issued" ? day.result : day.value;
    const other =
        day.kind === "issued" ? (forecast.other_figure ?? null) : null;
    const otherName = other && t(OTHER_FIGURE[other.assumption]);
    const intervals: Interval[] = figure.intervals ?? [];
    const allRows =
        day.kind === "issued" ? forecastIntervals(forecast) : intervals;
    const isQuarter = figure.resolution_minutes === 15;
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
    const timeBounds: Array<readonly [string, string]> = isQuarter
        ? [
              ...(typeof figure.start === "string" &&
              typeof figure.end === "string"
                  ? ([[figure.start, figure.end]] as const)
                  : []),
              ...allRows.map((row) => [row.start, row.end] as const),
              ...(hourGroups ?? []).map(
                  (group) => [group.start, group.end] as const,
              ),
          ]
        : rows.map((row) => [row.start, row.end] as const);
    const time = format.intervals(forecast.timezone, timeBounds);
    const resetKey = `${forecast.plant_id}|${forecast.date}|${day.kind}|${forecast.issue?.slot_at ?? ""}`;
    return (
        <>
            {day.kind === "issued" ? (
                <ForecastSummary
                    forecast={forecast}
                    retrying={retrying}
                    refreshing={refreshing}
                    readFailed={readFailed}
                    productionFromFiles={productionFromFiles}
                    result={forecastResult(forecast) ?? day.result}
                    otherName={otherName}
                    pastDay={pastDay}
                    onToggleAsIssued={onToggleAsIssued}
                    onRefresh={onRefresh}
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

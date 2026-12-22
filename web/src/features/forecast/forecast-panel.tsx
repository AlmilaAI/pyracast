"use client";
import { ForecastNoticeLine } from "@/features/plant/forecast-notice-line";
import {
    formatForecastReason,
    sufficientFileRequest,
} from "@/features/plant/forecast-notice";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { useLocale, useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";
import { Fragment, type ReactNode } from "react";
import type { Forecast } from "@/lib/api";
import {
    ForecastIntervals,
    type ForecastInterval as Interval,
} from "./forecast-intervals";
import { ForecastChart } from "./panel/forecast-chart";
import { ForecastHeading, ForecastSummary } from "./panel/forecast-summary";
import { RetrospectiveSummary } from "./panel/retrospective-summary";
import {
    chartIntervals,
    quarterHourGroups,
    scenarioIntervals,
    shownDay,
    singleSeriesScenarioGroups,
    singleSeriesScenarioRows,
    type ScenarioNames,
} from "./panel/model";

export function ForecastPanel({
    forecast,
    retrying = false,
    productionFromFiles = false,
    afterTotal,
    afterHours,
    onToggleAsIssued,
}: {
    forecast: Forecast;
    retrying?: boolean;
    productionFromFiles?: boolean;
    afterTotal?: ReactNode;
    afterHours?: ReactNode;
    onToggleAsIssued?: () => void;
}) {
    const t = useTranslations("Forecast");
    const locale = useLocale();
    const config = useTranslations("PlantConfiguration");
    const onboarding = useTranslations("PlantOnboarding");
    const canWrite = useWorkspaceCapabilities().write;
    const freshness = useTranslations("Enums.Freshness");
    const format = useFormat();
    const day = shownDay(forecast);
    if (day.kind === "none") {
        const fileRequest = sufficientFileRequest(
            forecast.forecast_reasons,
            canWrite,
        );
        return (
            <>
                <ForecastHeading date={forecast.date}>
                    {forecast.forecast_reasons.length ? (
                        forecast.forecast_reasons.map((reason) => (
                            <Fragment key={reason.code}>
                                <ForecastNoticeLine
                                    reason={reason}
                                    text={formatForecastReason(
                                        config,
                                        onboarding,
                                        reason,
                                        {
                                            locale,
                                            canWrite,
                                            surface: "forecast",
                                        },
                                    )}
                                />
                                {reason === fileRequest && (
                                    <p className="fine">
                                        {config(
                                            "forecastNotice.production_file_length",
                                        )}
                                    </p>
                                )}
                            </Fragment>
                        ))
                    ) : (
                        <p>{freshness("missing")}</p>
                    )}
                </ForecastHeading>
                {afterTotal}
                {afterHours}
            </>
        );
    }
    const figure = day.kind === "issued" ? day.result : day.value;
    const scenario =
        day.kind === "issued" ? (forecast.outage_scenario ?? null) : null;
    const isUnknown = scenario?.status === "unknown_impact";
    const intervals: Interval[] = figure.intervals ?? [];
    const exportRows = scenarioIntervals(
        intervals,
        scenario && (scenario.result.intervals ?? []),
    );
    const allRows = scenario ? exportRows : intervals;
    const isQuarter = figure.resolution_minutes === 15;
    const rawHourGroups = isQuarter
        ? quarterHourGroups(allRows, {
              date: forecast.date,
              timezone: forecast.timezone,
              start: figure.start,
              end: figure.end,
          })
        : undefined;
    const hourGroups =
        isUnknown && rawHourGroups
            ? singleSeriesScenarioGroups(rawHourGroups)
            : rawHourGroups;
    const rows = hourGroups
        ? hourGroups.flatMap((group) => group.rows)
        : isUnknown
          ? singleSeriesScenarioRows(chartIntervals(allRows))
          : chartIntervals(allRows);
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
    // Only a full-outage estimate yields a second figure; an unknown-impact outage stays a single figure with its notice.
    const names: ScenarioNames | null =
        scenario && !isUnknown
            ? {
                  without: t("without_full_outage"),
                  with: t(
                      scenario.status === "planned"
                          ? "with_planned_outage"
                          : "with_full_outage",
                  ),
              }
            : null;
    return (
        <>
            {day.kind === "issued" ? (
                <ForecastSummary
                    forecast={forecast}
                    retrying={retrying}
                    productionFromFiles={productionFromFiles}
                    result={day.result}
                    scenario={scenario}
                    names={names}
                    rows={exportRows}
                    onToggleAsIssued={onToggleAsIssued}
                />
            ) : (
                <RetrospectiveSummary
                    date={forecast.date}
                    value={day.value}
                    rows={day.value.intervals ?? []}
                    productionFromFiles={productionFromFiles}
                />
            )}
            {afterTotal}
            {rows.length > 0 && (
                <ForecastChart
                    rows={rows}
                    outlined={day.kind === "retrospective"}
                    quarter={isQuarter}
                    names={names}
                    time={time}
                    timezone={forecast.timezone}
                />
            )}
            {rows.length > 0 && (
                <ForecastIntervals
                    rows={rows}
                    hourGroups={hourGroups}
                    resetKey={resetKey}
                    names={names}
                    label={t("hourly_values")}
                    formatTime={time}
                />
            )}
            {afterHours}
        </>
    );
}

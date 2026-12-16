"use client";
import { ForecastNoticeLine } from "@/features/plant/forecast-notice-line";
import { formatForecastReason } from "@/features/plant/forecast-notice";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { useLocale, useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";
import { useState, type ReactNode } from "react";
import type { Forecast } from "@/lib/api";
import { CheckboxField } from "@/ui/form";
import {
    ForecastIntervals,
    type ForecastInterval as Interval,
} from "./forecast-intervals";
import { ForecastBasisLine } from "./panel/forecast-basis";
import { ForecastChart } from "./panel/forecast-chart";
import { ForecastHeading, ForecastSummary } from "./panel/forecast-summary";
import { RetrospectiveSummary } from "./panel/retrospective-summary";
import {
    chartIntervals,
    scenarioIntervals,
    shownDay,
    type ScenarioNames,
} from "./panel/model";

export function ForecastPanel({
    forecast,
    afterSummary,
}: {
    forecast: Forecast;
    afterSummary?: ReactNode;
}) {
    const t = useTranslations("Forecast");
    const locale = useLocale();
    const config = useTranslations("PlantConfiguration");
    const onboarding = useTranslations("PlantOnboarding");
    const canWrite = useWorkspaceCapabilities().write;
    const intervalText = useTranslations("ForecastIntervals");
    const format = useFormat();
    const [showFullDay, setShowFullDay] = useState(false);
    const day = shownDay(forecast);
    if (day.kind === "none")
        return (
            <>
                <ForecastHeading date={forecast.date}>
                    {forecast.forecast_reasons.length ? (
                        forecast.forecast_reasons.map((reason) => (
                            <ForecastNoticeLine
                                key={reason.code}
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
                        ))
                    ) : (
                        <p>{t("no_forecast_for_this_day_yet")}</p>
                    )}
                </ForecastHeading>
                {afterSummary}
            </>
        );
    const figure = day.kind === "issued" ? day.result : day.value;
    const scenario =
        day.kind === "issued" ? (forecast.outage_scenario ?? null) : null;
    const explanation = day.kind === "issued" ? forecast : day.value;
    const affectedRows: Interval[] = scenario?.result.intervals ?? [];
    const intervals: Interval[] = figure.intervals ?? [];
    const allRows = scenarioIntervals(intervals, scenario && affectedRows);
    const rows = chartIntervals(allRows, showFullDay, figure);
    const time = format.intervals(
        forecast.timezone,
        rows.map((row) => [row.start, row.end] as const),
    );
    // An estimated scenario holds only declared full outages, so its pair of figures names the full outage.
    const names: ScenarioNames | null = !scenario
        ? null
        : scenario.status === "estimated"
          ? { without: t("without_full_outage"), with: t("with_full_outage") }
          : { without: t("normal_capacity"), with: t("with_outages_title") };
    return (
        <>
            {day.kind === "issued" ? (
                <ForecastSummary
                    forecast={forecast}
                    result={day.result}
                    scenario={scenario}
                    names={names}
                    rows={allRows}
                />
            ) : (
                <RetrospectiveSummary
                    date={forecast.date}
                    value={day.value}
                    rows={day.value.intervals ?? []}
                />
            )}
            {afterSummary}
            <CheckboxField
                label={t("show_full_day")}
                checked={showFullDay}
                onChange={setShowFullDay}
            />
            {rows.length > 0 && (
                <ForecastChart
                    rows={rows}
                    outlined={day.kind === "retrospective"}
                    names={names}
                    time={time}
                />
            )}
            <ForecastBasisLine
                basis={explanation.forecast_basis}
                state={explanation.assumed_state}
                stopped={scenario?.status === "estimated"}
            />
            {rows.length > 0 && (
                <ForecastIntervals
                    rows={rows}
                    names={names}
                    valueLabel={
                        day.kind === "retrospective"
                            ? intervalText("model_forecast")
                            : undefined
                    }
                    label={t("hourly_values")}
                    formatTime={time}
                />
            )}
        </>
    );
}

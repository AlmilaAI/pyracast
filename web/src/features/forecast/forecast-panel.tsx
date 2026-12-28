"use client";
import { ForecastWait } from "@/features/plant/forecast-wait";
import { useTranslations } from "next-intl";
import { useId, type ReactNode } from "react";
import { useFormat } from "@/lib/format/use-format";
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
import panelStyles from "./panel/forecast-panel.module.css";
import { ForecastChart } from "./panel/forecast-chart";
import { ForecastHeading, ForecastSummary } from "./panel/forecast-summary";
import { RetrospectiveSummary } from "./panel/retrospective-summary";
import {
    useReturnHourTrial,
    type ReturnHourTrialView,
} from "./panel/use-return-hour-trial";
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

function ReturnHourDisclosure({ trial }: { trial: ReturnHourTrialView }) {
    const t = useTranslations("Forecast");
    const baseId = useId();
    const panelId = `${baseId}-panel`;
    const Body = trial.Body;
    return (
        <div className={panelStyles.trial}>
            <button
                type="button"
                className={`text-button ${panelStyles.trialToggle}`}
                aria-expanded={trial.open}
                aria-controls={panelId}
                onClick={trial.toggle}
            >
                <span aria-hidden="true">{trial.open ? "▾" : "▸"}</span>{" "}
                {t("tryAnotherHour")}
            </button>
            {trial.open &&
                (Body ? (
                    <Body
                        panelId={panelId}
                        baseId={baseId}
                        loading={trial.loading}
                        failed={trial.failed}
                        states={trial.states}
                        choices={trial.choices}
                        selected={trial.selected}
                        totalMwh={trial.totalMwh}
                        onSelect={trial.select}
                        onRetry={trial.retry}
                    />
                ) : (
                    <div id={panelId}>
                        {trial.loading && (
                            <p className="fine" role="status">
                                {t("trialLoading")}
                            </p>
                        )}
                        {!trial.loading && trial.failed && (
                            <p className="fine" role="alert">
                                {t("trialFailed")}{" "}
                                <button
                                    type="button"
                                    className="text-button"
                                    onClick={trial.retry}
                                >
                                    {t("trialRetry")}
                                </button>
                            </p>
                        )}
                    </div>
                ))}
        </div>
    );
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
    const intervals: Interval[] = figure?.intervals ?? [];
    const baseRows =
        day.kind === "issued" ? forecastIntervals(forecast) : intervals;
    const isQuarter = figure?.resolution_minutes === 15;
    const trial = useReturnHourTrial({
        forecast,
        issued: day.kind === "issued",
        resolutionMinutes: isQuarter ? 15 : 60,
        baseRows,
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

    const other =
        day.kind === "issued" ? (forecast.other_figure ?? null) : null;
    const otherName = trial.summary
        ? t("trial")
        : other && t(OTHER_FIGURE[other.assumption]);
    const hourGroups = isQuarter
        ? quarterHourGroups(
              trial.rows,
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
        : chartIntervals(trial.rows, intervals);
    const time = format.intervals(
        forecast.timezone,
        intervalTimeBounds(isQuarter, figure, trial.rows, rows, hourGroups),
    );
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
                    trial={trial.summary}
                    pastDay={pastDay}
                    onToggleAsIssued={onToggleAsIssued}
                    onRefresh={onRefresh}
                    onTrialConflict={trial.invalidate}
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
            {trial.allowed && <ReturnHourDisclosure trial={trial} />}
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

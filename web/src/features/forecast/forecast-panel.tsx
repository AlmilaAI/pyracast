"use client";
import { useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import { useCallback, useState, type ReactNode } from "react";
import type { Forecast } from "@/lib/api";
import type { Loaded } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";
import { sectionUnavailable } from "@/lib/on-demand";
import { contactEmail } from "@/lib/public-metadata";
import { ContactText } from "@/ui/contact-email";
import { useExportPlant } from "@/ui/export-plant";
import type { Performance } from "./comparison-figures";
import {
    ForecastIntervals,
    type ForecastInterval as Interval,
} from "./forecast-intervals";
import { useForecastChanges } from "./forecast-changes";
import { PastDayHours, resolvePastDayComparison } from "./past-day-comparison";
import { ForecastChart } from "./panel/forecast-chart";
import { ForecastHeading, ForecastSummary } from "./panel/forecast-summary";
import { RetrospectiveSummary } from "./panel/retrospective-summary";
import "./panel/return-hour-trial.module.css";
import type {
    ReturnHourTrialData,
    ReturnHourTrialSnapshot,
} from "./panel/return-hour-trial";

const ForecastWait = dynamic(
    () =>
        import("@/features/plant/forecast-wait").then(
            (module) => module.ForecastWait,
            sectionUnavailable,
        ),
    { loading: () => null },
);

const ReturnHourTrialSection = dynamic(
    () =>
        import("./panel/return-hour-trial").then(
            (module) => module.ReturnHourTrialSection,
            sectionUnavailable,
        ),
    { loading: () => null },
);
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

function trialScopeFor(
    day: ReturnType<typeof shownDay>,
    forecast: Forecast,
    fallbackPlantId: number,
) {
    const allowed = Boolean(
        day.kind === "issued" &&
        forecast.return_hours_available &&
        forecast.other_figure?.assumption === "outage_over" &&
        forecast.forecast_update?.state !== "updating",
    );
    const scopeKey = `${forecast.plant_id ?? fallbackPlantId}|${forecast.date}|${forecast.figure_stamp ?? ""}|${forecast.forecast_update?.state ?? ""}|${forecast.other_figure?.assumption ?? ""}|${allowed ? "1" : "0"}`;
    return { allowed, scopeKey };
}

function applyTrialForecast(
    forecast: Forecast,
    trialData: ReturnHourTrialData | null,
): Forecast {
    if (!trialData) return forecast;
    return {
        ...forecast,
        other_figure: {
            assumption: "outage_over",
            result: trialData.result,
        },
    };
}

function activeTrialSummary(trialData: ReturnHourTrialData | null) {
    if (!trialData) return null;
    return {
        planText: trialData.plan_column,
        choiceSummary: trialChoiceSummary(trialData),
    };
}

function resolvePanelRows(
    day: ReturnType<typeof shownDay>,
    forecast: Forecast,
) {
    if (day.kind === "none") return null;
    const figure = day.kind === "issued" ? day.result : day.value;
    const isQuarter = figure.resolution_minutes === 15;
    const intervals: Interval[] = figure.intervals ?? [];
    const allRows =
        day.kind === "issued" ? forecastIntervals(forecast) : intervals;
    const prior = forecast.reference?.hours ?? [];
    const gaps = prior
        .filter((row) => row.delta_mwh == null)
        .map((row) => ({
            start: row.start,
            end: new Date(Date.parse(row.start) + 3600000).toISOString(),
        }));
    if (forecast.reference)
        gaps.push(...allRows.filter((row) => row.energy_mwh == null));
    const daylightGaps = daylightIntervals(gaps, figure.daylight);
    const referenceHours = new Set(
        daylightGaps.map((row) => Date.parse(row.start)),
    );
    // A positive filing outside daylight may reveal an hour shift.
    for (const row of prior) {
        if ((row.energy_mwh ?? 0) > 0)
            referenceHours.add(Date.parse(row.start));
    }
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
              referenceHours,
          )
        : undefined;
    const rows = hourGroups
        ? hourGroups.flatMap((group) => group.rows)
        : chartIntervals(allRows, intervals, referenceHours);
    return {
        day,
        figure,
        isQuarter,
        allRows,
        hourGroups,
        rows,
        hasDaylightGap: daylightGaps.length > 0,
    };
}

function ForecastPanelContent({
    day: shown,
    forecast,
    sentAt,
    retrying,
    refreshing,
    readFailed,
    productionFromFiles,
    afterTotal,
    pastDay,
    onRefresh,
    onReloadForecast,
    trialAllowed,
    trialRetired,
    activeTrial,
    onRetireTrial,
    onTrialSnapshot,
}: {
    day: ReturnType<typeof shownDay>;
    forecast: Forecast;
    sentAt: number;
    retrying: boolean;
    refreshing: boolean;
    readFailed: boolean;
    productionFromFiles: boolean;
    afterTotal?: ReactNode;
    pastDay: ReturnType<typeof resolvePastDayComparison>;
    onRefresh?: () => void;
    onReloadForecast?: () => Promise<Forecast>;
    trialAllowed: boolean;
    trialRetired: boolean;
    activeTrial: ReturnHourTrialSnapshot | null;
    onRetireTrial: () => void;
    onTrialSnapshot: (snapshot: ReturnHourTrialSnapshot) => void;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const trialData = trialRetired ? null : (activeTrial?.data ?? null);
    const displayForecast = applyTrialForecast(forecast, trialData);
    const panel = resolvePanelRows(shown, displayForecast);
    const changes = useForecastChanges(
        forecast,
        sentAt,
        panel?.hourGroups ?? panel?.rows ?? [],
        panel?.hasDaylightGap ?? false,
        onRefresh,
    );
    if (!panel) {
        return (
            <>
                {changes.line}
                <ForecastMissing
                    forecast={forecast}
                    afterTotal={afterTotal}
                    pastDay={pastDay}
                />
            </>
        );
    }
    const { day, figure, isQuarter, allRows, hourGroups, rows } = panel;
    const issued = day.kind === "issued";
    const other = issued ? (displayForecast.other_figure ?? null) : null;
    const otherName = trialData
        ? t("trial")
        : other && t(OTHER_FIGURE[other.assumption]);
    const time = format.intervals(
        forecast.timezone,
        intervalTimeBounds(isQuarter, figure, allRows, rows, hourGroups),
    );
    const resetKey = `${forecast.plant_id}|${forecast.date}|${day.kind}|${forecast.issue?.slot_at ?? ""}`;

    return (
        <>
            {issued && changes.line}
            {day.kind === "issued" ? (
                <ForecastSummary
                    forecast={displayForecast}
                    retrying={retrying}
                    refreshing={refreshing}
                    readFailed={readFailed}
                    productionFromFiles={productionFromFiles}
                    result={forecastResult(displayForecast) ?? day.result}
                    otherName={otherName}
                    trial={activeTrialSummary(trialData)}
                    trialPending={
                        trialRetired ? false : (activeTrial?.pending ?? false)
                    }
                    liveDay={changes.live}
                    liveToday={changes.today}
                    pastDay={pastDay}
                    onRefresh={onRefresh}
                    onReloadForecast={onReloadForecast}
                    onTrialConflict={trialAllowed ? onRetireTrial : undefined}
                />
            ) : (
                <RetrospectiveSummary
                    forecast={forecast}
                    value={day.value}
                    rows={daylightIntervals(
                        day.value.intervals ?? [],
                        day.value.daylight,
                    )}
                    productionFromFiles={productionFromFiles}
                    pastDay={pastDay}
                />
            )}
            {trialAllowed && (
                <ReturnHourTrialSection
                    forecast={forecast}
                    resolutionMinutes={isQuarter ? 15 : 60}
                    refreshing={refreshing}
                    retired={trialRetired}
                    onRetire={onRetireTrial}
                    onRefresh={onRefresh}
                    onSnapshot={onTrialSnapshot}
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
                        changes={changes.table}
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

export function ForecastPanel({
    forecast,
    sentAt,
    retrying = false,
    refreshing = false,
    readFailed = false,
    productionFromFiles = false,
    afterTotal,
    comparison,
    onRefresh,
    onReloadForecast,
}: {
    forecast: Forecast;
    sentAt: number;
    retrying?: boolean;
    refreshing?: boolean;
    readFailed?: boolean;
    productionFromFiles?: boolean;
    afterTotal?: ReactNode;
    comparison?: Loaded<Performance>;
    onRefresh?: () => void;
    onReloadForecast?: () => Promise<Forecast>;
}) {
    const plant = useExportPlant();
    const day = shownDay(forecast);
    const pastDay = resolvePastDayComparison(comparison, forecast.date);
    const { allowed: trialAllowed, scopeKey: trialScopeKey } = trialScopeFor(
        day,
        forecast,
        plant.id,
    );
    const [trialSnapshot, setTrialSnapshot] =
        useState<ReturnHourTrialSnapshot | null>(null);
    const [retiredScope, setRetiredScope] = useState<string | null>(null);
    const handleTrialSnapshot = useCallback(
        (next: ReturnHourTrialSnapshot) => setTrialSnapshot(next),
        [],
    );
    const handleRetireTrial = useCallback(() => {
        setRetiredScope(trialScopeKey);
    }, [trialScopeKey]);
    const trialRetired = retiredScope === trialScopeKey;
    const activeTrial =
        trialAllowed &&
        !trialRetired &&
        trialSnapshot?.scopeKey === trialScopeKey
            ? trialSnapshot
            : null;

    return (
        <ForecastPanelContent
            day={day}
            forecast={forecast}
            sentAt={sentAt}
            retrying={retrying}
            refreshing={refreshing}
            readFailed={readFailed}
            productionFromFiles={productionFromFiles}
            afterTotal={afterTotal}
            pastDay={pastDay}
            onRefresh={onRefresh}
            onReloadForecast={onReloadForecast}
            trialAllowed={trialAllowed}
            trialRetired={trialRetired}
            activeTrial={activeTrial}
            onRetireTrial={handleRetireTrial}
            onTrialSnapshot={handleTrialSnapshot}
        />
    );
}

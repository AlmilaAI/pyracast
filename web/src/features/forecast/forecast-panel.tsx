"use client";
import { useTranslations, useLocale } from "next-intl";
import dynamic from "next/dynamic";
import { lazy, Suspense, useState, useId, type ReactNode } from "react";
import type { Forecast } from "@/lib/api";
import type { Loaded } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";
import { sectionUnavailable } from "@/lib/on-demand";
import { contactEmail } from "@/lib/public-metadata";
import { ContactText } from "@/ui/contact-email";
import { useExportPlant } from "@/ui/export-plant";
import type { Performance } from "./comparison-figures";
import { SkeletonRows } from "@/ui/skeleton";
import type { ForecastInterval as Interval } from "./forecast-intervals";
import { useForecastChanges } from "./forecast-changes";
import { PastDayHours, resolvePastDayComparison } from "./past-day-comparison";
import { ForecastHeading, ForecastSummary } from "./panel/forecast-summary";
import { RetrospectiveSummary } from "./panel/retrospective-summary";
import "./panel/return-hour-trial.module.css";
import {
    useReturnHourTrial,
    type ReturnHourTrialData,
} from "./panel/use-return-hour-trial";
import { planColumn, type PlanColumn } from "./day-forecast";

const ForecastIntervals = lazy(() =>
    import("./forecast-intervals").then(
        (module) => ({ default: module.ForecastIntervals }),
        sectionUnavailable,
    ),
);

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
    return [
        ...(typeof figure.start === "string" && typeof figure.end === "string"
            ? ([[figure.start, figure.end]] as const)
            : []),
        ...(isQuarter ? allRows : rows).map(
            (row) => [row.start, row.end] as const,
        ),
        ...(hourGroups ?? []).map((group) => [group.start, group.end] as const),
    ];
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

function resolvePanelRows(
    day: ReturnType<typeof shownDay>,
    forecast: Forecast,
    plan: PlanColumn,
    trial: boolean,
) {
    if (day.kind === "none") return null;
    const figure = day.kind === "issued" ? day.result : day.value;
    const isQuarter = figure.resolution_minutes === 15;
    const intervals: Interval[] = figure.intervals ?? [];
    const allRows =
        day.kind === "issued"
            ? forecastIntervals(forecast).map((row) => ({ ...row }))
            : intervals;
    const missing = new Set(
        plan.kind === "missing"
            ? plan.slots.map((slot) => Date.parse(slot.start))
            : [],
    );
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
    for (const start of missing) referenceHours.add(start);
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
                  ...(day.kind === "issued"
                      ? {}
                      : { start: figure.start, end: figure.end }),
              },
              intervals,
              referenceHours,
          )
        : undefined;
    const rows = hourGroups
        ? hourGroups.flatMap((group) => group.rows)
        : chartIntervals(allRows, intervals, referenceHours);
    for (const row of hourGroups ?? rows) {
        if (!missing.has(Date.parse(row.start))) continue;
        if (trial) row.other_energy_mwh = null;
        else row.energy_mwh = null;
    }
    return {
        missing,
        day,
        figure,
        isQuarter,
        allRows,
        hourGroups,
        rows,
        hasDaylightGap: daylightGaps.length > 0 || (!trial && missing.size > 0),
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
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const plant = useExportPlant();
    const locale = useLocale();
    const trial = useReturnHourTrial({
        forecast,
        issued: shown.kind === "issued",
        resolutionMinutes: forecast.result?.resolution_minutes === 15 ? 15 : 60,
        onRefresh,
    });
    const [table, setTable] = useState<HTMLTableElement | null>(null);
    const loadingId = useId();
    const trialData = trial.data;
    const plan: PlanColumn =
        shown.kind === "issued"
            ? planColumn(
                  forecast,
                  plant.displayUnits,
                  locale,
                  trialData ?? undefined,
              )
            : { kind: "unavailable" };
    const displayForecast = applyTrialForecast(forecast, trialData);
    const panel = resolvePanelRows(shown, displayForecast, plan, !!trialData);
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
                    plan={plan}
                    trial={trialData ? trialChoiceSummary(trialData) : null}
                    trialPending={trial.pending}
                    trialUnavailable={trial.failed}
                    retired={trial.retired}
                    loadingId={loadingId}
                    formatTime={time}
                    canJump={!!table}
                    choices={trial.open ? trial.choices : null}
                    pastDay={pastDay}
                    onRefresh={onRefresh}
                    onTrialConflict={trial.allowed ? trial.retire : undefined}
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
            {trial.allowed && (
                <ReturnHourTrialSection
                    {...trial}
                    loadingId={loadingId}
                    refreshing={refreshing}
                    onRefresh={onRefresh}
                />
            )}
            {afterTotal}
            {rows.length > 0 ? (
                <Suspense fallback={<SkeletonRows variant="forecast-row" />}>
                    <ForecastIntervals
                        tableRef={setTable}
                        missingHours={panel.missing}
                        trial={!!trialData}
                        changes={changes.table}
                        rows={rows}
                        hourGroups={hourGroups}
                        resetKey={resetKey}
                        otherName={otherName}
                        label={t("hourly_values")}
                        formatTime={time}
                        pastDay={pastDay}
                        outlined={day.kind === "retrospective"}
                        timezone={forecast.timezone}
                    />
                </Suspense>
            ) : (
                <PastDayHours state={pastDay} />
            )}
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
}) {
    const day = shownDay(forecast);
    const pastDay = resolvePastDayComparison(comparison, forecast.date);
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
        />
    );
}

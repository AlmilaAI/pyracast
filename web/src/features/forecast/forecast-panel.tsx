"use client";
import { useLocale, useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import { useCallback, useEffect, useState, type ReactNode } from "react";
import type { Forecast } from "@/lib/api";
import type { Loaded } from "@/lib/api/query";
import { fromPlantDay, plantDay, shiftDay } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { sectionUnavailable } from "@/lib/on-demand";
import { contactEmail } from "@/lib/public-metadata";
import { routes } from "@/lib/routes";
import { AppLink } from "@/ui/app-link";
import { ContactText } from "@/ui/contact-email";
import { useExportPlant } from "@/ui/export-plant";
import { PlantUnits, usePlantUnits } from "@/ui/plant-units";
import { Notice, ReadFailed, RefreshFailed } from "@/ui/ui";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import type { Performance } from "./comparison-figures";
import { useComparisonReason } from "./comparison-reason";
import { planColumn } from "./day-forecast";
import {
    type DeadlineItem,
    useBuiltDeadlines,
    useDeadlineClock,
} from "./forecast-changes";
import { ForecastIntervals, WideAlignedTable } from "./forecast-intervals";
import { ForecastChart } from "./panel/forecast-chart";
import styles from "./panel/forecast-day-view.module.css";
import {
    ForecastExport,
    ForecastHeading,
    ForecastSummary,
    UnifiedFigures,
} from "./panel/forecast-summary";
import {
    buildUnifiedDayModel,
    type UnifiedDayModel,
} from "./panel/hourly-model";
import {
    daylightIntervals,
    forecastResult,
    OTHER_FIGURE,
    shownDay,
} from "./panel/model";
import { RetrospectiveSummary } from "./panel/retrospective-summary";
import "./panel/return-hour-trial.module.css";
import type {
    ReturnHourTrialData,
    ReturnHourTrialSnapshot,
} from "./panel/return-hour-trial";
import { resolvePastDayComparison } from "./past-day-comparison";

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

function useIsWide() {
    const [wide, setWide] = useState(false);
    useEffect(() => {
        const mq = window.matchMedia("(min-width: 1140px)");
        const sync = () => setWide(mq.matches);
        sync();
        mq.addEventListener("change", sync);
        return () => mq.removeEventListener("change", sync);
    }, []);
    return wide;
}

function trialChoiceSummary(trial: ReturnHourTrialData): string {
    const labelOf = new Map(trial.choices.map((c) => [c.value, c.label]));
    if (trial.outages.length === 1)
        return labelOf.get(trial.outages[0]!.choice) ?? "";
    return trial.outages
        .map((o) => `${o.label}: ${labelOf.get(o.choice) ?? ""}`)
        .join(", ");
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

function MobileBottomActions({
    forecast,
    today,
    now,
    result,
    trial,
    trialPending,
    onRefresh,
    onTrialConflict,
}: {
    forecast: Forecast;
    today: string;
    now: number;
    result: NonNullable<ReturnType<typeof forecastResult>>;
    trial: ReturnType<typeof activeTrialSummary>;
    trialPending: boolean;
    onRefresh?: () => void;
    onTrialConflict?: () => void;
}) {
    const t = useTranslations("Forecast");
    const locale = useLocale();
    const plant = useExportPlant();
    const kgupEligible =
        forecast.kgup_eligible ?? plant.displayUnits.regime !== "unlicensed";
    const showCopyPlan = forecast.date > today && kgupEligible;
    const planMs = forecast.plan_deadlines
        ? Date.parse(forecast.plan_deadlines.plan)
        : Infinity;
    const beforeGate = showCopyPlan && now < planMs;
    const [copied, setCopied] = useState(false);

    if (beforeGate) return null;

    const plan = showCopyPlan
        ? trial
            ? trial.planText
            : planColumn(forecast, plant.displayUnits, locale)
        : null;

    async function copy() {
        if (plan == null || trialPending) return;
        try {
            await navigator.clipboard.writeText(plan);
            setCopied(true);
        } catch {
            setCopied(false);
        }
    }

    return (
        <div className={styles.actionsMobileBottom}>
            {showCopyPlan && (
                <button
                    type="button"
                    className="button secondary"
                    disabled={trialPending || plan == null}
                    onClick={() => void copy()}
                >
                    {t(trial || trialPending ? "copyTrialPlan" : "copyPlan")}
                </button>
            )}
            <ForecastExport
                forecast={forecast}
                result={result}
                disabled={false}
                onRefresh={onRefresh}
                onConflict={onTrialConflict}
            />
            {copied && (
                <span className="sr-only" role="status">
                    {t("planCopied", { day: forecast.date })}
                </span>
            )}
        </div>
    );
}

function PanelFooter({
    date,
    isPast,
    onOpenExport,
}: {
    date: string;
    isPast: boolean;
    onOpenExport?: () => void;
}) {
    const t = useTranslations("Forecast");
    const tw = useTranslations("PlantWorkspace");
    const plant = useExportPlant();
    const { manage, propose } = useWorkspaceCapabilities();
    return (
        <div className={styles.footerLinks}>
            {!isPast && (manage || propose) && (
                <AppLink
                    className={styles.textLink}
                    href={routes.plant(
                        plant.tenantId,
                        plant.regionId,
                        "outages",
                    )}
                >
                    {t("addPlannedOutage")}
                </AppLink>
            )}
            {isPast && (
                <AppLink
                    className={styles.textLink}
                    href={routes.plant(
                        plant.tenantId,
                        plant.regionId,
                        "production",
                        {
                            view: "comparison",
                            start: date,
                            end: date,
                        },
                    )}
                >
                    {tw("openComparison")}
                </AppLink>
            )}
            {onOpenExport && (
                <button
                    type="button"
                    className={`${styles.textLink} ${styles.mobileExportTrigger}`}
                    onClick={onOpenExport}
                >
                    {tw("exportData")}
                </button>
            )}
        </div>
    );
}

function extractHourStarts(forecast: Forecast): number[] {
    const figure = forecastResult(forecast) ?? forecast.retrospective;
    if (!figure?.intervals?.length) return [];
    const seen = new Set<number>();
    const starts: number[] = [];
    for (const row of figure.intervals) {
        const ms = Date.parse(row.start);
        const hourMs = Math.floor(ms / 3_600_000) * 3_600_000;
        if (Number.isFinite(hourMs) && !seen.has(hourMs)) {
            seen.add(hourMs);
            starts.push(hourMs);
        }
    }
    return starts;
}

function UnifiedDayBody({
    model,
    otherName,
    timezone,
    resetKey,
    focusedStart,
    wide,
}: {
    model: UnifiedDayModel;
    otherName: string | null;
    timezone: string;
    resetKey: string;
    focusedStart: string | null;
    wide: boolean;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    if (!model.rows.length) return null;
    const allBounds: Array<readonly [string, string]> = [
        ...model.rows.map((row) => [row.start, row.end] as const),
        ...model.rows.flatMap((row) =>
            (row.quarters ?? []).map((q) => [q.start, q.end] as const),
        ),
        ...model.rows.flatMap((row) =>
            (row.pastQuarters ?? []).map((q) => [q.start, q.end] as const),
        ),
    ];
    const time = format.intervals(timezone, allBounds);
    const useWideAligned = wide && !model.isQuarter;
    return (
        <>
            <ForecastChart
                model={model}
                otherName={otherName}
                time={time}
                timezone={timezone}
                wideAligned={useWideAligned}
            />
            {useWideAligned ? (
                <WideAlignedTable
                    model={model}
                    otherName={otherName}
                    formatTime={time}
                    focusedStart={focusedStart}
                    label={t("hourly_values")}
                />
            ) : (
                <ForecastIntervals
                    model={model}
                    resetKey={resetKey}
                    otherName={otherName}
                    label={t("hourly_values")}
                    formatTime={time}
                    focusedStart={focusedStart}
                />
            )}
        </>
    );
}

function MissingForecastView({
    forecast,
    today,
    isPast,
    deadlines,
    pastDay,
    model,
    resetKey,
    focusedStart,
    wide,
    afterTotal,
    onJumpToHour,
    onOpenExport,
}: {
    forecast: Forecast;
    today: string;
    isPast: boolean;
    deadlines: DeadlineItem[];
    pastDay: ReturnType<typeof resolvePastDayComparison>;
    model: UnifiedDayModel | null;
    resetKey: string;
    focusedStart: string | null;
    wide: boolean;
    afterTotal?: ReactNode;
    onJumpToHour: (start: string) => void;
    onOpenExport?: () => void;
}) {
    const t = useTranslations("Forecast");
    const pf = useTranslations("ForecastPerformance");
    const freshness = useTranslations("Enums.Freshness");
    const format = useFormat();
    const reasonText = useComparisonReason();

    if (pastDay.kind === "loading") {
        return (
            <>
                <ForecastHeading
                    date={forecast.date}
                    today={today}
                    deadlines={deadlines}
                />
                <p role="status">{pf("loading_performance")}</p>
            </>
        );
    }
    if (model && model.mode === "past_output" && pastDay.kind === "hours") {
        const pastReason = reasonText(pastDay.reason);
        return (
            <PlantUnits value={pastDay.data.display_units}>
                <ForecastHeading date={forecast.date} today={today} />
                <RefreshFailed resource={pastDay.resource} />
                {pastReason && <Notice>{pastReason}</Notice>}
                <UnifiedFigures
                    model={model}
                    timezone={forecast.timezone}
                    onJumpToHour={onJumpToHour}
                />
                <UnifiedDayBody
                    model={model}
                    otherName={null}
                    timezone={forecast.timezone}
                    resetKey={resetKey}
                    focusedStart={focusedStart}
                    wide={wide}
                />
                <PanelFooter
                    date={forecast.date}
                    isPast={isPast}
                    onOpenExport={onOpenExport}
                />
            </PlantUnits>
        );
    }
    const noHoursReason =
        pastDay.kind === "no_hours" ? reasonText(pastDay.reason) : null;
    return (
        <>
            <ForecastHeading
                date={forecast.date}
                today={today}
                deadlines={deadlines}
            >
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
            {pastDay.kind === "failed" && (
                <ReadFailed resource={pastDay.resource} />
            )}
            {noHoursReason && <Notice>{noHoursReason}</Notice>}
            {afterTotal}
            <PanelFooter
                date={forecast.date}
                isPast={isPast}
                onOpenExport={onOpenExport}
            />
        </>
    );
}

function PastDayBanners({
    pastDay,
}: {
    pastDay: ReturnType<typeof resolvePastDayComparison>;
}) {
    const reasonText = useComparisonReason();
    const pastNotice =
        pastDay.kind === "hours" || pastDay.kind === "no_hours"
            ? reasonText(pastDay.reason)
            : null;
    return (
        <>
            {pastDay.kind === "hours" && (
                <RefreshFailed resource={pastDay.resource} />
            )}
            {pastDay.kind === "failed" && (
                <ReadFailed resource={pastDay.resource} />
            )}
            {pastNotice && <Notice>{pastNotice}</Notice>}
        </>
    );
}

function LoadedForecastView({
    shown,
    forecast,
    displayForecast,
    model,
    today,
    now,
    isPast,
    deadlines,
    retrying,
    refreshing,
    readFailed,
    productionFromFiles,
    pastDay,
    trialAllowed,
    trialRetired,
    activeTrial,
    resetKey,
    focusedStart,
    wide,
    afterTotal,
    onJumpToHour,
    onRetireTrial,
    onTrialSnapshot,
    onRefresh,
    onOpenExport,
}: {
    shown: Exclude<ReturnType<typeof shownDay>, { kind: "none" }>;
    forecast: Forecast;
    displayForecast: Forecast;
    model: UnifiedDayModel | null;
    today: string;
    now: number;
    isPast: boolean;
    deadlines: DeadlineItem[];
    retrying: boolean;
    refreshing: boolean;
    readFailed: boolean;
    productionFromFiles: boolean;
    pastDay: ReturnType<typeof resolvePastDayComparison>;
    trialAllowed: boolean;
    trialRetired: boolean;
    activeTrial: ReturnHourTrialSnapshot | null;
    resetKey: string;
    focusedStart: string | null;
    wide: boolean;
    afterTotal?: ReactNode;
    onJumpToHour: (start: string) => void;
    onRetireTrial: () => void;
    onTrialSnapshot: (snapshot: ReturnHourTrialSnapshot) => void;
    onRefresh?: () => void;
    onOpenExport?: () => void;
}) {
    const t = useTranslations("Forecast");
    const pf = useTranslations("ForecastPerformance");
    const trialData = trialRetired ? null : (activeTrial?.data ?? null);
    const other =
        shown.kind === "issued" ? (displayForecast.other_figure ?? null) : null;
    const otherName =
        model?.mode === "past_output"
            ? null
            : trialData
              ? t("trial")
              : other && t(OTHER_FIGURE[other.assumption]);
    const activeResult =
        shown.kind === "issued"
            ? (forecastResult(displayForecast) ?? shown.result)
            : null;
    const isQuarter =
        (shown.kind === "issued"
            ? shown.result.resolution_minutes
            : shown.value.resolution_minutes) === 15;
    const trialPending = trialRetired ? false : (activeTrial?.pending ?? false);
    const onTrialConflict = trialAllowed ? onRetireTrial : undefined;

    const bodyContent = (
        <>
            {activeResult ? (
                <ForecastSummary
                    forecast={displayForecast}
                    model={model}
                    today={today}
                    now={now}
                    deadlines={deadlines}
                    retrying={retrying}
                    refreshing={refreshing}
                    readFailed={readFailed}
                    productionFromFiles={productionFromFiles}
                    result={activeResult}
                    otherName={otherName}
                    trial={activeTrialSummary(trialData)}
                    trialPending={trialPending}
                    pastDay={pastDay}
                    onRefresh={onRefresh}
                    onTrialConflict={onTrialConflict}
                    onJumpToHour={onJumpToHour}
                />
            ) : (
                shown.kind === "retrospective" && (
                    <RetrospectiveSummary
                        forecast={forecast}
                        model={model}
                        today={today}
                        value={shown.value}
                        rows={daylightIntervals(
                            shown.value.intervals ?? [],
                            shown.value.daylight,
                        )}
                        productionFromFiles={productionFromFiles}
                        pastDay={pastDay}
                    />
                )
            )}
            <PastDayBanners pastDay={pastDay} />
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
            {pastDay.kind === "loading" ? (
                <p role="status">{pf("loading_performance")}</p>
            ) : (
                model && (
                    <UnifiedDayBody
                        model={model}
                        otherName={otherName}
                        timezone={forecast.timezone}
                        resetKey={resetKey}
                        focusedStart={focusedStart}
                        wide={wide}
                    />
                )
            )}
            {activeResult && (
                <MobileBottomActions
                    forecast={displayForecast}
                    today={today}
                    now={now}
                    result={activeResult}
                    trial={activeTrialSummary(trialData)}
                    trialPending={trialPending}
                    onRefresh={onRefresh}
                    onTrialConflict={onTrialConflict}
                />
            )}
            <PanelFooter
                date={forecast.date}
                isPast={isPast}
                onOpenExport={onOpenExport}
            />
        </>
    );

    return pastDay.kind === "hours" ? (
        <PlantUnits value={pastDay.data.display_units}>
            {bodyContent}
        </PlantUnits>
    ) : (
        bodyContent
    );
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
    onOpenExport,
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
    onOpenExport?: () => void;
    trialAllowed: boolean;
    trialRetired: boolean;
    activeTrial: ReturnHourTrialSnapshot | null;
    onRetireTrial: () => void;
    onTrialSnapshot: (snapshot: ReturnHourTrialSnapshot) => void;
}) {
    const t = useTranslations("Forecast");
    const plantUnits = usePlantUnits();
    const wide = useIsWide();
    const [focusedStart, setFocusedStart] = useState<string | null>(null);

    const trialData = trialRetired ? null : (activeTrial?.data ?? null);
    const displayForecast = applyTrialForecast(forecast, trialData);
    const rawStarts = extractHourStarts(displayForecast);
    const gates = displayForecast.plan_deadlines;
    const zone = displayForecast.timezone;
    const expires =
        gates || !displayForecast.date
            ? 0
            : Date.parse(
                  fromPlantDay(shiftDay(displayForecast.date, 1), zone) ?? "",
              );
    const now = useDeadlineClock(
        displayForecast.as_of,
        sentAt,
        gates,
        expires,
        onRefresh,
        rawStarts,
    );
    const today = plantDay(zone, 0, new Date(now));
    const live =
        Boolean(displayForecast.date) &&
        displayForecast.date >= today &&
        displayForecast.date <= plantDay(zone, 1, new Date(now));
    const isPast =
        Boolean(displayForecast.date) && displayForecast.date < today;
    const units =
        pastDay.kind === "hours" ? pastDay.data.display_units : plantUnits;

    const model = buildUnifiedDayModel({
        forecast: displayForecast,
        today,
        now,
        units,
        labels: {
            forecast: t("forecast"),
            currentForecast: t("currentForecast"),
            kgupForecast: t("kgupForecast"),
            kgup: t("kgup"),
            kgupShort: t("kgupShort"),
            output: t("output"),
            publishedSource: t("publishedSource"),
            confirmedSource: t("confirmedSource"),
            deadline1530: t("deadline1530"),
            yesterday1530: t("yesterday1530"),
            sameAsKgupForecast: t("sameAsKgupForecast"),
            sameAsKgup: t("sameAsKgup"),
            outageShort: t("outageShort"),
        },
        pastDayData: pastDay.kind === "hours" ? pastDay.day : null,
        pastIntervalMinutes:
            pastDay.kind === "hours"
                ? pastDay.data.comparison_interval_minutes
                : 60,
    });

    const shownDeadlines = useBuiltDeadlines({
        enabled: live,
        gates,
        now,
        hourStarts: model ? model.rows.map((r) => r.startMs) : rawStarts,
        zone,
    });

    const resetKey = `${forecast.plant_id}|${forecast.date}|${shown.kind}|${forecast.issue?.slot_at ?? ""}`;

    if (shown.kind === "none") {
        return (
            <MissingForecastView
                forecast={forecast}
                today={today}
                isPast={isPast}
                deadlines={shownDeadlines}
                pastDay={pastDay}
                model={model}
                resetKey={resetKey}
                focusedStart={focusedStart}
                wide={wide}
                afterTotal={afterTotal}
                onJumpToHour={setFocusedStart}
                onOpenExport={onOpenExport}
            />
        );
    }

    return (
        <LoadedForecastView
            shown={shown}
            forecast={forecast}
            displayForecast={displayForecast}
            model={model}
            today={today}
            now={now}
            isPast={isPast}
            deadlines={shownDeadlines}
            retrying={retrying}
            refreshing={refreshing}
            readFailed={readFailed}
            productionFromFiles={productionFromFiles}
            pastDay={pastDay}
            trialAllowed={trialAllowed}
            trialRetired={trialRetired}
            activeTrial={activeTrial}
            resetKey={resetKey}
            focusedStart={focusedStart}
            wide={wide}
            afterTotal={afterTotal}
            onJumpToHour={setFocusedStart}
            onRetireTrial={onRetireTrial}
            onTrialSnapshot={onTrialSnapshot}
            onRefresh={onRefresh}
            onOpenExport={onOpenExport}
        />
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
    onOpenExport,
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
    onOpenExport?: () => void;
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
            onOpenExport={onOpenExport}
            trialAllowed={trialAllowed}
            trialRetired={trialRetired}
            activeTrial={activeTrial}
            onRetireTrial={handleRetireTrial}
            onTrialSnapshot={handleTrialSnapshot}
        />
    );
}

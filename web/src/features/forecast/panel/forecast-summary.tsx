"use client";
import { useLocale, useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import { useEffect, useRef, useState, type ReactNode } from "react";
import type { Forecast } from "@/lib/api";
import { apiUrl } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import { useOwner } from "@/lib/api/query";
import { useOffline } from "@/lib/connection";
import { forecastExportFilename } from "@/lib/exports";
import { sectionUnavailable } from "@/lib/on-demand";
import { downloadServerWorkbook } from "@/lib/server-export";
import { AppLink } from "@/ui/app-link";
import { useExportPlant } from "@/ui/export-plant";
import { plantDay, throughDay } from "@/lib/format/time";
import { routes } from "@/lib/routes";
import { Notice, Tag } from "@/ui/ui";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import type { PastDayComparison } from "../past-day-comparison";
import { ProvisionalForecastNotice } from "../provisional-forecast";
import { useFormat } from "@/lib/format/use-format";
import { needsLongerFile, planColumn } from "../day-forecast";
import "./day-outages.module.css";
import { DayFigureNotice, DayTotals } from "./day-total";

const DayOutages = dynamic(
    () =>
        import("./day-outages").then(
            (module) => module.DayOutages,
            sectionUnavailable,
        ),
    { loading: () => null },
);
import { AssumedPlantState } from "./forecast-basis";
import { LatestUsableProductionNotice } from "./latest-usable-production";

const OldProductionRecordNotice = dynamic(
    () =>
        import("./old-production-record").then(
            (module) => module.OldProductionRecordNotice,
            sectionUnavailable,
        ),
    { loading: () => null },
);
const ProductionAbovePower = dynamic(
    () =>
        import("@/features/plant/production-above-power").then(
            (module) => module.ProductionAbovePower,
            sectionUnavailable,
        ),
    { loading: () => null },
);
const FiledPlanDialog = dynamic(
    () =>
        import("./filed-plan-dialog").then(
            (module) => module.FiledPlanDialog,
            sectionUnavailable,
        ),
    { loading: () => null },
);
import { canShowFiledPlanAction } from "./filed-plan-eligibility";
import type { FiledPlanOpenInput, FiledPlanStatus } from "./filed-plan-model";
import {
    dayFigure,
    selectedFigureQuery,
    forecastDataLine,
    forecastUpdateState,
    shownForecastTime,
    shownUpdateTime,
    stoppedDay,
    summaryTotals,
    unknownScenarioIncident,
    type ForecastResult,
} from "./model";

const forecastExportPath =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/forecast/export/";

function ForecastExport({
    forecast,
    result,
    disabled,
    onRefresh,
    onConflict,
}: {
    forecast: Forecast;
    result: ForecastResult;
    disabled: boolean;
    onRefresh?: () => void;
    onConflict?: () => void;
}) {
    const t = useTranslations("Forecast");
    const dl = useTranslations("ExportDownload");
    const locale = useLocale();
    const plant = useExportPlant();
    const scopeKey = `${forecast.plant_id ?? plant.id}|${forecast.date}`;
    const stampKey = `${scopeKey}|${forecast.figure_stamp ?? ""}`;
    const [status, setStatus] = useState<{
        scopeKey: string;
        stampKey: string;
        kind: "idle" | "preparing" | "changed" | "failed";
    }>({ scopeKey, stampKey, kind: "idle" });
    const state =
        status.scopeKey !== scopeKey ||
        (status.kind !== "changed" && status.stampKey !== stampKey)
            ? "idle"
            : status.kind;
    const currentKey = useRef(stampKey);
    useEffect(() => {
        currentKey.current = stampKey;
    }, [stampKey]);
    const runningKey = useRef<string | null>(null);

    async function download() {
        if (disabled || runningKey.current === stampKey) return;
        const requestKey = stampKey;
        const mark = (kind: "idle" | "preparing" | "changed" | "failed") =>
            setStatus({ scopeKey, stampKey: requestKey, kind });
        runningKey.current = requestKey;
        mark("preparing");
        try {
            const url = apiUrl(forecastExportPath, {
                path: {
                    tenant_id: plant.tenantId,
                    region_id: plant.regionId,
                    plant_id: forecast.plant_id ?? plant.id,
                },
                query: selectedFigureQuery(
                    forecast,
                    result.resolution_minutes === 15 ? 15 : 60,
                ),
            });
            const fallback = forecastExportFilename(
                plant,
                forecast.date,
                t("generation_file"),
                shownUpdateTime(forecast) ?? shownForecastTime(forecast),
            );
            await downloadServerWorkbook(url, locale, fallback);
            if (currentKey.current === requestKey) mark("idle");
        } catch (error) {
            if (currentKey.current !== requestKey) return;
            if (error instanceof ApiError && error.status === 409) {
                mark("changed");
                onConflict?.();
                onRefresh?.();
            } else {
                mark("failed");
            }
        } finally {
            if (runningKey.current === requestKey) runningKey.current = null;
        }
    }

    return (
        <>
            <button
                type="button"
                className="button secondary"
                disabled={disabled || state === "preparing"}
                onClick={() => void download()}
            >
                {dl("download")}
            </button>
            {(state === "failed" || state === "changed") && (
                <p role="alert">{dl(state)}</p>
            )}
        </>
    );
}

export function ForecastHeading({
    date,
    children,
    actions,
}: {
    date: string;
    children?: ReactNode;
    actions?: ReactNode;
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const plant = useExportPlant();
    const today = plantDay(plant.timezone);
    const day = date ? format.weekdayDay(date) : "";
    const dayLabel = !date
        ? ""
        : date === plantDay(plant.timezone, 1)
          ? t("dayTomorrow", { day })
          : date === today
            ? t("dayToday", { day })
            : date === plantDay(plant.timezone, -1)
              ? t("dayYesterday", { day })
              : format.weekdayDay(date, today);
    return (
        <div className="section-heading forecast-heading">
            <div>
                <h2>{t("electrical_generation")}</h2>
                <p className="fine">{dayLabel}</p>
                {children}
            </div>
            {actions}
        </div>
    );
}

type ActiveTrialSummary = {
    planText: string | null;
    choiceSummary: string;
};

export function ForecastSummary({
    forecast,
    retrying = false,
    refreshing = false,
    readFailed = false,
    productionFromFiles = false,
    result,
    otherName,
    trial = null,
    trialPending = false,
    liveDay = false,
    liveToday,
    pastDay,
    onRefresh,
    onReloadForecast,
    onTrialConflict,
}: {
    forecast: Forecast;
    retrying?: boolean;
    refreshing?: boolean;
    readFailed?: boolean;
    productionFromFiles?: boolean;
    result: ForecastResult;
    otherName: string | null;
    trial?: ActiveTrialSummary | null;
    trialPending?: boolean;
    liveDay?: boolean;
    liveToday?: string;
    pastDay?: PastDayComparison;
    onRefresh?: () => void;
    onReloadForecast?: () => Promise<Forecast>;
    onTrialConflict?: () => void;
}) {
    const t = useTranslations("Forecast");
    const tFiled = useTranslations("FiledPlan");
    const freshness = useTranslations("Enums.Freshness");
    const locale = useLocale();
    const format = useFormat();
    const owner = useOwner();
    const plant = useExportPlant();
    const { keep, manage, propose } = useWorkspaceCapabilities();
    const filedPlanButtonRef = useRef<HTMLButtonElement>(null);
    const mountedRef = useRef(true);
    const refreshSeqRef = useRef(0);
    useEffect(() => {
        mountedRef.current = true;
        return () => {
            mountedRef.current = false;
        };
    }, []);
    const figure = dayFigure(result);
    const scenario = forecast.outage_scenario ?? null;
    const stopped = stoppedDay(forecast) !== null;
    const state =
        stopped && figure.energy === 0 ? null : forecast.assumed_state;
    const other = forecast.other_figure ?? null;
    const otherFigure = dayFigure(other?.result);
    const today = liveToday ?? plantDay(plant.timezone);
    const isPast = forecast.date < today;
    const plantId = forecast.plant_id ?? plant.id;
    const contextKey = `${owner}|${plant.tenantId}|${plant.regionId}|${plantId}|${forecast.date}`;
    const showCopyPlan =
        forecast.date > today && plant.displayUnits.regime !== "unlicensed";
    const showFiledPlan = canShowFiledPlanAction({
        date: forecast.date,
        live: liveDay,
        issued: true,
        hasPlanDeadlines: forecast.plan_deadlines != null,
        regimeRows: plant.regimeRows,
        displayUnitsRegime: plant.displayUnits.regime,
        keep,
        manage,
        propose,
    });
    const [openFiledPlan, setOpenFiledPlan] =
        useState<FiledPlanOpenInput | null>(null);
    if (openFiledPlan && openFiledPlan.contextKey !== contextKey) {
        setOpenFiledPlan(null);
    }
    const [savedAck, setSavedAck] = useState<{
        contextKey: string;
        date: string;
        status: FiledPlanStatus["status"];
        refreshState: "refreshing" | "ok" | "failed";
    } | null>(null);
    const activeAck = savedAck?.contextKey === contextKey ? savedAck : null;
    const isRecorded =
        forecast.reference?.kind === "confirmed" ||
        activeAck?.status === "confirmed";
    const plan = showCopyPlan
        ? trial
            ? trial.planText
            : planColumn(forecast, plant.displayUnits, locale)
        : null;
    const copyKey = `${forecast.plant_id}|${forecast.date}|${forecast.figure_stamp ?? ""}|${locale}|${trial ? `trial:${trial.choiceSummary}` : "forecast"}|${plan ?? ""}`;
    const [copyFeedback, setCopyFeedback] = useState<{
        key: string;
        kind: "copied" | "missing" | "failed";
        at: number;
    } | null>(null);
    const feedback = copyFeedback?.key === copyKey ? copyFeedback : null;

    const offline = useOffline();
    const {
        version,
        waitingForUpdate,
        late,
        waitEpisode,
        awaitingRefresh,
        live,
        refreshState,
        previousAt,
    } = forecastUpdateState(forecast, {
        isPast,
        retrying,
        refreshing,
        readFailed,
        offline,
    });
    const [unlockedEpisode, setUnlockedEpisode] = useState<string | null>(null);
    if (unlockedEpisode !== null && !late) setUnlockedEpisode(null);
    const unlocked = late && unlockedEpisode === waitEpisode;
    const exportsWaiting = awaitingRefresh || (waitingForUpdate && !unlocked);
    const formatWhen = (at: string) =>
        format.updateTime(at, plant.timezone, today);
    const { time } = version;
    const line = forecastDataLine(forecast, live, time);
    let dataLine: string | null = null;
    if (line.kind === "weather") {
        const weather = `${format.shortDay(plantDay(plant.timezone, 0, new Date(line.arrival)), today, "short")} ${format.clock(line.arrival, plant.timezone)}`;
        dataLine = line.productionDay
            ? t("weatherAndProduction", {
                  weather,
                  day: throughDay(locale, line.productionDay, today),
              })
            : t("weatherData", { weather });
    } else if (line.kind !== "none") {
        dataLine = t("preparedAt", { when: formatWhen(line.at) });
    }
    const previousWhen = previousAt ? formatWhen(previousAt) : null;

    async function copyPlan() {
        if (exportsWaiting || trialPending) return;
        const mark = (kind: "copied" | "missing" | "failed") =>
            setCopyFeedback((p) => ({
                key: copyKey,
                kind,
                at: (p?.at ?? 0) + 1,
            }));
        if (plan === null) return mark("missing");
        try {
            await navigator.clipboard.writeText(plan);
            mark("copied");
        } catch {
            mark("failed");
        }
    }
    function openFiledPlanDialog() {
        if (!showFiledPlan || exportsWaiting || trialPending) return;
        setOpenFiledPlan({
            contextKey,
            owner,
            scope: {
                tenant_id: plant.tenantId,
                region_id: plant.regionId,
                plant_id: plantId,
            },
            date: forecast.date,
            today,
            timezone: forecast.timezone,
            locale,
            displayUnits: plant.displayUnits,
            measurementBasis: plant.measurementBasis,
            forecast,
            trial,
        });
    }

    function refreshForecastAfterSave(
        ackContextKey: string,
        ackDate: string,
        ackStatus: FiledPlanStatus["status"],
    ) {
        const seq = ++refreshSeqRef.current;
        setSavedAck({
            contextKey: ackContextKey,
            date: ackDate,
            status: ackStatus,
            refreshState: onReloadForecast ? "refreshing" : "ok",
        });
        if (!onReloadForecast) return;
        const finish = (refreshState: "ok" | "failed") => {
            if (!mountedRef.current || refreshSeqRef.current !== seq) return;
            setSavedAck((cur) =>
                cur?.contextKey === ackContextKey
                    ? { ...cur, refreshState }
                    : cur,
            );
        };
        void onReloadForecast().then(
            () => finish("ok"),
            () => finish("failed"),
        );
    }

    function handleFiledPlanSaved(saved: FiledPlanStatus) {
        const snap = openFiledPlan;
        setOpenFiledPlan(null);
        filedPlanButtonRef.current?.focus();
        if (!snap || snap.contextKey !== contextKey) return;
        refreshForecastAfterSave(snap.contextKey, snap.date, saved.status);
    }

    const { totals, labelled, notice } = summaryTotals({
        figure,
        label: t(otherName ? "forecast" : "estimated_energy"),
        other: otherName ? { figure: otherFigure, label: otherName } : null,
        pastDay,
    });
    const unknown = unknownScenarioIncident(scenario);
    const unknownId = unknown?.id;
    const outagesHref = `${routes.plant(plant.tenantId, plant.regionId, "outages")}${typeof unknownId === "number" ? `#outage-${unknownId}` : ""}`;
    const dayOutages = forecast.day_outages ?? [];
    const hasPartialDayOutage = dayOutages.some(
        (item) => item.effect !== "plant_stopped",
    );
    return (
        <>
            <ForecastHeading
                date={forecast.date}
                actions={
                    <div className="button-group">
                        {showCopyPlan && (
                            <button
                                key={copyKey}
                                type="button"
                                className="button secondary"
                                disabled={exportsWaiting || trialPending}
                                onClick={() => void copyPlan()}
                            >
                                {t(
                                    trial || trialPending
                                        ? "copyTrialPlan"
                                        : "copyPlan",
                                )}
                            </button>
                        )}
                        {showFiledPlan && (
                            <button
                                ref={filedPlanButtonRef}
                                type="button"
                                className="button secondary"
                                disabled={exportsWaiting || trialPending}
                                onClick={openFiledPlanDialog}
                            >
                                {tFiled(isRecorded ? "correct" : "record")}
                            </button>
                        )}
                        <ForecastExport
                            forecast={forecast}
                            result={result}
                            disabled={exportsWaiting}
                            onRefresh={onRefresh}
                            onConflict={onTrialConflict}
                        />
                    </div>
                }
            />
            {feedback &&
                (feedback.kind === "copied" ? (
                    <Notice>
                        {trial
                            ? t("trialPlanCopied", {
                                  day: format.day(forecast.date),
                                  choice: trial.choiceSummary,
                              })
                            : t("planCopied", {
                                  day: format.day(forecast.date),
                              })}
                    </Notice>
                ) : (
                    <Notice key={feedback.at} error focus>
                        {t(
                            feedback.kind === "missing"
                                ? "copyPlanMissing"
                                : "copyPlanFailed",
                        )}
                    </Notice>
                ))}
            {activeAck?.status === "confirmed" &&
                (activeAck.refreshState === "failed" ? (
                    <Notice warning>
                        <p>
                            {tFiled("refreshErr", {
                                day: format.day(activeAck.date),
                            })}
                        </p>
                        <div className="button-group">
                            <button
                                type="button"
                                className="button secondary"
                                onClick={() =>
                                    refreshForecastAfterSave(
                                        activeAck.contextKey,
                                        activeAck.date,
                                        activeAck.status,
                                    )
                                }
                            >
                                {tFiled("refresh")}
                            </button>
                        </div>
                    </Notice>
                ) : (
                    <Notice>
                        {tFiled("saved", {
                            day: format.day(activeAck.date),
                        })}
                    </Notice>
                ))}
            {openFiledPlan && (
                <FiledPlanDialog
                    key={openFiledPlan.contextKey}
                    openInput={openFiledPlan}
                    stillEligible={
                        showFiledPlan && openFiledPlan.contextKey === contextKey
                    }
                    onSaved={handleFiledPlanSaved}
                    onClose={() => {
                        setOpenFiledPlan(null);
                        filedPlanButtonRef.current?.focus();
                    }}
                />
            )}
            <DayTotals totals={totals} labelled={labelled}>
                {dataLine && <span className="fine">{dataLine}</span>}
                {time.kind === "updated" && (
                    <Tag tone="success">
                        {t("updatedAt", { when: formatWhen(time.at) })}
                    </Tag>
                )}
                {version.updating && <Tag tone="neutral">{t("updating")}</Tag>}
                {!version.updating && refreshState === "calculating" && (
                    <Tag tone="neutral">{t("refreshCalculating")}</Tag>
                )}
                {refreshState === "failed" && (
                    <span className="fine">{t("refreshFailed")}</span>
                )}
            </DayTotals>
            {awaitingRefresh || (waitingForUpdate && !late) ? (
                <Notice>
                    {t(
                        showCopyPlan
                            ? "exportsWaitForUpdate"
                            : "downloadWaitsForUpdate",
                    )}
                </Notice>
            ) : waitingForUpdate && unlocked ? (
                <Notice warning>
                    {previousWhen
                        ? t("usingPreviousForecastAt", {
                              when: previousWhen,
                          })
                        : t("usingPreviousForecast")}
                </Notice>
            ) : (
                waitingForUpdate &&
                late && (
                    <Notice warning>
                        <p>
                            {previousWhen
                                ? t("updateTakingLongAt", {
                                      when: previousWhen,
                                  })
                                : t("updateTakingLong")}
                        </p>
                        <div className="button-group">
                            <button
                                type="button"
                                className="button secondary"
                                onClick={() => setUnlockedEpisode(waitEpisode)}
                            >
                                {t("usePreviousForecast")}
                            </button>
                        </div>
                    </Notice>
                )
            )}
            {dayOutages.length > 0 && (
                <DayOutages
                    outages={dayOutages}
                    date={forecast.date}
                    timezone={forecast.timezone}
                />
            )}
            {state && !hasPartialDayOutage && (
                <AssumedPlantState
                    state={state}
                    stopped={stopped}
                    forecastDate={forecast.date}
                    today={today}
                />
            )}
            {!isPast && state && state.stations_back > 0 && (
                <p className="fine">
                    {t("stationsBack", { count: state.stations_back })}
                </p>
            )}
            {forecast.freshness === "stale" && (
                <Notice warning>{freshness("stale")}</Notice>
            )}
            {forecast.readings_unavailable ? (
                <Notice>{t("readingsUnavailable")}</Notice>
            ) : forecast.old_production_day ? (
                <OldProductionRecordNotice day={forecast.old_production_day} />
            ) : (
                !forecast.production_by_upload && (
                    <LatestUsableProductionNotice
                        forecastDate={forecast.date}
                        latestUsableDay={
                            forecast.forecast_basis
                                ?.latest_usable_production_day
                        }
                        productionFromFiles={productionFromFiles}
                    />
                )
            )}
            {forecast.forecast_reasons?.some(
                ({ code }) => code === "production_above_power",
            ) && (
                <ProductionAbovePower
                    reasons={forecast.forecast_reasons}
                    surface="forecast"
                />
            )}
            <ProvisionalForecastNotice
                recordDays={forecast.provisional_record_days}
                comingDay={forecast.date === plantDay(plant.timezone, 1)}
                needsLongerFile={needsLongerFile(forecast)}
            />
            {time.kind === "warning" && (
                <Notice warning>
                    {t(time.retrying ? "updateRetrying" : "updateFailed", {
                        when: formatWhen(time.at),
                    })}
                </Notice>
            )}
            {(unknown || scenario?.status === "unknown_impact") && (
                <Notice>
                    {t("unknownImpact")}
                    {manage && (
                        <>
                            {" "}
                            {t.rich("outageHelp", {
                                record: (chunks) => (
                                    <AppLink href={outagesHref}>
                                        {chunks}
                                    </AppLink>
                                ),
                            })}
                        </>
                    )}
                </Notice>
            )}
            <DayFigureNotice {...notice} />
        </>
    );
}

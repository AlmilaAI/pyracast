"use client";
import { useLocale, useTranslations } from "next-intl";
import { useRef, useState, type ReactNode } from "react";
import { ProductionAbovePower } from "@/features/plant/production-above-power";
import type { Forecast } from "@/lib/api";
import { apiUrl } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
import { useOffline } from "@/lib/connection";
import { forecastExportFilename } from "@/lib/exports";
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
import { DayOutages } from "./day-outages";
import { DayFigureNotice, DayTotals } from "./day-total";
import { AssumedPlantState } from "./forecast-basis";
import { LatestUsableProductionNotice } from "./latest-usable-production";
import { OldProductionRecordNotice } from "./old-production-record";
import {
    dayFigure,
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
    const [status, setStatus] = useState<{
        scopeKey: string;
        kind: "idle" | "preparing" | "changed" | "failed";
    }>({ scopeKey, kind: "idle" });
    const state = status.scopeKey === scopeKey ? status.kind : "idle";
    const running = useRef(false);

    async function download() {
        if (disabled || running.current) return;
        running.current = true;
        setStatus({ scopeKey, kind: "preparing" });
        try {
            const selection = forecast.selection;
            const manualId =
                selection?.mode === "manual" && selection.forecast_id != null
                    ? selection.forecast_id
                    : undefined;
            const selectionMode =
                manualId === undefined && selection?.mode === "best"
                    ? "best"
                    : undefined;
            const url = apiUrl(forecastExportPath, {
                path: {
                    tenant_id: plant.tenantId,
                    region_id: plant.regionId,
                    plant_id: forecast.plant_id ?? plant.id,
                },
                query: {
                    date: forecast.date,
                    resolution_minutes:
                        result.resolution_minutes === 15 ? 15 : 60,
                    ...(forecast.forecast_update?.showing_as_issued
                        ? { as_issued: true }
                        : {}),
                    ...(manualId !== undefined
                        ? { forecast_id: manualId }
                        : {}),
                    ...(selectionMode !== undefined
                        ? { selection_mode: selectionMode }
                        : {}),
                    ...(forecast.figure_stamp
                        ? { expected_stamp: forecast.figure_stamp }
                        : {}),
                },
            });
            const fallback = forecastExportFilename(
                plant,
                forecast.date,
                t("generation_file"),
                shownUpdateTime(forecast) ?? shownForecastTime(forecast),
            );
            await downloadServerWorkbook(url, locale, fallback);
            setStatus({ scopeKey, kind: "idle" });
        } catch (error) {
            if (error instanceof ApiError && error.status === 409) {
                setStatus({ scopeKey, kind: "changed" });
                onConflict?.();
                onRefresh?.();
            } else {
                setStatus({ scopeKey, kind: "failed" });
            }
        } finally {
            running.current = false;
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
    pastDay,
    onToggleAsIssued,
    onRefresh,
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
    pastDay?: PastDayComparison;
    onToggleAsIssued?: () => void;
    onRefresh?: () => void;
    onTrialConflict?: () => void;
}) {
    const t = useTranslations("Forecast");
    const freshness = useTranslations("Enums.Freshness");
    const locale = useLocale();
    const format = useFormat();
    const plant = useExportPlant();
    const { manage } = useWorkspaceCapabilities();
    const figure = dayFigure(result);
    const scenario = forecast.outage_scenario ?? null;
    const stopped = stoppedDay(forecast) !== null;
    const state =
        stopped && figure.energy === 0 ? null : forecast.assumed_state;
    const other = forecast.other_figure ?? null;
    const otherFigure = dayFigure(other?.result);
    const today = plantDay(plant.timezone);
    const isPast = forecast.date < today;
    const showCopyPlan =
        forecast.date > today && plant.displayUnits.regime !== "unlicensed";
    const plan = showCopyPlan
        ? trial
            ? trial.planText
            : planColumn(forecast, plant.displayUnits, locale)
        : null;
    const copyKey = `${forecast.plant_id}|${forecast.date}|${locale}|${trial ? `trial:${trial.choiceSummary}` : "forecast"}|${plan ?? ""}`;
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
        canToggleAsIssued: Boolean(onToggleAsIssued),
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
        dataLine = t(
            line.kind === "as_issued" ? "asIssuedHeading" : "preparedAt",
            { when: formatWhen(line.at) },
        );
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
        (item) =>
            item.effect === "stations_out" ||
            item.effect === "reduced_capacity",
    );
    return (
        <>
            <ForecastHeading
                date={forecast.date}
                actions={
                    <div className="button-group">
                        {showCopyPlan && (
                            <button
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
            {version.asIssuedToggle && onToggleAsIssued && (
                <p className="fine">
                    <button
                        type="button"
                        className="text-button"
                        onClick={onToggleAsIssued}
                    >
                        {version.asIssuedToggle.showingAsIssued
                            ? t("showCurrent")
                            : t("showAsIssued", {
                                  when: formatWhen(version.asIssuedToggle.at),
                              })}
                    </button>
                </p>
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
            <ProductionAbovePower
                reasons={forecast.forecast_reasons}
                surface="forecast"
            />
            <ProvisionalForecastNotice
                recordDays={forecast.provisional_record_days}
                comingDay={
                    forecast.date === plantDay(plant.timezone, 1) &&
                    !forecast.forecast_update?.showing_as_issued
                }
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

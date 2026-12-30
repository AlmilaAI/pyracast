"use client";
import { useLocale, useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import { useRef, useId, useState, type ReactNode } from "react";
import type { Forecast } from "@/lib/api";
import { apiUrl } from "@/lib/api/client";
import { ApiError } from "@/lib/api/errors";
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
import type { useReturnHourTrial } from "./use-return-hour-trial";
import { PlanCopy, PlanBlock } from "./plan-copy";
import { needsLongerFile, type PlanColumn } from "../day-forecast";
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
    figureKey,
    onConflict,
}: {
    forecast: Forecast;
    result: ForecastResult;
    disabled: boolean;
    figureKey: string;
    onConflict: () => boolean;
}) {
    const t = useTranslations("Forecast");
    const dl = useTranslations("ExportDownload");
    const locale = useLocale();
    const plant = useExportPlant();
    const [status, setStatus] = useState<{
        figureKey: string;
        stamp: Forecast["figure_stamp"];
        kind: "preparing" | "changed" | "failed";
    } | null>(null);
    const state =
        status?.kind === "changed"
            ? forecast.figure_stamp && forecast.figure_stamp !== status.stamp
                ? "changed"
                : null
            : status?.figureKey === figureKey
              ? status.kind
              : null;
    const running = useRef<string | null>(null);

    async function download() {
        if (disabled || running.current === figureKey) return;
        const request = { figureKey, stamp: forecast.figure_stamp };
        running.current = figureKey;
        setStatus({ ...request, kind: "preparing" });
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
            if (running.current === figureKey) setStatus(null);
        } catch (error) {
            if (running.current !== figureKey) return;
            if (error instanceof ApiError && error.status === 409) {
                setStatus(
                    onConflict() ? { ...request, kind: "changed" } : null,
                );
            } else {
                setStatus({ ...request, kind: "failed" });
            }
        } finally {
            if (running.current === figureKey) running.current = null;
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
            {!disabled && (state === "failed" || state === "changed") && (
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

export function ForecastSummary({
    forecast,
    retrying = false,
    refreshing = false,
    readFailed = false,
    productionFromFiles = false,
    result,
    otherName,
    plan,
    trial,
    trialState,
    loadingId,
    formatTime,
    canJump,
    pastDay,
    onRefresh,
}: {
    forecast: Forecast;
    retrying?: boolean;
    refreshing?: boolean;
    readFailed?: boolean;
    productionFromFiles?: boolean;
    result: ForecastResult;
    otherName: string | null;
    plan: PlanColumn;
    trial: string | null;
    trialState: ReturnType<typeof useReturnHourTrial>;
    loadingId: string;
    formatTime: (value: string) => string;
    canJump: boolean;
    pastDay?: PastDayComparison;
    onRefresh?: () => void;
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
    const reasonId = useId();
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

    const {
        figureKey,
        rejected,
        retired,
        failed: trialUnavailable,
        pending: trialPending,
    } = trialState;
    const choices = trialState.open ? trialState.choices : null;
    const column: PlanColumn =
        trialUnavailable || trialPending ? { kind: "unavailable" } : plan;
    const copyKey = JSON.stringify([
        figureKey,
        rejected,
        forecast.issue?.slot_at,
        forecast.freshness,
        forecast.forecast_update?.state,
        locale,
        choices,
        trial,
        trialPending,
        trialUnavailable,
        retired,
        exportsWaiting,
        column,
    ]);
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
            {forecast.freshness === "stale" && (
                <Notice warning>{freshness("stale")}</Notice>
            )}
            {time.kind === "warning" && (
                <Notice warning>
                    {t(time.retrying ? "updateRetrying" : "updateFailed", {
                        when: formatWhen(time.at),
                    })}
                </Notice>
            )}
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
            <ForecastHeading
                date={forecast.date}
                actions={
                    <div className="button-group">
                        {showCopyPlan && (
                            <PlanCopy
                                key={copyKey}
                                plan={column}
                                held={
                                    rejected || exportsWaiting || trialPending
                                }
                                trial={choices !== null}
                                choice={trial}
                                date={forecast.date}
                                description={
                                    trialPending
                                        ? loadingId
                                        : !rejected && column.kind === "ready"
                                          ? undefined
                                          : reasonId
                                }
                            />
                        )}
                        <ForecastExport
                            forecast={forecast}
                            result={result}
                            key={trialState.selectionKey}
                            figureKey={figureKey}
                            disabled={rejected || exportsWaiting}
                            onConflict={trialState.rejectFigure}
                        />
                    </div>
                }
            >
                {retired && (
                    <p
                        id={rejected ? reasonId : undefined}
                        className="fine"
                        role="alert"
                    >
                        {t(rejected ? "figureChanged" : "trialUnavailable")}{" "}
                        {rejected && showCopyPlan && t("priorPlan")}{" "}
                        {onRefresh && (
                            <button
                                type="button"
                                className="text-button"
                                disabled={refreshing}
                                onClick={onRefresh}
                            >
                                {t("trialRefresh")}
                            </button>
                        )}
                    </p>
                )}
                {showCopyPlan && !rejected && !trialPending && (
                    <PlanBlock
                        id={reasonId}
                        plan={column}
                        time={formatTime}
                        canJump={canJump}
                    />
                )}
            </ForecastHeading>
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

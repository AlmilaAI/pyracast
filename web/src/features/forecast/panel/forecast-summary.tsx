"use client";
import { useLocale, useTranslations } from "next-intl";
import { useState, type ReactNode } from "react";
import { ProductionAbovePower } from "@/features/plant/production-above-power";
import type { Forecast } from "@/lib/api";
import { useOffline } from "@/lib/connection";
import { forecastExport } from "@/lib/exports";
import { AppLink } from "@/ui/app-link";
import { ExportDownload } from "@/ui/export-download";
import { useExportPlant } from "@/ui/export-plant";
import { plantDay } from "@/lib/format/time";
import { routes } from "@/lib/routes";
import { Notice, Tag } from "@/ui/ui";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import type { ForecastInterval as Interval } from "../forecast-intervals";
import { ProvisionalForecastNotice } from "../provisional-forecast";
import { useFormat } from "@/lib/format/use-format";
import { needsLongerFile, planColumn } from "../day-forecast";
import { DayFigureNotice, DayTotals } from "./day-total";
import { AssumedPlantState } from "./forecast-basis";
import { LatestUsableProductionNotice } from "./latest-usable-production";
import { OldProductionRecordNotice } from "./old-production-record";
import {
    dayFigure,
    displayedForecastVersion,
    shownForecastTime,
    shownUpdateTime,
    type ForecastResult,
    type OutageScenario,
    type ScenarioNames,
} from "./model";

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
    scenario,
    names,
    rows,
    onToggleAsIssued,
}: {
    forecast: Forecast;
    retrying?: boolean;
    refreshing?: boolean;
    readFailed?: boolean;
    productionFromFiles?: boolean;
    result: ForecastResult;
    scenario: OutageScenario | null;
    names: ScenarioNames | null;
    rows: Interval[];
    onToggleAsIssued?: () => void;
}) {
    const t = useTranslations("Forecast");
    const freshness = useTranslations("Enums.Freshness");
    const locale = useLocale();
    const format = useFormat();
    const plant = useExportPlant();
    const { manage } = useWorkspaceCapabilities();
    const figure = dayFigure(result);
    const affected = dayFigure(scenario?.result);
    const today = plantDay(plant.timezone);
    const isPast = forecast.date < today;
    const showCopyPlan =
        forecast.date > today && plant.displayUnits.regime !== "unlicensed";
    const plan = showCopyPlan
        ? planColumn(forecast, plant.displayUnits, locale)
        : null;
    const copyKey = `${forecast.plant_id}|${forecast.date}|${locale}|${plan ?? ""}`;
    const [copyFeedback, setCopyFeedback] = useState<{
        key: string;
        kind: "copied" | "missing" | "failed";
        at: number;
    } | null>(null);
    const feedback = copyFeedback?.key === copyKey ? copyFeedback : null;

    const offline = useOffline();
    const version = displayedForecastVersion(forecast, {
        isPast,
        retrying,
        canToggleAsIssued: Boolean(onToggleAsIssued),
    });
    const waitingForUpdate =
        version.updating && !forecast.forecast_update?.showing_as_issued;
    const late = Boolean(
        waitingForUpdate &&
        (forecast.forecast_update?.late || readFailed || offline),
    );
    const waitEpisode = `${forecast.plant_id}|${forecast.date}|${forecast.issue?.slot_at ?? ""}|${forecast.forecast_update?.updated_at ?? ""}`;
    const [unlockedEpisode, setUnlockedEpisode] = useState<string | null>(null);
    if (unlockedEpisode !== null && !late) setUnlockedEpisode(null);
    const unlocked = late && unlockedEpisode === waitEpisode;
    const awaitingRefresh = Boolean(refreshing && !isPast);
    const exportsWaiting = awaitingRefresh || (waitingForUpdate && !unlocked);
    const formatWhen = (at: string) =>
        format.updateTime(at, plant.timezone, today);
    const weatherFrom = forecast.issue?.weather_from ?? null;
    const weatherThrough = forecast.issue?.weather_through ?? weatherFrom;
    const productionDay = forecast.forecast_basis?.latest_usable_production_day;
    const weatherLine = weatherFrom
        ? productionDay
            ? t("weatherAndProduction", {
                  weather: format.weatherRange(
                      weatherFrom,
                      weatherThrough,
                      plant.timezone,
                      today,
                  ),
                  day: format.shortDay(productionDay, today),
              })
            : t("weatherModels", {
                  weather: format.weatherRange(
                      weatherFrom,
                      weatherThrough,
                      plant.timezone,
                      today,
                  ),
              })
        : null;
    const refreshState = !isPast ? (forecast.refresh_state ?? "none") : "none";
    const previousAt =
        version.time.kind !== "none"
            ? version.time.at
            : (forecast.issue?.issued_at ?? shownForecastTime(forecast));
    const previousWhen = previousAt ? formatWhen(previousAt) : null;

    async function copyPlan() {
        if (exportsWaiting) return;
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
    const totals = (
        names
            ? [
                  { label: names.with, value: affected.energy },
                  { label: names.without, value: figure.energy },
              ]
            : [
                  {
                      label: t("estimated_energy"),
                      value: scenario ? affected.energy : figure.energy,
                  },
              ]
    ).filter((item) => item.value != null);
    const unknown =
        scenario?.incidents?.find((item) => item.effect === "unknown") ??
        (scenario?.status === "unknown_impact"
            ? scenario.incidents?.[0]
            : undefined);
    const unknownId = unknown?.id;
    const outagesHref = `${routes.plant(plant.tenantId, plant.regionId, "outages")}${typeof unknownId === "number" ? `#outage-${unknownId}` : ""}`;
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
                                disabled={exportsWaiting}
                                onClick={() => void copyPlan()}
                            >
                                {t("copyPlan")}
                            </button>
                        )}
                        <ExportDownload
                            disabled={exportsWaiting}
                            build={() =>
                                forecastExport(plant, forecast.date, rows, {
                                    scenario: scenario?.status ?? null,
                                    madeAt:
                                        shownUpdateTime(forecast) ??
                                        shownForecastTime(forecast),
                                    file: t("generation_file"),
                                    resolutionMinutes:
                                        result.resolution_minutes,
                                })
                            }
                        />
                    </div>
                }
            />
            {feedback &&
                (feedback.kind === "copied" ? (
                    <Notice>
                        {t("planCopied", { day: format.day(forecast.date) })}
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
            <DayTotals totals={totals} labelled={names !== null}>
                {version.time.kind === "as_issued" && (
                    <span className="fine">
                        {t("asIssuedHeading", {
                            when: formatWhen(version.time.at),
                        })}
                    </span>
                )}
                {weatherLine ? (
                    <span className="fine">{weatherLine}</span>
                ) : (
                    version.time.kind === "prepared" && (
                        <span className="fine">
                            {t("preparedAt", {
                                when: formatWhen(version.time.at),
                            })}
                        </span>
                    )
                )}
                {version.time.kind === "updated" && (
                    <Tag tone="success">
                        {t("updatedAt", { when: formatWhen(version.time.at) })}
                    </Tag>
                )}
                {version.updating && <Tag tone="neutral">{t("updating")}</Tag>}
                {!version.updating && refreshState === "calculating" && (
                    <Tag tone="neutral">{t("refreshCalculating")}</Tag>
                )}
                {version.time.kind !== "warning" &&
                    refreshState === "failed" && (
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
            {forecast.assumed_state && (
                <AssumedPlantState
                    state={forecast.assumed_state}
                    forecastDate={forecast.date}
                    today={today}
                />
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
            {version.time.kind === "warning" && (
                <Notice warning>
                    {t(
                        version.time.retrying
                            ? "updateRetrying"
                            : "updateFailed",
                        {
                            when: formatWhen(version.time.at),
                        },
                    )}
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
            <DayFigureNotice {...figure} />
        </>
    );
}

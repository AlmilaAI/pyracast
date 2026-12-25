"use client";
import { useLocale, useTranslations } from "next-intl";
import { useRef, useState, type ReactNode } from "react";
import type { Forecast, Plant } from "@/lib/api";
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
import { needsLongerFile } from "../day-forecast";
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
import { buildPlanColumn, canCopyPlanDay } from "./plan-column";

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
    regime,
    retrying = false,
    productionFromFiles = false,
    result,
    scenario,
    names,
    rows,
    onToggleAsIssued,
}: {
    forecast: Forecast;
    regime?: Plant["regime"];
    retrying?: boolean;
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
    const copyErrorRef = useRef<HTMLDivElement>(null);
    const figure = dayFigure(result);
    const affected = dayFigure(scenario?.result);
    const today = plantDay(plant.timezone);
    const isPast = forecast.date < today;
    const showCopyPlan = canCopyPlanDay({
        timezone: forecast.timezone,
        regime,
        displayUnits: plant.displayUnits,
        date: forecast.date,
        today,
    });
    const plan = showCopyPlan
        ? buildPlanColumn({
              forecast,
              result,
              scenario,
              displayUnits: plant.displayUnits,
              locale,
          })
        : null;
    const copyKey = plan
        ? `${forecast.plant_id}|${forecast.date}|${locale}|${plan.ok ? plan.text : plan.reason}`
        : "";
    const [copyFeedback, setCopyFeedback] = useState<{
        key: string;
        kind: "copied" | "missing" | "failed";
    } | null>(null);
    const activeCopyFeedback =
        copyFeedback && copyFeedback.key === copyKey ? copyFeedback.kind : null;

    async function copyPlan() {
        if (!plan) return;
        const key = copyKey;
        if (!plan.ok) {
            setCopyFeedback({ key, kind: "missing" });
            requestAnimationFrame(() => copyErrorRef.current?.focus());
            return;
        }
        try {
            if (!navigator.clipboard?.writeText) throw new Error();
            await navigator.clipboard.writeText(plan.text);
            setCopyFeedback({ key, kind: "copied" });
        } catch {
            setCopyFeedback({ key, kind: "failed" });
            requestAnimationFrame(() => copyErrorRef.current?.focus());
        }
    }
    const version = displayedForecastVersion(forecast, {
        isPast,
        retrying,
        canToggleAsIssued: Boolean(onToggleAsIssued),
    });
    const formatWhen = (at: string) =>
        format.updateTime(at, plant.timezone, today);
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
                                onClick={() => void copyPlan()}
                            >
                                {t("copyPlan")}
                            </button>
                        )}
                        <ExportDownload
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
            {activeCopyFeedback === "copied" && (
                <Notice>
                    {t("planCopied", { day: format.day(forecast.date) })}
                </Notice>
            )}
            {(activeCopyFeedback === "missing" ||
                activeCopyFeedback === "failed") && (
                <div
                    ref={copyErrorRef}
                    className="notice error"
                    role="alert"
                    tabIndex={-1}
                >
                    {t(
                        activeCopyFeedback === "missing"
                            ? "copyPlanMissing"
                            : "copyPlanFailed",
                    )}
                </div>
            )}
            <DayTotals totals={totals} labelled={names !== null}>
                {version.time.kind === "as_issued" && (
                    <span className="fine">
                        {t("asIssuedHeading", {
                            when: formatWhen(version.time.at),
                        })}
                    </span>
                )}
                {version.time.kind === "prepared" && (
                    <span className="fine">
                        {t("preparedAt", {
                            when: formatWhen(version.time.at),
                        })}
                    </span>
                )}
                {version.time.kind === "updated" && (
                    <Tag tone="success">
                        {t("updatedAt", { when: formatWhen(version.time.at) })}
                    </Tag>
                )}
                {version.updating && <Tag tone="neutral">{t("updating")}</Tag>}
            </DayTotals>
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

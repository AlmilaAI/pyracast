"use client";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";
import type { Forecast } from "@/lib/api";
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
import { DayFigureNotice, DayTotal } from "./day-total";
import { AssumedPlantState } from "./forecast-basis";
import { LatestUsableProductionNotice } from "./latest-usable-production";
import {
    dayFigure,
    displayedForecastVersion,
    shownForecastTime,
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
        <div className="section-heading">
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
    productionFromFiles = false,
    result,
    scenario,
    names,
    rows,
    onToggleAsIssued,
}: {
    forecast: Forecast;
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
    const format = useFormat();
    const plant = useExportPlant();
    const { manage } = useWorkspaceCapabilities();
    const figure = dayFigure(result);
    const affected = dayFigure(scenario?.result);
    const collected = shownForecastTime(forecast);
    const today = plantDay(plant.timezone);
    const isPast = forecast.date < today;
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
                        <ExportDownload
                            build={() =>
                                forecastExport(plant, forecast.date, rows, {
                                    scenario: scenario?.status ?? null,
                                    fetchedAt: collected,
                                    file: t("generation_file"),
                                    resolutionMinutes:
                                        result.resolution_minutes,
                                })
                            }
                        />
                    </div>
                }
            >
                {version.time.kind === "as_issued" && (
                    <p className="fine">
                        {t("asIssuedHeading", {
                            when: formatWhen(version.time.at),
                        })}
                    </p>
                )}
                {version.time.kind === "collected" && (
                    <p className="fine">
                        {t("collected_at", {
                            time: formatWhen(version.time.at),
                        })}
                    </p>
                )}
                {(version.time.kind === "updated" || version.updating) && (
                    <div className="tags">
                        {version.time.kind === "updated" && (
                            <Tag tone="success">
                                {t("updatedAt", {
                                    when: formatWhen(version.time.at),
                                })}
                            </Tag>
                        )}
                        {version.updating && (
                            <Tag tone="neutral">{t("updating")}</Tag>
                        )}
                    </div>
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
                                      when: formatWhen(
                                          version.asIssuedToggle.at,
                                      ),
                                  })}
                        </button>
                    </p>
                )}
                {forecast.assumed_state && (
                    <AssumedPlantState
                        state={forecast.assumed_state}
                        forecastDate={forecast.date}
                    />
                )}
            </ForecastHeading>
            {forecast.freshness === "stale" && (
                <Notice warning>{freshness("stale")}</Notice>
            )}
            <LatestUsableProductionNotice
                forecastDate={forecast.date}
                latestUsableDay={
                    forecast.forecast_basis?.latest_usable_production_day
                }
                productionFromFiles={productionFromFiles}
            />
            {forecast.forecast_basis?.provisional && (
                <ProvisionalForecastNotice
                    recordDays={forecast.forecast_basis.record_days}
                />
            )}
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
            {totals.length > 0 && (
                <div className="stats forecast-stats">
                    {totals.map((item) => (
                        <DayTotal
                            key={item.label}
                            label={item.label}
                            value={item.value}
                        />
                    ))}
                </div>
            )}
        </>
    );
}

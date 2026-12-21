"use client";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";
import type { Forecast } from "@/lib/api";
import { forecastExport } from "@/lib/exports";
import { AppLink } from "@/ui/app-link";
import { CsvDownload } from "@/ui/csv-download";
import { useExportPlant } from "@/ui/export-plant";
import { plantDay } from "@/lib/format/time";
import { routes } from "@/lib/routes";
import { Notice, Tag } from "@/ui/ui";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import type { ForecastInterval as Interval } from "../forecast-intervals";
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
    const dayLabel = !date
        ? ""
        : date === plantDay(plant.timezone, 1)
          ? t("dayTomorrow", { day: format.weekdayDay(date) })
          : date === today
            ? t("dayToday", { day: format.weekdayDay(date) })
            : date === plantDay(plant.timezone, -1)
              ? t("dayYesterday", { day: format.weekdayDay(date) })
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
    const { manage, write } = useWorkspaceCapabilities();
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
    const latestUsableProductionDay =
        forecast.forecast_basis?.latest_usable_production_day;
    const importHref =
        write && productionFromFiles
            ? `${routes.plant(plant.tenantId, plant.regionId, "production")}#production-import`
            : undefined;
    const unknownIncident =
        scenario?.incidents?.find(
            (item) =>
                item.effect_unknown === true && typeof item.id === "number",
        ) ?? scenario?.incidents?.find((item) => typeof item.id === "number");
    const unknownIncidentId =
        typeof unknownIncident?.id === "number" ? unknownIncident.id : null;
    const outagesHref = `${routes.plant(plant.tenantId, plant.regionId, "outages")}${unknownIncidentId != null ? `#outage-${unknownIncidentId}` : ""}`;
    return (
        <>
            <ForecastHeading
                date={forecast.date}
                actions={
                    <div className="button-group">
                        <CsvDownload
                            build={() =>
                                forecastExport(plant, forecast, rows, {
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
                latestUsableDay={latestUsableProductionDay}
                importHref={importHref}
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
            {scenario?.status === "unknown_impact" && (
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

"use client";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";
import type { Forecast } from "@/lib/api";
import { forecastExport } from "@/lib/exports";
import { CsvDownload } from "@/ui/csv-download";
import { useExportPlant } from "@/ui/export-plant";
import { plantDay } from "@/lib/format/time";
import { routes } from "@/lib/routes";
import { Notice, Tag } from "@/ui/ui";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import type { ForecastInterval as Interval } from "../forecast-intervals";
import { useFormat } from "@/lib/format/use-format";
import { DayFigureNotice, DayTotal } from "./day-total";
import {
    LatestUsableProductionLine,
    LatestUsableProductionNotice,
} from "./latest-usable-production";
import {
    dayFigure,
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
    return (
        <div className="section-heading">
            <div>
                <h2>{t("electrical_generation")}</h2>
                <p className="fine">{date && format.day(date)}</p>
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
    const update = forecast.forecast_update;
    const whenIssued = forecast.issue?.slot_at
        ? format.updateTime(forecast.issue.slot_at, plant.timezone, today)
        : null;
    const whenUpdated = update?.updated_at
        ? format.updateTime(update.updated_at, plant.timezone, today)
        : null;
    const whenFailed = whenUpdated ?? whenIssued;
    const showingAsIssued = Boolean(update?.showing_as_issued && whenIssued);
    const showsAsIssuedLink = Boolean(
        update?.as_issued_available && onToggleAsIssued && whenIssued,
    );
    const latestUsableProductionDay =
        forecast.forecast_basis?.latest_usable_production_day;
    const importHref =
        write && productionFromFiles
            ? `${routes.plant(plant.tenantId, plant.regionId, "production")}#production-import`
            : undefined;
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
                {forecast.freshness === "stale" && (
                    <p className="fine">{freshness("stale")}</p>
                )}
                {showingAsIssued && whenIssued ? (
                    <p className="fine">
                        {t("asIssuedHeading", { when: whenIssued })}
                    </p>
                ) : (
                    collected &&
                    !showsAsIssuedLink && (
                        <p className="fine">
                            {t("collected_at", {
                                time: format.time(collected, plant.timezone),
                            })}
                        </p>
                    )
                )}
                {!isPast && update?.state === "updating" && (
                    <div className="tags">
                        <Tag tone="neutral">{t("updating")}</Tag>
                    </div>
                )}
                {!isPast &&
                    update?.state === "updated" &&
                    !update.showing_as_issued &&
                    whenUpdated && (
                        <div className="tags">
                            <Tag tone="success">
                                {t("updatedAt", { when: whenUpdated })}
                            </Tag>
                        </div>
                    )}
                {showsAsIssuedLink && update && whenIssued && (
                    <p className="fine">
                        <button
                            type="button"
                            className="text-button"
                            onClick={onToggleAsIssued}
                        >
                            {update.showing_as_issued
                                ? t("showCurrent")
                                : t("showAsIssued", { when: whenIssued })}
                        </button>
                    </p>
                )}
                <LatestUsableProductionLine
                    forecastDate={forecast.date}
                    latestUsableDay={latestUsableProductionDay}
                />
            </ForecastHeading>
            <LatestUsableProductionNotice
                forecastDate={forecast.date}
                latestUsableDay={latestUsableProductionDay}
                importHref={importHref}
            />
            {!isPast && update?.state === "failed" && whenFailed && (
                <Notice warning>
                    {t(retrying ? "updateRetrying" : "updateFailed", {
                        when: whenFailed,
                    })}
                </Notice>
            )}
            {scenario?.status === "unknown_impact" && (
                <Notice>
                    {[t("unknownImpact"), manage && t("outageHelp")]
                        .filter(Boolean)
                        .join(" ")}
                </Notice>
            )}
            <DayFigureNotice {...figure} />
            <div className="stats forecast-stats">
                <DayTotal
                    label={names?.without ?? t("estimated_energy")}
                    value={figure.energy}
                />
                {names && (
                    <DayTotal label={names.with} value={affected.energy} />
                )}
            </div>
        </>
    );
}

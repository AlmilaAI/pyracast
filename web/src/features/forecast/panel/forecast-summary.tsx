"use client";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";
import type { Forecast } from "@/lib/api";
import { forecastExport } from "@/lib/exports";
import { CsvDownload } from "@/ui/csv-download";
import { useExportPlant } from "@/ui/export-plant";
import { Notice } from "@/ui/ui";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import type { ForecastInterval as Interval } from "../forecast-intervals";
import { useFormat } from "@/lib/format/use-format";
import { DayFigureNotice, DayTotal } from "./day-total";
import {
    dayFigure,
    namesFullOutage,
    shownForecastTime,
    type ForecastResult,
    type OutageScenario,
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
    result,
    scenario,
    rows,
}: {
    forecast: Forecast;
    result: ForecastResult;
    scenario: OutageScenario | null;
    rows: Interval[];
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const plant = useExportPlant();
    const { manage } = useWorkspaceCapabilities();
    const figure = dayFigure(result);
    const affected = dayFigure(scenario?.result);
    const collected = shownForecastTime(forecast);
    const fullOutage = namesFullOutage(scenario?.status);
    return (
        <>
            <ForecastHeading
                date={forecast.date}
                actions={
                    <div className="button-group">
                        <CsvDownload
                            label={t("download_csv")}
                            build={() =>
                                forecastExport(plant, forecast, rows, {
                                    scenario: scenario?.status ?? null,
                                    fetchedAt: collected,
                                    file: t("generation_file"),
                                })
                            }
                        />
                    </div>
                }
            >
                {forecast.freshness === "stale" && (
                    <p className="fine">
                        {t("stale_reason.collection_overdue")}
                    </p>
                )}
                {collected && (
                    <p className="fine">
                        {t("collected_at", {
                            time: format.time(collected, plant.timezone),
                        })}
                    </p>
                )}
            </ForecastHeading>
            {scenario?.status === "unknown_impact" && (
                <Notice>
                    {[
                        t("outage_impact_is_unknown_for_some_intervals"),
                        manage && t("enter_capacity_in_the_outage_record"),
                    ]
                        .filter(Boolean)
                        .join(" ")}
                </Notice>
            )}
            <DayFigureNotice {...figure} />
            <div className="stats forecast-stats">
                <DayTotal
                    label={
                        scenario
                            ? t(
                                  fullOutage
                                      ? "without_full_outage"
                                      : "normal_capacity",
                              )
                            : t("estimated_energy")
                    }
                    value={figure.energy}
                />
                {scenario && (
                    <DayTotal
                        label={t(
                            fullOutage
                                ? "with_full_outage"
                                : "with_outages_title",
                        )}
                        value={affected.energy}
                    />
                )}
            </div>
        </>
    );
}

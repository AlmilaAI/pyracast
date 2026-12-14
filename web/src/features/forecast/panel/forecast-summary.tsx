"use client";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";
import type { Forecast } from "@/lib/api";
import { forecastExport } from "@/lib/exports";
import { CsvDownload } from "@/ui/csv-download";
import { useExportPlant } from "@/ui/export-plant";
import { usePlantUnits } from "@/ui/plant-units";
import { Notice } from "@/ui/ui";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import type { ForecastInterval as Interval } from "../forecast-intervals";
import { useFormat } from "@/lib/format/use-format";
import { DayFigureNotice, DayTotal } from "./day-total";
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

function AssumedPlantState({
    state,
    stopped,
}: {
    state: NonNullable<Forecast["assumed_state"]>;
    stopped: boolean;
}) {
    const format = useFormat();
    const t = useTranslations("Forecast");
    const panels = format.panelPower(state.panels_mwp, usePlantUnits());
    const count = state.station_count;
    const working = state.stations_in_service;
    const whole = state.whole_plant && !stopped;
    const detail =
        count == null || working == null
            ? t(whole ? "wholePanels" : "panelsInService", { panels })
            : t(whole ? "wholeWithStations" : "inServiceWithStations", {
                  count,
                  working,
                  panels,
              });
    const description = state.since
        ? t("stateSince", {
              state: detail,
              day: format.day(state.since).replaceAll(" ", "\u00a0"),
          })
        : detail;
    return (
        <p className="fine">
            {t(stopped ? "apartFromOutage" : "assumes", { state: description })}
        </p>
    );
}

export function ForecastSummary({
    forecast,
    result,
    scenario,
    names,
    rows,
}: {
    forecast: Forecast;
    result: ForecastResult;
    scenario: OutageScenario | null;
    names: ScenarioNames | null;
    rows: Interval[];
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const plant = useExportPlant();
    const { manage } = useWorkspaceCapabilities();
    const figure = dayFigure(result);
    const affected = dayFigure(scenario?.result);
    const collected = shownForecastTime(forecast);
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
                {forecast.assumed_state && (
                    <AssumedPlantState
                        state={forecast.assumed_state}
                        stopped={scenario?.status === "estimated"}
                    />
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

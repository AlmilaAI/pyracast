import { useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import { retrospectiveExport } from "@/lib/exports";
import { sectionUnavailable } from "@/lib/on-demand";
import type { components } from "@/lib/schema";
import { ExportDownload } from "@/ui/export-download";
import { useExportPlant } from "@/ui/export-plant";
import { Notice, Tag } from "@/ui/ui";
import type { PastDayComparison } from "../past-day-comparison";
import { DayFigureNotice, DayTotals } from "./day-total";
import { AssumedPlantState } from "./forecast-basis";
import { ForecastHeading } from "./forecast-summary";
import { LatestUsableProductionNotice } from "./latest-usable-production";
import type { Forecast } from "@/lib/api";
import {
    unknownScenarioIncident,
    dayFigure,
    summaryTotals,
    type RetrospectiveValue,
} from "./model";

const DayOutages = dynamic(
    () =>
        import("./day-outages").then(
            (module) => module.DayOutages,
            sectionUnavailable,
        ),
    { loading: () => null },
);

export function RetrospectiveSummary({
    forecast,
    value,
    rows,
    productionFromFiles = false,
    pastDay,
}: {
    forecast: Forecast;
    value: RetrospectiveValue;
    rows: readonly components["schemas"]["RetrospectiveIntervalOutput"][];
    productionFromFiles?: boolean;
    pastDay?: PastDayComparison;
}) {
    const { date, timezone, day_outages, outage_scenario, forecast_update } =
        forecast;
    const t = useTranslations("Forecast");
    const plant = useExportPlant();
    const figure = dayFigure(value);
    const { totals, notice } = summaryTotals({
        figure,
        label: t("estimated_energy"),
        pastDay,
    });
    return (
        <>
            <ForecastHeading
                date={date}
                actions={
                    <div className="button-group">
                        <ExportDownload
                            build={() =>
                                retrospectiveExport(
                                    plant,
                                    date,
                                    rows,
                                    t("model_forecast_file"),
                                    value.resolution_minutes,
                                    {
                                        complete: !figure.partial,
                                        dayTotalMwh: figure.energy,
                                    },
                                )
                            }
                        />
                    </div>
                }
            />
            <DayTotals totals={totals}>
                <Tag tone="neutral">{t("calculated_afterwards")}</Tag>
            </DayTotals>
            {forecast_update?.state === "updating" && (
                <Tag tone="neutral">{t("updating")}</Tag>
            )}
            {forecast_update?.state === "failed" && (
                <Notice warning>{t("renewal_failed")}</Notice>
            )}
            {day_outages && day_outages.length > 0 && (
                <DayOutages
                    outages={day_outages}
                    date={date}
                    timezone={timezone}
                />
            )}
            {(outage_scenario?.status === "unknown_impact" ||
                unknownScenarioIncident(outage_scenario ?? null)) && (
                <Notice warning>{t("unknownImpact")}</Notice>
            )}
            {value.assumed_state && !day_outages?.length && (
                <AssumedPlantState
                    state={value.assumed_state}
                    forecastDate={date}
                />
            )}
            <LatestUsableProductionNotice
                forecastDate={date}
                latestUsableDay={
                    value.forecast_basis?.latest_usable_production_day
                }
                productionFromFiles={productionFromFiles}
            />
            <DayFigureNotice {...notice} />
        </>
    );
}

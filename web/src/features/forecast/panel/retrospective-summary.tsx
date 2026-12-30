import { useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import type { Forecast } from "@/lib/api";
import { retrospectiveExport } from "@/lib/exports";
import { sectionUnavailable } from "@/lib/on-demand";
import type { components } from "@/lib/schema";
import { ExportDownload } from "@/ui/export-download";
import { useExportPlant } from "@/ui/export-plant";
import { Notice, Tag } from "@/ui/ui";
import type { PastDayComparison } from "../past-day-comparison";
import { DayFigureNotice } from "./day-total";
import { AssumedPlantState } from "./forecast-basis";
import { ForecastHeading, UnifiedFigures } from "./forecast-summary";
import type { UnifiedDayModel } from "./hourly-model";
import { LatestUsableProductionNotice } from "./latest-usable-production";
import {
    dayFigure,
    unknownScenarioIncident,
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
    model,
    today,
    value,
    rows,
    productionFromFiles = false,
    pastDay,
}: {
    forecast: Forecast;
    model: UnifiedDayModel | null;
    today: string;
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
    return (
        <>
            <ForecastHeading
                date={date}
                today={today}
                promoteActionsOnMobile
                actions={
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
                }
            />
            {pastDay?.kind !== "loading" && model && (
                <UnifiedFigures
                    model={model}
                    timezone={timezone}
                    extraTags={
                        <>
                            <Tag tone="neutral">
                                {t("calculated_afterwards")}
                            </Tag>
                            {forecast_update?.state === "updating" && (
                                <Tag tone="neutral">{t("updating")}</Tag>
                            )}
                        </>
                    }
                />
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
            {pastDay?.kind !== "loading" && (
                <DayFigureNotice
                    noDaylight={figure.noDaylight}
                    partial={
                        model ? model.primaryTotalMwh == null : figure.partial
                    }
                />
            )}
        </>
    );
}

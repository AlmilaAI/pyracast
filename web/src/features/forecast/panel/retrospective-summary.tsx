import { useTranslations } from "next-intl";
import { retrospectiveExport } from "@/lib/exports";
import { routes } from "@/lib/routes";
import type { components } from "@/lib/schema";
import { CsvDownload } from "@/ui/csv-download";
import { useExportPlant } from "@/ui/export-plant";
import { Tag } from "@/ui/ui";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { DayFigureNotice, DayTotal } from "./day-total";
import { AssumedPlantState } from "./forecast-basis";
import { ForecastHeading } from "./forecast-summary";
import { LatestUsableProductionNotice } from "./latest-usable-production";
import { dayFigure, type RetrospectiveValue } from "./model";

export function RetrospectiveSummary({
    date,
    value,
    rows,
    productionFromFiles = false,
}: {
    date: string;
    value: RetrospectiveValue;
    rows: readonly components["schemas"]["RetrospectiveIntervalOutput"][];
    productionFromFiles?: boolean;
}) {
    const t = useTranslations("Forecast");
    const plant = useExportPlant();
    const { write } = useWorkspaceCapabilities();
    const figure = dayFigure(value);
    const latestUsableProductionDay =
        value.forecast_basis?.latest_usable_production_day;
    const importHref =
        write && productionFromFiles
            ? `${routes.plant(plant.tenantId, plant.regionId, "production")}#production-import`
            : undefined;
    return (
        <>
            <ForecastHeading
                date={date}
                actions={
                    <div className="button-group">
                        <CsvDownload
                            build={() =>
                                retrospectiveExport(
                                    plant,
                                    date,
                                    rows,
                                    t("model_forecast_file"),
                                    value.forecast_basis,
                                    value.resolution_minutes,
                                )
                            }
                        />
                    </div>
                }
            >
                <div className="tags">
                    <Tag tone="neutral">{t("calculated_afterwards")}</Tag>
                </div>
                {value.assumed_state && (
                    <AssumedPlantState
                        state={value.assumed_state}
                        forecastDate={date}
                    />
                )}
            </ForecastHeading>
            <LatestUsableProductionNotice
                forecastDate={date}
                latestUsableDay={latestUsableProductionDay}
                importHref={importHref}
            />
            <DayFigureNotice {...figure} />
            {figure.energy != null && (
                <div className="stats forecast-stats">
                    <DayTotal
                        label={t("estimated_energy")}
                        value={figure.energy}
                    />
                </div>
            )}
        </>
    );
}

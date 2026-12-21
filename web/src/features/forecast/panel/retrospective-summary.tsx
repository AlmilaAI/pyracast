import { useTranslations } from "next-intl";
import { retrospectiveExport } from "@/lib/exports";
import { useFormat } from "@/lib/format/use-format";
import { routes } from "@/lib/routes";
import type { components } from "@/lib/schema";
import { CsvDownload } from "@/ui/csv-download";
import { useExportPlant } from "@/ui/export-plant";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import { DayFigureNotice, DayTotal } from "./day-total";
import {
    LatestUsableProductionLine,
    LatestUsableProductionNotice,
} from "./latest-usable-production";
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
    const format = useFormat();
    const plant = useExportPlant();
    const { manage } = useWorkspaceCapabilities();
    const figure = dayFigure(value);
    const latestUsableProductionDay =
        value.forecast_basis?.latest_usable_production_day;
    const importHref =
        manage && productionFromFiles
            ? `${routes.plant(plant.tenantId, plant.regionId, "production")}#production-import`
            : undefined;
    return (
        <>
            <div className="section-heading">
                <div>
                    <h2>{t("model_forecast")}</h2>
                    <p className="fine">{format.day(date)}</p>
                    <p className="fine">{t("model_forecast_basis")}</p>
                    <LatestUsableProductionLine
                        forecastDate={date}
                        latestUsableDay={latestUsableProductionDay}
                    />
                </div>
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
            </div>
            <LatestUsableProductionNotice
                forecastDate={date}
                latestUsableDay={latestUsableProductionDay}
                importHref={importHref}
            />
            <DayFigureNotice {...figure} />
            <div className="stats forecast-stats">
                <DayTotal label={t("estimated_energy")} value={figure.energy} />
            </div>
        </>
    );
}

import { useTranslations } from "next-intl";
import { retrospectiveExport } from "@/lib/exports";
import type { components } from "@/lib/schema";
import { ExportDownload } from "@/ui/export-download";
import { useExportPlant } from "@/ui/export-plant";
import { Tag } from "@/ui/ui";
import type { PastDayComparison } from "../past-day-comparison";
import { DayFigureNotice, DayTotals } from "./day-total";
import { AssumedPlantState } from "./forecast-basis";
import { ForecastHeading } from "./forecast-summary";
import { LatestUsableProductionNotice } from "./latest-usable-production";
import { dayFigure, summaryTotals, type RetrospectiveValue } from "./model";

export function RetrospectiveSummary({
    date,
    value,
    rows,
    productionFromFiles = false,
    pastDay,
}: {
    date: string;
    value: RetrospectiveValue;
    rows: readonly components["schemas"]["RetrospectiveIntervalOutput"][];
    productionFromFiles?: boolean;
    pastDay?: PastDayComparison;
}) {
    const t = useTranslations("Forecast");
    const plant = useExportPlant();
    const figure = dayFigure(value);
    const { totals, notice } = summaryTotals({
        figure,
        estimatedLabel: t("estimated_energy"),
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
            {value.assumed_state && (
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

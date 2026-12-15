import { useTranslations } from "next-intl";
import { retrospectiveExport } from "@/lib/exports";
import { useFormat } from "@/lib/format/use-format";
import type { components } from "@/lib/schema";
import { CsvDownload } from "@/ui/csv-download";
import { useExportPlant } from "@/ui/export-plant";
import { ForecastBasisLine } from "./forecast-basis";
import { DayFigureNotice, DayTotal } from "./day-total";
import { dayFigure, type RetrospectiveValue } from "./model";

export function RetrospectiveSummary({
    date,
    value,
    rows,
}: {
    date: string;
    value: RetrospectiveValue;
    rows: readonly components["schemas"]["RetrospectiveIntervalOutput"][];
}) {
    const t = useTranslations("Forecast");
    const format = useFormat();
    const plant = useExportPlant();
    const figure = dayFigure(value);
    return (
        <>
            <div className="section-heading">
                <div>
                    <h2>{t("model_forecast")}</h2>
                    <p className="fine">{format.day(date)}</p>
                    <p className="fine">{t("model_forecast_basis")}</p>
                    <ForecastBasisLine
                        basis={value.forecast_basis}
                        state={value.assumed_state}
                    />
                </div>
                <div className="button-group">
                    <CsvDownload
                        label={t("download_csv")}
                        build={() =>
                            retrospectiveExport(
                                plant,
                                date,
                                rows,
                                t("model_forecast_file"),
                                value.forecast_basis,
                            )
                        }
                    />
                </div>
            </div>
            <DayFigureNotice {...figure} />
            <div className="stats forecast-stats">
                <DayTotal label={t("estimated_energy")} value={figure.energy} />
            </div>
        </>
    );
}

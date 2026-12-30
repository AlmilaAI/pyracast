"use client";
import { useTranslations } from "next-intl";
import { retrospectiveExport } from "@/lib/exports";
import { ExportDownload } from "@/ui/export-download";
import { useExportPlant } from "@/ui/export-plant";
import styles from "./forecast-day-view.module.css";
import { dayFigure, daylightIntervals, type RetrospectiveValue } from "./model";

export function RetrospectiveExport({
    date,
    value,
}: {
    date: string;
    value: RetrospectiveValue;
}) {
    const t = useTranslations("Forecast");
    const plant = useExportPlant();
    const figure = dayFigure(value);
    return (
        <div className={styles.actions}>
            <ExportDownload
                build={() =>
                    retrospectiveExport(
                        plant,
                        date,
                        daylightIntervals(
                            value.intervals ?? [],
                            value.daylight,
                        ),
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
    );
}

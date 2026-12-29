"use client";
import { useTranslations } from "next-intl";
import type { Vocabulary } from "@/lib/vocabulary";
import { useExportPlant } from "@/ui/export-plant";
import styles from "./unlicensed-metering-checklist.module.css";

export function UnlicensedMeteringChecklist({
    basis,
    showPeriod = false,
}: {
    basis?: Vocabulary["MeasurementBasis"];
    showPeriod?: boolean;
}) {
    const t = useTranslations("PlantConfiguration");
    const plant = useExportPlant();
    const netExport = (basis ?? plant.measurementBasis) === "net_export";
    return (
        <>
            {showPeriod && (
                <p className="fine">
                    {t("forecastNotice.production_file_length")}
                </p>
            )}
            <div
                className={styles.checklist}
                data-unlicensed-metering-checklist=""
            >
                <div className={styles.title}>{t("fileGuide.title")}</div>
                <ol className={styles.steps}>
                    <li>
                        {netExport
                            ? t("fileGuide.meterExport")
                            : t("fileGuide.meterAc")}
                    </li>
                    <li>{t("fileGuide.fields")}</li>
                    <li>
                        {netExport
                            ? t("fileGuide.exportNet")
                            : t("fileGuide.exportAc")}
                    </li>
                </ol>
            </div>
        </>
    );
}

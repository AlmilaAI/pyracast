"use client";
import { useTranslations } from "next-intl";
import styles from "./unlicensed-metering-checklist.module.css";

export function UnlicensedMeteringChecklist() {
    const t = useTranslations("PlantConfiguration.fileGuide");
    return (
        <div className={styles.checklist} data-unlicensed-metering-checklist="">
            <div className={styles.title}>{t("title")}</div>
            <ol className={styles.steps}>
                <li>{t("meter")}</li>
                <li>{t("fields")}</li>
                <li>{t("export")}</li>
            </ol>
        </div>
    );
}

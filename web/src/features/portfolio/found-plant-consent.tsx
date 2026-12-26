"use client";
import { useTranslations } from "next-intl";
import { normalizeEic } from "@/lib/eic";
import type { DraftAnswers } from "./registration-draft";
import styles from "./found-plant-review.module.css";

export function ExchangeConsentNotice({ answers }: { answers: DraftAnswers }) {
    const t = useTranslations("PlantOnboarding");
    const code = normalizeEic(answers.eic);
    const registeredName = answers.eic_registered_name.trim();
    if (answers.licence_choice !== "licensed" || !code || !registeredName)
        return null;
    return (
        <p className={styles.consent}>
            {t("eicConsentNotice", { code, name: registeredName })}
        </p>
    );
}

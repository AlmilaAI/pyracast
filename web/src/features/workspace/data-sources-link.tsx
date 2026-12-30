"use client";

import { useLocale, useTranslations } from "next-intl";
import { publicPagePath } from "@/lib/public-paths";

export function DataSourcesLink() {
    const language = useLocale() === "tr" ? "tr" : "en";
    const t = useTranslations("Dashboard");
    return (
        <>
            {language === "tr" ? "İşlenmiş veri" : "Processed data"} ·{" "}
            <a href={publicPagePath(language, "data-sources")}>
                {t("dataSources")}
            </a>
        </>
    );
}

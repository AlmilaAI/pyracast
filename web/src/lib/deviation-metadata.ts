import type { Metadata } from "next";
import type { Language } from "@/i18n/language";
import { siteOrigin, siteName } from "./public-metadata";

export const deviationPath = {
    tr: "/tr/hesapla/sapma-maliyeti/",
    en: "/deviation-cost/",
};
export const deviationLanguages = {
    tr: siteOrigin + deviationPath.tr,
    en: siteOrigin + deviationPath.en,
    "x-default": siteOrigin + deviationPath.en,
};
export const deviationTitle = {
    tr: "Günlük ve aylık sapma maliyeti",
    en: "Daily and monthly deviation cost",
};
export function deviationMetadata(language: Language): Metadata {
    const title = deviationTitle[language] + " | " + siteName;
    const description =
        language === "tr"
            ? "Saatlik satış, düzeltilmiş KGÜP ve üretimle dengesizlik farkını ve KÜPST’yi hesaplayın. Sonucu Excel’e indirin."
            : "Check imbalance against PTF and KÜPST from hourly sales, corrected schedules and output. Download the results in Excel.";
    const canonical = deviationPath[language];
    return {
        title: { absolute: title },
        description,
        alternates: { canonical, languages: deviationLanguages },
        openGraph: {
            title,
            description,
            url: canonical,
            siteName,
            locale: language === "tr" ? "tr_TR" : "en_GB",
        },
    };
}

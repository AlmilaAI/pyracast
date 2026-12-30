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
    tr: "Aylık dengesizlik ve KÜPST hesaplama",
    en: "Monthly imbalance and KÜPST calculator",
};
export function deviationMetadata(language: Language): Metadata {
    const title = deviationTitle[language] + " | " + siteName;
    const description =
        language === "tr"
            ? "Saatlik satış, KGÜP ve üretimle dengesizlik ve KÜPST maliyetini hesaplayın. Sonucu Excel’e indirin."
            : "Work out monthly imbalance and KÜPST from hourly sale, KGÜP and output. Download the result in Excel.";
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

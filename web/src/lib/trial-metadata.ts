import type { Metadata } from "next";
import type { Language } from "@/i18n/language";
import { siteName } from "./public-metadata";

export const trialPaths = {
    en: "/30-day-trial/",
    tr: "/tr/30-gun-deneme/",
} as const satisfies Record<Language, string>;

export const trialSamples = {
    en: "/samples/pyracast-30-day-trial.xlsx",
    tr: "/samples/pyracast-30-gun-deneme.xlsx",
} as const satisfies Record<Language, string>;

export const trialPreviews = {
    en: {
        src: "/solar/trial-results-en.webp",
        width: 1071,
        height: 1002,
    },
    tr: {
        src: "/solar/trial-results-tr.webp",
        width: 1071,
        height: 1002,
    },
} as const satisfies Record<
    Language,
    { src: string; width: number; height: number }
>;

export const trialUpdated = "2026-12-30";

const copy: Record<
    Language,
    { title: string; description: string; locale: string; alternate: string }
> = {
    en: {
        title: "30-day solar forecast comparison",
        description:
            "Compare your solar forecast, Pyracast forecast and output side by side for 30 days in your own Excel workbook without sharing data.",
        locale: "en_US",
        alternate: "tr_TR",
    },
    tr: {
        title: "30 gün yan yana tahmin karşılaştırması",
        description:
            "Sizin tahmininizi, Pyracast tahminini ve üretimi kendi Excel dosyanızda 30 gün yan yana karşılaştırın.",
        locale: "tr_TR",
        alternate: "en_US",
    },
};

export function trialOtherLanguage(language: Language): Language {
    return language === "en" ? "tr" : "en";
}

export function trialMetadata(language: Language): Metadata {
    const entry = copy[language];
    const canonical = trialPaths[language];
    return {
        title: { absolute: `${entry.title} | ${siteName}` },
        description: entry.description,
        alternates: {
            canonical,
            languages: {
                en: trialPaths.en,
                tr: trialPaths.tr,
                "x-default": trialPaths.en,
            },
        },
        robots: { index: true, follow: true },
        openGraph: {
            title: `${entry.title} | ${siteName}`,
            description: entry.description,
            siteName,
            url: canonical,
            type: "article",
            locale: entry.locale,
            alternateLocale: entry.alternate,
        },
        twitter: {
            card: "summary",
            title: `${entry.title} | ${siteName}`,
            description: entry.description,
        },
    };
}

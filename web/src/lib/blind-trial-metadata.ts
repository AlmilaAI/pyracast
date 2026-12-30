import type { Metadata } from "next";
import type { Language } from "@/i18n/language";
import { siteName } from "./public-metadata";

export const blindTrialPaths = {
    en: "/blind-trial/",
    tr: "/tr/kor-deneme/",
} as const satisfies Record<Language, string>;

export const blindTrialSamples = {
    en: "/samples/pyracast-blind-trial.xlsx",
    tr: "/samples/pyracast-kor-deneme.xlsx",
} as const satisfies Record<Language, string>;

export const blindTrialUpdated = "2026-12-30";

const copy: Record<
    Language,
    { title: string; description: string; locale: string; alternate: string }
> = {
    en: {
        title: "30-day blind solar forecast trial",
        description:
            "Run a 30-day prospective blind solar forecast trial in your own Excel workbook against one fixed D-1 market cutoff, with common daylight hours, outage rules and delivery counts.",
        locale: "en_US",
        alternate: "tr_TR",
    },
    tr: {
        title: "30 günlük kör güneş tahmini denemesi",
        description:
            "Tek D-1 kesim saati, ortak gün ışığı saatleri, duruş kuralı ve teslim sayımıyla 30 günlük kör güneş tahmini denemesini kendi Excel çalışma kitabınızda puanlayın.",
        locale: "tr_TR",
        alternate: "en_US",
    },
};

export function blindTrialOtherLanguage(language: Language): Language {
    return language === "en" ? "tr" : "en";
}

export function blindTrialMetadata(language: Language): Metadata {
    const entry = copy[language];
    const canonical = blindTrialPaths[language];
    return {
        title: { absolute: `${entry.title} | ${siteName}` },
        description: entry.description,
        alternates: {
            canonical,
            languages: {
                en: blindTrialPaths.en,
                tr: blindTrialPaths.tr,
                "x-default": blindTrialPaths.en,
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

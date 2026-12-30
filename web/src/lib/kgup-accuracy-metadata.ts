import type { Metadata } from "next";
import type { Language } from "@/i18n/language";
import { kgupAccuracyFile } from "./kgup-accuracy-file";
import { previewImage, siteName } from "./public-metadata";

export function kgupAccuracyPath(language: Language): string {
    return language === "tr"
        ? "/tr/kgup-tahmini-dogrulugu/"
        : "/kgup-forecast-accuracy/";
}

export function isKgupAccuracyPath(path: string): boolean {
    return path === kgupAccuracyPath("tr") || path === kgupAccuracyPath("en");
}

export function kgupAccuracyOpen(): boolean {
    return kgupAccuracyFile !== null;
}

export const kgupAccuracyAlternates = {
    en: kgupAccuracyPath("en"),
    tr: kgupAccuracyPath("tr"),
    "x-default": kgupAccuracyPath("en"),
} as const;

const texts = {
    tr: {
        title: "KGÜP tahmini doğruluğu: model tahmini ve ilk KGÜP",
        description:
            "Bugünkü modelimiz o gün çalışsaydı ne tahmin ederdi? Lisanslı güneş santrallerinde model tahmininin ve ilk KGÜP'ün üretimden farkı, YEKDEM ve diğer santraller için ay ay.",
    },
    en: {
        title: "KGÜP forecast accuracy: model forecast and first KGÜP",
        description:
            "What would our current model have forecast had it been running that day? Its error and that of the first KGÜP at licensed solar plants in Türkiye, YEKDEM and other, by month.",
    },
} as const;

export function kgupAccuracyMetadata(language: Language): Metadata {
    const { title, description } = texts[language];
    const fullTitle = `${title} | ${siteName}`;
    const canonical = kgupAccuracyPath(language);
    const image = previewImage(language);
    return {
        title: { absolute: fullTitle },
        description,
        alternates: { canonical, languages: kgupAccuracyAlternates },
        robots: { index: true, follow: true },
        openGraph: {
            title: fullTitle,
            description,
            siteName,
            url: canonical,
            type: "website",
            locale: language === "tr" ? "tr_TR" : "en_US",
            alternateLocale: language === "tr" ? "en_US" : "tr_TR",
            images: [{ ...image, width: 1200, height: 630 }],
        },
        twitter: {
            card: "summary_large_image",
            title: fullTitle,
            description,
            images: [image],
        },
    };
}

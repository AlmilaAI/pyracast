import type { Metadata } from "next";
import type { Language } from "@/i18n/language";
import { inPartOf } from "./format/turkish-number";
import { kgupAccuracyFile, type AccuracyFile } from "./kgup-accuracy-file";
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
        description: (closer: number, plants: number) =>
            `Pyracast'in bugünkü modeli ${plants} lisanslı güneş santralinin ${inPartOf(closer)} üretime ilk KGÜP'ten daha yakın. YEKDEM ve diğer santraller için ay ay sonuçlar.`,
    },
    en: {
        title: "KGÜP forecast accuracy: model forecast and first KGÜP",
        description: (closer: number, plants: number) =>
            `At ${closer} of ${plants} licensed solar plants in Türkiye, Pyracast's current model is closer to output than the first KGÜP. Results by month, YEKDEM and other.`,
    },
} as const;

export function kgupAccuracyText(
    language: Language,
    { total: { yekdem, other } }: AccuracyFile,
) {
    const { title, description } = texts[language];
    return {
        title,
        description: description(
            yekdem.model_closer + other.model_closer,
            yekdem.plants + other.plants,
        ),
    };
}

export function kgupAccuracyMetadata(
    language: Language,
    file: AccuracyFile,
): Metadata {
    const { title, description } = kgupAccuracyText(language, file);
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

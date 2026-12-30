import type { Metadata } from "next";
import type { Language } from "@/i18n/language";
import { siteName } from "./public-metadata";

export function proofRequestPath(language: Language): string {
    return language === "tr" ? "/tr/proof-request/" : "/proof-request/";
}

export function proofRequestMetadata(language: Language): Metadata {
    const tr = language === "tr";
    const title = tr
        ? "Özel santral karşılaştırması iste"
        : "Request a private plant comparison";
    const description = tr
        ? "Güneş santraliniz için gün öncesi tahminimiz ile ilk KGÜP'ünüzün özel karşılaştırmasını isteyin."
        : "Request a private comparison of our day-ahead forecast against your solar plant's first generation schedule.";
    return {
        title: { absolute: `${title} | ${siteName}` },
        description,
        referrer: "no-referrer",
        robots: { index: false, follow: false },
        alternates: {
            canonical: proofRequestPath(language),
            languages: {
                en: proofRequestPath("en"),
                tr: proofRequestPath("tr"),
                "x-default": proofRequestPath("en"),
            },
        },
    };
}

import type { Metadata } from "next";
import {
    calculatorHubPath,
    publicPath,
    previewImage,
    siteName,
    siteOrigin,
} from "./public-metadata";

export const forecastFilePath = "/tr/hesapla/tahmin-dosyasi/";
export const forecastFileUpdated = "2026-12-29";
const forecastFilePublished = "2026-12-29";
export const forecastFileTitle =
    "Tahmini Excel'de dene: saatlik tahmin sütunu ve dosya testi";
export const forecastFileDescription =
    "Pyracast'in saatlik MWh tahmin sütununu ve örnek Excel dosyasını kendi GÖP/KGÜP şablonunuzda deneyin; ondalık, kayma ve birim hatalarını anında yakalayın.";

export function forecastFileMetadata(): Metadata {
    const image = previewImage("tr");
    return {
        title: { absolute: `${forecastFileTitle} | ${siteName}` },
        description: forecastFileDescription,
        alternates: {
            canonical: forecastFilePath,
        },
        robots: { index: true, follow: true },
        openGraph: {
            title: `${forecastFileTitle} | ${siteName}`,
            description: forecastFileDescription,
            siteName,
            url: forecastFilePath,
            type: "article",
            publishedTime: forecastFilePublished,
            modifiedTime: forecastFileUpdated,
            locale: "tr_TR",
            images: [{ ...image, width: 1200, height: 630 }],
        },
        twitter: {
            card: "summary_large_image",
            title: `${forecastFileTitle} | ${siteName}`,
            description: forecastFileDescription,
            images: [image],
        },
    };
}

export function forecastFileStructuredGraph() {
    const organization = {
        "@type": "Organization",
        "@id": `${siteOrigin}/#organization`,
        name: siteName,
        url: `${siteOrigin}/`,
    };
    const url = `${siteOrigin}${forecastFilePath}`;
    const image = previewImage("tr");
    return {
        "@graph": [
            {
                "@type": "TechArticle",
                headline: forecastFileTitle,
                description: forecastFileDescription,
                inLanguage: "tr",
                url,
                image: `${siteOrigin}${image.url}`,
                datePublished: forecastFilePublished,
                dateModified: forecastFileUpdated,
                author: organization,
                publisher: organization,
            },
            {
                "@type": "WebApplication",
                name: forecastFileTitle,
                description: forecastFileDescription,
                url,
                inLanguage: "tr",
                applicationCategory: "UtilitiesApplication",
                operatingSystem: "Any",
                isAccessibleForFree: true,
                offers: {
                    "@type": "Offer",
                    price: "0",
                    priceCurrency: "TRY",
                },
                publisher: organization,
            },
            {
                "@type": "BreadcrumbList",
                itemListElement: [
                    {
                        "@type": "ListItem",
                        position: 1,
                        name: "Ana sayfa",
                        item: siteOrigin + publicPath("tr", "home"),
                    },
                    {
                        "@type": "ListItem",
                        position: 2,
                        name: "Hesaplayıcılar",
                        item: `${siteOrigin}${calculatorHubPath}`,
                    },
                    {
                        "@type": "ListItem",
                        position: 3,
                        name: forecastFileTitle,
                        item: url,
                    },
                ],
            },
        ],
    };
}

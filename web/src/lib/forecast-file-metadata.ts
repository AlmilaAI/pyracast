import type { Metadata } from "next";
import {
    guideListPath,
    marketPages,
    previewImage,
    siteName,
    siteOrigin,
} from "./public-metadata";

export const forecastFilePath = marketPages.forecastFileTester.path;
export const forecastFileUpdated = marketPages.forecastFileTester.updated;
const forecastFilePublished = "2026-12-29";
export const forecastFileTitle = marketPages.forecastFileTester.title;
export const forecastFileDescription =
    marketPages.forecastFileTester.description;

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
                        name: "Rehberler",
                        item: `${siteOrigin}${guideListPath}`,
                    },
                    {
                        "@type": "ListItem",
                        position: 2,
                        name: forecastFileTitle,
                        item: url,
                    },
                ],
            },
        ],
    };
}

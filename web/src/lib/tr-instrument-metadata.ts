import type { Metadata } from "next";
import {
    calculatorHubPath,
    publicPath,
    previewImage,
    siteName,
    siteOrigin,
} from "./public-metadata";

type InstrumentSource = {
    readonly title: string;
    readonly url: string;
};

type TrInstrumentConfig = {
    readonly path: string;
    readonly title: string;
    readonly description: string;
    readonly published: string;
    readonly updated: string;
    readonly sources: readonly InstrumentSource[];
};

export function trInstrumentMetadata(config: TrInstrumentConfig): Metadata {
    const image = previewImage("tr");
    const fullTitle = `${config.title} | ${siteName}`;
    return {
        title: { absolute: fullTitle },
        description: config.description,
        alternates: { canonical: config.path },
        robots: { index: true, follow: true },
        openGraph: {
            title: fullTitle,
            description: config.description,
            siteName,
            url: config.path,
            type: "article",
            publishedTime: config.published,
            modifiedTime: config.updated,
            locale: "tr_TR",
            images: [{ ...image, width: 1200, height: 630 }],
        },
        twitter: {
            card: "summary_large_image",
            title: fullTitle,
            description: config.description,
            images: [image],
        },
    };
}

export function trInstrumentStructuredGraph(config: TrInstrumentConfig) {
    const organization = {
        "@type": "Organization",
        "@id": `${siteOrigin}/#organization`,
        name: siteName,
        url: `${siteOrigin}/`,
    };
    const url = `${siteOrigin}${config.path}`;
    const image = previewImage("tr");
    return {
        "@graph": [
            {
                "@type": "TechArticle",
                headline: config.title,
                description: config.description,
                inLanguage: "tr",
                url,
                image: `${siteOrigin}${image.url}`,
                datePublished: config.published,
                dateModified: config.updated,
                author: organization,
                publisher: organization,
                citation: config.sources.map(({ title, url: sourceUrl }) => ({
                    "@type": "CreativeWork",
                    name: title,
                    url: sourceUrl,
                })),
            },
            {
                "@type": "WebApplication",
                name: config.title,
                description: config.description,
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
                        name: config.title,
                        item: url,
                    },
                ],
            },
        ],
    };
}

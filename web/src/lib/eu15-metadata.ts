import type { Metadata } from "next";
import { siteName, siteOrigin } from "./public-metadata";

export const eu15Path = "/eu-15min/";
export const eu15Updated = "2026-12-29";
const eu15Published = "2026-12-29";
export const eu15Title =
    "15-minute solar imbalance and negative prices in Europe";
export const eu15Description =
    "Why an accurate hourly solar forecast still hides 15-minute SDAC imbalance, and when negative spot prices actually justify curtailment.";

const ogImage = {
    url: "/solar/eu-15min-cover-og.jpg",
    width: 1200,
    height: 630,
    alt: "European utility-scale solar array under low sun illustrating 15-minute settlement ramps",
};

export const eu15Sources = [
    {
        title: "German Renewable Energy Sources Act (EEG 2023) § 51 — Reduction of payment entitlement during negative prices",
        url: "https://www.gesetze-im-internet.de/eeg_2014/__51.html",
    },
    {
        title: "German Renewable Energy Sources Act (EEG 2023) § 51a — Extension of the support period for negative prices",
        url: "https://www.gesetze-im-internet.de/eeg_2014/__51a.html",
    },
    {
        title: "German Renewable Energy Sources Act (EEG 2023) § 100 — Transitional provisions",
        url: "https://www.gesetze-im-internet.de/eeg_2014/__100.html",
    },
    {
        title: "German Renewable Energy Sources Act (EEG 2023) Anlage 1 — Calculation of the market premium",
        url: "https://www.gesetze-im-internet.de/eeg_2014/anlage_1.html",
    },
    {
        title: "Federal Law Gazette (BGBl. 2026 I Nr. 426, promulgated 23 December 2026) — EEG 2027 reform act",
        url: "https://www.recht.bund.de/bgbl/1/2026/426/VO.html",
    },
    {
        title: "Deutscher Bundestag (BT-Drs. 21/9691, 9 December 2026) — Committee recommendation and report on EEG 2027",
        url: "https://dserver.bundestag.de/btd/21/096/2109691.pdf",
    },
    {
        title: "All NEMO Committee — Single Day-Ahead Coupling (SDAC) harmonised price limits and 15-minute MTU",
        url: "https://www.nemo-committee.eu/sdac",
    },
    {
        title: "ENTSO-E — Single Day-Ahead Coupling (SDAC)",
        url: "https://www.entsoe.eu/network_codes/cacm/implementation/sdac/",
    },
] as const;

export function eu15Metadata(): Metadata {
    return {
        title: { absolute: `${eu15Title} | ${siteName}` },
        description: eu15Description,
        alternates: {
            canonical: eu15Path,
        },
        robots: { index: true, follow: true },
        openGraph: {
            title: `${eu15Title} | ${siteName}`,
            description: eu15Description,
            siteName,
            url: eu15Path,
            type: "article",
            publishedTime: eu15Published,
            modifiedTime: eu15Updated,
            locale: "en_US",
            images: [ogImage],
        },
        twitter: {
            card: "summary_large_image",
            title: `${eu15Title} | ${siteName}`,
            description: eu15Description,
            images: [ogImage],
        },
    };
}

export function eu15StructuredGraph() {
    const organization = {
        "@type": "Organization",
        "@id": `${siteOrigin}/#organization`,
        name: siteName,
        url: `${siteOrigin}/`,
    };
    const url = `${siteOrigin}${eu15Path}`;
    return {
        "@graph": [
            {
                "@type": "TechArticle",
                headline: eu15Title,
                description: eu15Description,
                inLanguage: "en",
                url,
                image: `${siteOrigin}${ogImage.url}`,
                datePublished: eu15Published,
                dateModified: eu15Updated,
                author: organization,
                publisher: organization,
                citation: eu15Sources.map(({ title, url: sourceUrl }) => ({
                    "@type": "CreativeWork",
                    name: title,
                    url: sourceUrl,
                })),
            },
            {
                "@type": "WebApplication",
                name: eu15Title,
                description: eu15Description,
                url,
                inLanguage: "en",
                applicationCategory: "UtilitiesApplication",
                operatingSystem: "Any",
                isAccessibleForFree: true,
                offers: {
                    "@type": "Offer",
                    price: "0",
                    priceCurrency: "EUR",
                },
                publisher: organization,
            },
            {
                "@type": "BreadcrumbList",
                itemListElement: [
                    {
                        "@type": "ListItem",
                        position: 1,
                        name: "Home",
                        item: `${siteOrigin}/`,
                    },
                    {
                        "@type": "ListItem",
                        position: 2,
                        name: eu15Title,
                        item: url,
                    },
                ],
            },
        ],
    };
}

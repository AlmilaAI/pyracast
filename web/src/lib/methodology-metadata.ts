import type { Metadata } from "next";
import { siteName, siteOrigin } from "./public-metadata";

export const methodologyPath = "/how-we-measure-forecasts/";
const turkishMethodologySlug = "gecmis-gunleri-nasil-hesapliyoruz";
export const turkishMethodologyPath = `/tr/rehber/${turkishMethodologySlug}/`;
export const methodologyUpdated = "2026-12-30";
const methodologyPublished = "2026-12-29";
export const methodologyTitle = "How we measure solar forecast accuracy";
export const methodologyDescription =
    "How Pyracast compares the KGÜP forecast with the production plan and output, separates outages and curtailment, compares past days, and labels days calculated afterwards.";

export function hasTurkishMethodologyGuide(
    bundle:
        | {
              articles: readonly { meta: { path: string } }[];
              withdrawn?: readonly string[];
          }
        | null
        | undefined,
): boolean {
    return Boolean(
        bundle &&
        !bundle.withdrawn?.includes(turkishMethodologySlug) &&
        bundle.articles.some(
            ({ meta }) => meta.path === turkishMethodologyPath,
        ),
    );
}

const ogImage = {
    url: "/solar/methodology-cover-og.jpg",
    width: 1200,
    height: 630,
    alt: "Utility-scale solar array split between sunlight and cloud shadow illustrating forecast cutoff discipline",
};

export const methodologySources = [
    {
        title: "ENTSO-E — Single Day-Ahead Coupling (SDAC) day-ahead gate closure",
        url: "https://www.entsoe.eu/network_codes/cacm/implementation/sdac/",
    },
    {
        title: "All NEMO Committee — SDAC operational rules and market time unit",
        url: "https://www.nemo-committee.eu/sdac",
    },
    {
        title: "EPİAŞ — Day-Ahead Market (GÖP) and schedule deadlines",
        url: "https://www.epias.com.tr/gun-oncesi-piyasasi/surecler/",
    },
    {
        title: "IEA PVPS Task 16 — Solar resource and forecasting verification",
        url: "https://iea-pvps.org/research-tasks/solar-resource-for-high-penetration-and-large-scale-applications/",
    },
] as const;

export function methodologyMetadata(hasTurkishPair = false): Metadata {
    return {
        title: { absolute: `${methodologyTitle} | ${siteName}` },
        description: methodologyDescription,
        alternates: {
            canonical: methodologyPath,
            ...(hasTurkishPair && {
                languages: {
                    en: methodologyPath,
                    tr: turkishMethodologyPath,
                    "x-default": methodologyPath,
                },
            }),
        },
        robots: { index: true, follow: true },
        openGraph: {
            title: `${methodologyTitle} | ${siteName}`,
            description: methodologyDescription,
            siteName,
            url: methodologyPath,
            type: "article",
            publishedTime: methodologyPublished,
            modifiedTime: methodologyUpdated,
            locale: "en_US",
            ...(hasTurkishPair && { alternateLocale: "tr_TR" }),
            images: [ogImage],
        },
        twitter: {
            card: "summary_large_image",
            title: `${methodologyTitle} | ${siteName}`,
            description: methodologyDescription,
            images: [ogImage],
        },
    };
}

export function methodologyStructuredGraph() {
    const organization = {
        "@type": "Organization",
        "@id": `${siteOrigin}/#organization`,
        name: siteName,
        url: `${siteOrigin}/`,
    };
    const url = `${siteOrigin}${methodologyPath}`;
    return {
        "@graph": [
            {
                "@type": "TechArticle",
                headline: methodologyTitle,
                description: methodologyDescription,
                inLanguage: "en",
                url,
                image: `${siteOrigin}${ogImage.url}`,
                datePublished: methodologyPublished,
                dateModified: methodologyUpdated,
                author: organization,
                publisher: organization,
                citation: methodologySources.map(
                    ({ title, url: sourceUrl }) => ({
                        "@type": "CreativeWork",
                        name: title,
                        url: sourceUrl,
                    }),
                ),
            },
            {
                "@type": "WebApplication",
                name: "From forecast updates to output",
                description:
                    "Compare output with the KGÜP forecast, the last forecast before 15:30 Istanbul time on the previous day. The live forecast keeps updating as inputs change.",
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
                        name: methodologyTitle,
                        item: url,
                    },
                ],
            },
        ],
    };
}

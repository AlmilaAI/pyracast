import type { Metadata } from "next";
import { previewImage, siteName, siteOrigin } from "./public-metadata";

export const timestampAlignmentPath = "/solar-timestamp-alignment/";
export const timestampAlignmentUpdated = "2026-12-29";
const timestampAlignmentPublished = "2026-12-29";
export const timestampAlignmentTitle =
    "The Sunrise Test: Catching Interval-End, Timezone, and DST Bugs in Solar Meter Data";
export const timestampAlignmentDescription =
    "How to catch interval-start vs interval-end shifts, timezone offsets, and 23h/25h DST bugs in solar meter history—and why passing a single-day sunrise check is not enough.";

export const timestampAlignmentSources = [
    {
        title: "Open-Meteo — Solar radiation & hourly interval documentation",
        url: "https://open-meteo.com/en/docs",
    },
    {
        title: "Solcast — Evaluating accuracy of satellite irradiance and period-end timestamps",
        url: "https://solcast.com/blog/evaluating-accuracy-satellite-irradiance",
    },
    {
        title: "PVsyst — Time definition, period start, and standard time rules",
        url: "https://www.pvsyst.com/help/physical-models-used/time-definition-in-pvsyst.html",
    },
    {
        title: "ENTSO-E Transparency Platform — Response time zone (UTC) vs market day boundaries",
        url: "https://transparencyplatform.zendesk.com/hc/en-us/articles/12786431986964-Response-Time-Zone",
    },
    {
        title: "PVAnalytics — Automated time shift detection for PV time series",
        url: "https://pvanalytics.readthedocs.io/en/stable/generated/pvanalytics.quality.time.shifts_ruptures.html",
    },
    {
        title: "Solargis Knowledge Base — Time reference checks for solar telemetry",
        url: "https://kb.solargis.com/v1/docs/time-reference-checks",
    },
    {
        title: "SunCalc v2.1.4 (BSD-2-Clause) — Solar position and sunrise/sunset geometry",
        url: "https://github.com/mourner/suncalc/blob/v2.1.4/LICENSE",
    },
] as const;

export function timestampAlignmentMetadata(): Metadata {
    const image = previewImage("en");
    return {
        title: { absolute: `${timestampAlignmentTitle} | ${siteName}` },
        description: timestampAlignmentDescription,
        alternates: {
            canonical: timestampAlignmentPath,
        },
        robots: { index: true, follow: true },
        openGraph: {
            title: `${timestampAlignmentTitle} | ${siteName}`,
            description: timestampAlignmentDescription,
            siteName,
            url: timestampAlignmentPath,
            type: "article",
            publishedTime: timestampAlignmentPublished,
            modifiedTime: timestampAlignmentUpdated,
            locale: "en_US",
            images: [{ ...image, width: 1200, height: 630 }],
        },
        twitter: {
            card: "summary_large_image",
            title: `${timestampAlignmentTitle} | ${siteName}`,
            description: timestampAlignmentDescription,
            images: [image],
        },
    };
}

export function timestampAlignmentStructuredGraph() {
    const organization = {
        "@type": "Organization",
        "@id": `${siteOrigin}/#organization`,
        name: siteName,
        url: `${siteOrigin}/`,
    };
    const url = `${siteOrigin}${timestampAlignmentPath}`;
    const image = previewImage("en");
    return {
        "@graph": [
            {
                "@type": "TechArticle",
                headline: timestampAlignmentTitle,
                description: timestampAlignmentDescription,
                inLanguage: "en",
                url,
                image: `${siteOrigin}${image.url}`,
                datePublished: timestampAlignmentPublished,
                dateModified: timestampAlignmentUpdated,
                author: organization,
                publisher: organization,
                citation: timestampAlignmentSources.map(
                    ({ title, url: sourceUrl }) => ({
                        "@type": "CreativeWork",
                        name: title,
                        url: sourceUrl,
                    }),
                ),
            },
            {
                "@type": "WebApplication",
                name: "The Sunrise Test — Interactive Solar Timestamp Alignment Explorer",
                description:
                    "Browser-only solar geometry diagnostic comparing synthetic clear-day and midday-only meter series against astronomical sunrise, sunset, and true 23h/25h DST intervals.",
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
                        name: timestampAlignmentTitle,
                        item: url,
                    },
                ],
            },
        ],
    };
}

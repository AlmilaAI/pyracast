import type { Metadata } from "next";
import {
    calculatorHubPath,
    previewImage,
    publicPath,
    siteName,
    siteOrigin,
} from "./public-metadata";

export const clippingLabPath = "/tr/hesapla/kirpma/";
export const clippingLabUpdated = "2026-12-29";
const clippingLabPublished = "2026-12-29";
export const clippingLabTitle =
    "Kırpma bulutu nasıl emer? KÜPST mü pahalı, dengesizlik mi?";
export const clippingLabDescription =
    "Santral düzeyinde kırpmanın öğle bulutunu nasıl emdiğini ve düşük PTF saatlerinde KÜPST taban fiyatının dengesizliği nasıl geçtiğini deneyin.";

export const clippingLabSources = [
    {
        title: "Elektrik Piyasası Dengeleme ve Uzlaştırma Yönetmeliği (DUY md. 110)",
        url: "https://www.mevzuat.gov.tr/File/GeneratePdf?mevzuatNo=12985&mevzuatTertip=5&mevzuatTur=KurumVeKurulusYonetmeligi",
    },
    {
        title: "DUY değişikliği — 750 TL KÜPST taban fiyatı, md. 23 (RG 17.12.2024, 32755)",
        url: "https://www.resmigazete.gov.tr/eskiler/2024/12/20241217-22.htm",
    },
    {
        title: "DUY değişikliği — 2026 kademeli dengesizlik formülü, md. 17 (RG 29.12.2025, 33122)",
        url: "https://www.resmigazete.gov.tr/eskiler/2025/12/20251229-1.htm",
    },
    {
        title: "14907 ve 14911 sayılı EPDK Kurul Kararları (RG 19.10.2026, 33405)",
        url: "https://www.resmigazete.gov.tr/eskiler/2026/10/20261019-9.pdf",
    },
    {
        title: "14030 sayılı EPDK Kurul Kararı — k ve l katsayıları (RG 29.12.2025, 33122)",
        url: "https://www.resmigazete.gov.tr/eskiler/2025/12/20251229-19.pdf",
    },
    {
        title: "DUY değişikliği — 2027 metni (RG 21.01.2025, 32789)",
        url: "https://www.resmigazete.gov.tr/eskiler/2025/01/20250121-3.htm",
    },
    {
        title: "EPİAŞ Şeffaflık Platformu — PTF, SMF ve sistem yönü verileri",
        url: "https://seffaflik.epias.com.tr/",
    },
] as const;

export function clippingLabMetadata(): Metadata {
    const image = previewImage("tr");
    return {
        title: { absolute: `${clippingLabTitle} | ${siteName}` },
        description: clippingLabDescription,
        alternates: {
            canonical: clippingLabPath,
        },
        robots: { index: true, follow: true },
        openGraph: {
            title: `${clippingLabTitle} | ${siteName}`,
            description: clippingLabDescription,
            siteName,
            url: clippingLabPath,
            type: "article",
            publishedTime: clippingLabPublished,
            modifiedTime: clippingLabUpdated,
            locale: "tr_TR",
            images: [{ ...image, width: 1200, height: 630 }],
        },
        twitter: {
            card: "summary_large_image",
            title: `${clippingLabTitle} | ${siteName}`,
            description: clippingLabDescription,
            images: [image],
        },
    };
}

export function clippingLabStructuredGraph() {
    const organization = {
        "@type": "Organization",
        "@id": `${siteOrigin}/#organization`,
        name: siteName,
        url: `${siteOrigin}/`,
    };
    const url = `${siteOrigin}${clippingLabPath}`;
    return {
        "@graph": [
            {
                "@type": "TechArticle",
                headline: clippingLabTitle,
                description: clippingLabDescription,
                inLanguage: "tr",
                url,
                image: `${siteOrigin}/tr/opengraph-image`,
                datePublished: clippingLabPublished,
                dateModified: clippingLabUpdated,
                author: organization,
                publisher: organization,
                citation: clippingLabSources.map(
                    ({ title, url: sourceUrl }) => ({
                        "@type": "CreativeWork",
                        name: title,
                        url: sourceUrl,
                    }),
                ),
            },
            {
                "@type": "WebApplication",
                name: "Kırpma ve KÜPST–Dengesizlik Deneyi",
                description:
                    "Santral düzeyi DC/AC kırpmasının öğle bulutunu emme etkisini ve 2026 PTF/SMF saatlerinde KÜPST taban fiyatının dengesizlikle kıyasını gösteren etkileşimli araç.",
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
                        item: `${siteOrigin}${publicPath("tr", "home")}`,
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
                        name: clippingLabTitle,
                        item: url,
                    },
                ],
            },
        ],
    };
}

import type { Metadata } from "next";
import { languages, type Language } from "@/i18n/language";

export const siteOrigin = "https://pyracast.app";
export const siteName = "Pyracast";
export const contactEmail = "info@pyracast.app";
export const publicPages = ["home", "privacy", "terms"] as const;

// Pages about one market's law, written in that market's language only: they have no twin.
export const marketPages = {
    guideIndex: {
        market: "TR",
        language: "tr",
        path: "/tr/rehber/",
        updated: "2026-12-26",
        title: "Rehberler ve hesaplayıcılar",
        description:
            "Güneş santraliniz için üretim planını ne zaman değiştirebileceğinizi öğrenin ve plandan sapmanın bedelini hesaplayın.",
    },
    kupstGuide: {
        market: "TR",
        language: "tr",
        path: "/tr/rehber/kupst-nedir/",
        updated: "2026-12-25",
        title: "KÜPST nedir, nasıl hesaplanır?",
        description:
            "Güneş santralinde plandan sapmanın bedeli: KÜPST formülü, taban fiyat, santral türüne göre tolerans ve katsayı, rakamlı örnek ve dayandığı maddeler.",
    },
    kupstCalculator: {
        market: "TR",
        language: "tr",
        path: "/tr/hesapla/kupst/",
        updated: "2026-12-25",
        title: "KÜPST hesaplama",
        description:
            "Güneş santralinin plandan sapma tutarını bir saat veya bütün gün için TL olarak hesaplayın; her adım ve dayandığı madde görünür.",
    },
} as const satisfies Record<
    string,
    {
        market: "TR";
        language: Language;
        path: string;
        updated: string;
        title: string;
        description: string;
    }
>;
export type MarketPage = keyof typeof marketPages;
export type PublicPage = (typeof publicPages)[number] | MarketPage;

const marketPageNames = Object.keys(marketPages) as MarketPage[];

function isMarketPage(page: PublicPage): page is MarketPage {
    return page in marketPages;
}

export function publicPath(language: Language, page: PublicPage): string {
    if (isMarketPage(page))
        return marketPages[page].language === language
            ? marketPages[page].path
            : publicPath(language, "home");
    const prefix = language === "tr" ? "/tr" : "";
    return `${prefix}${page === "home" ? "" : `/${page}`}/`;
}

export function publicRoute(
    pathname: string,
): { language: Language; page: PublicPage } | undefined {
    for (const language of languages)
        for (const page of publicPages) {
            const path = publicPath(language, page);
            if (pathname === path || (path !== "/" && `${pathname}/` === path))
                return { language, page };
        }
    for (const page of marketPageNames) {
        const { language, path } = marketPages[page];
        if (pathname === path || `${pathname}/` === path)
            return { language, page };
    }
    return undefined;
}

const descriptions = {
    en: {
        home: {
            title: "Solar generation forecasts",
            description:
                "Tomorrow's hourly production forecast for your solar plant, in your inbox at 09:00 every morning, with an Excel file.",
        },
        privacy: {
            title: "Privacy policy",
            description:
                "How Pyracast handles account, plant and sign-in data, uses cookies and service providers, and responds to privacy requests.",
        },
        terms: {
            title: "Terms of use",
            description:
                "Pyracast terms: responsible use, workspace access, forecast limitations and account security.",
        },
    },
    tr: {
        home: {
            title: "Güneş enerjisi üretim tahmini",
            description:
                "Güneş santralinizin yarınki saatlik üretim tahmini her sabah 09:00'da Excel dosyasıyla e-postanızda.",
        },
        privacy: {
            title: "Gizlilik politikası",
            description:
                "Pyracast hesap, santral ve giriş verilerini nasıl işler? Çerezler, hizmet sağlayıcıları ve gizlilik başvuruları hakkında bilgi alın.",
        },
        terms: {
            title: "Kullanım koşulları",
            description:
                "Pyracast kullanım koşulları: sorumlu kullanım, çalışma alanı erişimi, tahminlerin sınırları ve hesap güvenliği.",
        },
    },
};

export function previewImage(language: Language, page: PublicPage) {
    if (page === "kupstGuide")
        return {
            url: "/identity/kupst.png",
            alt: "KÜPST — Plandan sapmanın bedeli ne kadar? Güneş panellerinin ardında yükselen güneş.",
        };
    return language === "tr"
        ? {
              url: "/tr/opengraph-image",
              alt: "Pyracast — güneş enerjisi üretim tahmini",
          }
        : {
              url: "/opengraph-image",
              alt: "Pyracast — solar generation forecasts",
          };
}

export function publicMetadata(language: Language, page: PublicPage): Metadata {
    const { title, description } = isMarketPage(page)
        ? marketPages[page]
        : descriptions[language][page];
    const canonical = publicPath(language, page);
    const twin = !isMarketPage(page);
    const image = previewImage(language, page);
    return {
        title: { absolute: `${title} | Pyracast` },
        description,
        alternates: {
            canonical,
            ...(twin && {
                languages: {
                    en: publicPath("en", page),
                    tr: publicPath("tr", page),
                    "x-default": publicPath("en", page),
                },
            }),
        },
        robots: { index: true, follow: true },
        openGraph: {
            title: `${title} | Pyracast`,
            description,
            siteName,
            url: canonical,
            type: "website",
            locale: language === "tr" ? "tr_TR" : "en_US",
            ...(twin && {
                alternateLocale: language === "tr" ? "en_US" : "tr_TR",
            }),
            images: [{ ...image, width: 1200, height: 630 }],
        },
        twitter: {
            card: "summary_large_image",
            title: `${title} | Pyracast`,
            description,
            images: [image],
        },
    };
}

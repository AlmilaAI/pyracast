import type { Metadata } from "next";
import { languages, type Language } from "@/i18n/language";
import {
    publicPagePath,
    publicPages,
    type TranslatedPublicPage,
} from "./public-paths";

export { publicPages };
export const dataSourcesUpdated = "2026-12-30";
export const siteOrigin = "https://pyracast.app";
export const siteName = "Pyracast";
export const contactEmail = "info@pyracast.app";
export const guideListPath = "/tr/rehber/";
export const guideFeedPath = "/tr/rehber/feed.xml";
export const calculatorHubPath = "/tr/hesapla/";

const marketPaths = {
    guideIndex: guideListPath,
    calculatorHub: calculatorHubPath,
    outageCalculator: "/tr/hesapla/ariza/",
    selfConsumptionCalculator: "/tr/hesapla/oz-tuketim/",
} as const;

// App-shipped market pages; guides live in content/ and load from bundle.json at runtime.
export const marketPages = {
    guideIndex: {
        market: "TR",
        language: "tr",
        path: marketPaths.guideIndex,
        updated: "2026-12-26",
        title: "GES rehberleri: KGÜP, KÜPST, dengesizlik, toplayıcı",
        description:
            "Güneş santraliniz için üretim planını ne zaman değiştirebileceğinizi öğrenin ve plandan sapmanın bedelini hesaplayın.",
    },
    calculatorHub: {
        market: "TR",
        language: "tr",
        path: marketPaths.calculatorHub,
        updated: "2026-12-30",
        title: "GES hesaplayıcıları: KÜPST, dengesizlik, KGÜP saati, arıza",
        description:
            "Plandan sapmanın bedelini, hangi saatin hâlâ düzeltilebileceğini ve ek yükün en uygun saatini güneş santraliniz için hesaplayın. Üyelik gerekmez.",
    },
    outageCalculator: {
        market: "TR",
        language: "tr",
        path: marketPaths.outageCalculator,
        updated: "2026-12-30",
        title: "GES arızası: kime, kaça kadar bildirilir? DBP, GİP ve KGÜP saatleri",
        description:
            "Kayıp gücü ve saatleri girin; toplayıcı ve DBP bildirimi, satışı ve planı hâlâ düzeltilebilen saatler ve gönderime hazır mesaj.",
    },
    selfConsumptionCalculator: {
        market: "TR",
        language: "tr",
        path: marketPaths.selfConsumptionCalculator,
        updated: "2026-12-30",
        title: "Öz tüketim hesaplama: yükü hangi saatte çalıştırmalı?",
        description:
            "Ek yükün gücünü ve süresini girin; aynı sayaçtaki güneş üretimiyle şebekeden en az elektrik çekeceğiniz saati görün.",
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
type MarketPage = keyof typeof marketPages;
export type PublicPage = TranslatedPublicPage | MarketPage;

const marketPageNames = Object.keys(marketPaths) as MarketPage[];

function isMarketPage(page: PublicPage): page is MarketPage {
    return page in marketPaths;
}

export function publicPath(language: Language, page: PublicPage): string {
    if (isMarketPage(page))
        return language === "tr"
            ? marketPaths[page]
            : publicPagePath(language, "home");
    return publicPagePath(language, page);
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
        const path = marketPaths[page];
        if (pathname === path || `${pathname}/` === path)
            return { language: "tr", page };
    }
    return undefined;
}

const descriptions = {
    en: {
        "data-sources": {
            title: "Data sources",
            description:
                "Weather, satellite, terrain and market data used by Pyracast, with sources and terms of use.",
        },
        home: {
            title: "Day-ahead solar power forecasting",
            description:
                "See your solar plant's production for tomorrow, hourly or every 15 minutes, download it in Excel, and compare past months with what you actually produced.",
        },
        privacy: {
            title: "Privacy notice",
            description:
                "What data Pyracast holds, why, for how long, which providers receive it and how to exercise your privacy rights.",
        },
        terms: {
            title: "Terms of use",
            description:
                "Pyracast terms: trials, workspace access, forecast limits, liability and ending the service.",
        },
        "data-processing": {
            title: "Data processing",
            description:
                "How Pyracast handles personal data in your workspace on your company's instructions, with providers, security and deletion rules.",
        },
        contact: {
            title: "Contact",
            description:
                "Who operates Pyracast, where it is hosted and how to reach us for support, privacy or legal requests.",
        },
    },
    tr: {
        "data-sources": {
            title: "Veri kaynakları",
            description:
                "Pyracast’in kullandığı hava, uydu, arazi ve piyasa verilerinin kaynakları ve kullanım koşulları.",
        },
        home: {
            title: "Güneş santrali (GES) üretim tahmini",
            description:
                "Güneş santralinizin yarınki üretimini saatlik veya 15 dakikalık görün, Excel olarak indirin. Geçmiş ayları gerçek üretiminizle yan yana karşılaştırın.",
        },
        privacy: {
            title: "Gizlilik ve aydınlatma",
            description:
                "Pyracast hangi verileri neden ve ne kadar süre saklar, hangi sağlayıcılar alır ve haklarınızı nasıl kullanırsınız?",
        },
        terms: {
            title: "Kullanım koşulları",
            description:
                "Pyracast kullanım koşulları: deneme, çalışma alanı erişimi, tahminlerin sınırları, sorumluluk ve sona erme.",
        },
        "data-processing": {
            title: "Veri işleme",
            description:
                "Çalışma alanınızdaki kişisel verileri şirketinizin talimatıyla nasıl işlediğimiz, sağlayıcılar, güvenlik ve silme kuralları.",
        },
        contact: {
            title: "İletişim",
            description:
                "Pyracast'i kim işletiyor, sistem nerede barındırılıyor ve destek, gizlilik ya da yasal başvurular için bize nasıl ulaşırsınız?",
        },
    },
};

export function previewImage(language: Language) {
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
    const image = previewImage(language);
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
            ...(page === "guideIndex" && {
                types: { "application/atom+xml": guideFeedPath },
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

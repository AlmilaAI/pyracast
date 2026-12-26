import type { MetadataRoute } from "next";
import { languages } from "@/i18n/language";
import { legalCopy } from "@/features/public-site/legal-copy";
import {
    marketPages,
    publicPages,
    publicPath,
    siteOrigin,
} from "@/lib/public-metadata";

export default function sitemap(): MetadataRoute.Sitemap {
    const translated = publicPages.flatMap((page) =>
        languages.map((language) => ({
            url: `${siteOrigin}${publicPath(language, page)}`,
            ...(page === "home"
                ? {}
                : { lastModified: legalCopy(language, page).updated }),
            alternates: {
                languages: {
                    en: `${siteOrigin}${publicPath("en", page)}`,
                    tr: `${siteOrigin}${publicPath("tr", page)}`,
                    "x-default": `${siteOrigin}${publicPath("en", page)}`,
                },
            },
        })),
    );
    const ofOneMarket = Object.values(marketPages).map(({ path, updated }) => ({
        url: `${siteOrigin}${path}`,
        lastModified: updated,
    }));
    return [...translated, ...ofOneMarket];
}

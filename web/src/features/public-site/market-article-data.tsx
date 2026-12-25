import {
    marketPages,
    siteName,
    siteOrigin,
    type MarketPage,
} from "@/lib/public-metadata";
import { StructuredData } from "./structured-data";

export function MarketArticleData({ page }: { page: MarketPage }) {
    const { title, description, language, path, updated } = marketPages[page];
    const organization = {
        "@type": "Organization",
        "@id": `${siteOrigin}/#organization`,
        name: siteName,
        url: `${siteOrigin}/`,
    };
    return (
        <StructuredData
            data={{
                "@type": "Article",
                headline: title,
                description,
                inLanguage: language,
                url: `${siteOrigin}${path}`,
                image: `${siteOrigin}/tr/opengraph-image`,
                dateModified: updated,
                author: organization,
                publisher: organization,
            }}
        />
    );
}

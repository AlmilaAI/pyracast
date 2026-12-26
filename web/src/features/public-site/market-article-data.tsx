import type { GuideArticle } from "@/lib/content/blocks";
import { articleLocalData, withFigures } from "@/lib/content/figures";
import type { RuleData, RuleSource } from "@/lib/market-rules";
import { previewImage, siteName, siteOrigin } from "@/lib/public-metadata";
import { StructuredData } from "./structured-data";

export function MarketArticleData({
    article,
    ruleData,
    day,
}: {
    article: GuideArticle;
    ruleData: RuleData;
    day: string;
}) {
    const { language, path, published, updated, cover, sources } = article.meta;
    const localData = articleLocalData(article.meta);
    const headline = withFigures(article.meta.title, ruleData, day, localData);
    const description = withFigures(
        article.meta.description,
        ruleData,
        day,
        localData,
    );
    const image = cover ?? previewImage(language);
    const organization = {
        "@type": "Organization",
        "@id": `${siteOrigin}/#organization`,
        name: siteName,
        url: `${siteOrigin}/`,
    };
    const citation = sources
        .map((id) => ruleData.sources[id])
        .filter((source): source is RuleSource => Boolean(source))
        .map((source) => ({
            "@type": "CreativeWork",
            name: source.title,
            url: source.url,
        }));
    return (
        <StructuredData
            data={{
                "@type": "Article",
                headline,
                description,
                inLanguage: language,
                url: `${siteOrigin}${path}`,
                image: `${siteOrigin}${image.url}`,
                datePublished: published,
                dateModified: updated,
                author: organization,
                publisher: organization,
                ...(citation.length > 0 ? { citation } : {}),
            }}
        />
    );
}

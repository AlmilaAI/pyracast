import type { GuideArticle } from "@/lib/content/blocks";
import { articleLocalData, withFigures } from "@/lib/content/figures";
import { guidePath, instrumentSlugs, kupstPath } from "@/lib/content/paths";
import type { RuleData, RuleSource } from "@/lib/market-rules";
import {
    calculatorHubPath,
    guideListPath,
    previewImage,
    publicPath,
    siteName,
    siteOrigin,
} from "@/lib/public-metadata";
import { StructuredData } from "./structured-data";

const calculatorPaths = new Set([
    kupstPath,
    guidePath(instrumentSlugs["kgup-instrument"]),
    guidePath(instrumentSlugs["imbalance-instrument"]),
]);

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
    const articleData = {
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
    };
    const isCalculatorPage = path.startsWith(calculatorHubPath);
    const breadcrumbData = {
        "@type": "BreadcrumbList",
        itemListElement: isCalculatorPage
            ? [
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
                      item: siteOrigin + calculatorHubPath,
                  },
                  {
                      "@type": "ListItem",
                      position: 3,
                      name: headline,
                      item: siteOrigin + path,
                  },
              ]
            : [
                  {
                      "@type": "ListItem",
                      position: 1,
                      name: "Rehberler",
                      item: siteOrigin + guideListPath,
                  },
                  {
                      "@type": "ListItem",
                      position: 2,
                      name: headline,
                      item: siteOrigin + path,
                  },
              ],
    };
    const graph: object[] = [articleData, breadcrumbData];
    if (calculatorPaths.has(path)) {
        graph.push({
            "@type": "WebApplication",
            name: headline,
            description,
            url: `${siteOrigin}${path}`,
            inLanguage: language,
            applicationCategory: "UtilitiesApplication",
            operatingSystem: "Any",
            isAccessibleForFree: true,
            offers: {
                "@type": "Offer",
                price: "0",
                priceCurrency: "TRY",
            },
            publisher: organization,
        });
    }
    return <StructuredData data={{ "@graph": graph }} />;
}

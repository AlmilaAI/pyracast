import type { Metadata } from "next";
import { notFound } from "next/navigation";
import { GuidePage } from "@/features/public-site/guide-page";
import type { GuideArticle } from "@/lib/content/blocks";
import { articleLocalData, withFigures } from "@/lib/content/figures";
import { requestBundle } from "@/lib/content/request";
import { plantDay } from "@/lib/format/time";
import type { RuleData } from "@/lib/market-rules";
import { guideFeedPath, previewImage, siteName } from "@/lib/public-metadata";

export const dynamic = "force-dynamic";

function articleMetadata(
    article: GuideArticle,
    ruleData: RuleData,
    day: string,
): Metadata {
    const { language, path, published, updated, cover } = article.meta;
    const localData = articleLocalData(article.meta);
    const title = withFigures(article.meta.title, ruleData, day, localData);
    const description = withFigures(
        article.meta.description,
        ruleData,
        day,
        localData,
    );
    const image = cover ?? previewImage(language);
    return {
        title: { absolute: `${title} | Pyracast` },
        description,
        alternates: {
            canonical: path,
            types: { "application/atom+xml": guideFeedPath },
        },
        robots: { index: true, follow: true },
        openGraph: {
            title: `${title} | Pyracast`,
            description,
            siteName,
            url: path,
            type: "article",
            publishedTime: published,
            modifiedTime: updated,
            locale: "tr_TR",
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

export async function generateMetadata({
    params,
}: {
    params: Promise<{ slug: string }>;
}): Promise<Metadata> {
    const { slug } = await params;
    const bundle = requestBundle();
    const article = bundle.articles.find(
        (candidate) => candidate.meta.slug === slug,
    );
    return article
        ? articleMetadata(article, bundle.ruleData, plantDay("Europe/Istanbul"))
        : {};
}

export default async function Page({
    params,
}: {
    params: Promise<{ slug: string }>;
}) {
    const { slug } = await params;
    const bundle = requestBundle();
    const article = bundle.articles.find(
        (candidate) => candidate.meta.slug === slug,
    );
    if (!article) notFound();
    return (
        <GuidePage
            article={article}
            ruleData={bundle.ruleData}
            day={plantDay("Europe/Istanbul")}
        />
    );
}

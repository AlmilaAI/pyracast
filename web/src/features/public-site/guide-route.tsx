import type { Metadata } from "next";
import type { ComponentType } from "react";
import { notFound } from "next/navigation";
import { GuidePage } from "./guide-page";
import type { GuideArticle } from "@/lib/content/blocks";
import { articleLocalData, withFigures } from "@/lib/content/figures";
import { requestBundle } from "@/lib/content/request";
import { plantDay } from "@/lib/format/time";
import type { RuleData } from "@/lib/market-rules";
import { guideFeedPath, previewImage, siteName } from "@/lib/public-metadata";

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

function guideAt(path: string) {
    const bundle = requestBundle();
    const article = bundle.articles.find(
        (candidate) => candidate.meta.path === path,
    );
    return {
        article,
        ruleData: bundle.ruleData,
        day: plantDay("Europe/Istanbul"),
    };
}

export function guideMetadata(path: string): Metadata {
    const { article, ruleData, day } = guideAt(path);
    return article ? articleMetadata(article, ruleData, day) : {};
}

export type InstrumentProps = { day: string; ruleData: RuleData };

export function GuideRoute({
    path,
    instrument: Instrument,
}: {
    path: string;
    instrument?: ComponentType<InstrumentProps>;
}) {
    const { article, ruleData, day } = guideAt(path);
    if (!article) notFound();
    return (
        <GuidePage
            article={article}
            ruleData={ruleData}
            day={day}
            instrument={
                Instrument && <Instrument day={day} ruleData={ruleData} />
            }
        />
    );
}

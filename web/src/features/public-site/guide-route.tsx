import { canPriceImbalance } from "@/lib/imbalance";
import { canPriceKupst } from "@/lib/kupst";
import { kupstPath } from "@/lib/content/paths";
import { marketSample } from "./instruments/market-days";
import { sampleDay as preferredDay } from "./instruments/day-range";
import type { Metadata } from "next";
import type { ComponentType, ReactNode } from "react";
import { notFound } from "next/navigation";
import { GuidePage } from "./guide-page";
import type { GuideArticle } from "@/lib/content/blocks";
import { articleLocalData, withFigures } from "@/lib/content/figures";
import { requestPinnedBundle } from "@/lib/content/request";
import { plantDay } from "@/lib/format/time";
import type { RuleData } from "@/lib/market-rules";
import {
    methodologyPath,
    turkishMethodologyPath,
} from "@/lib/methodology-metadata";
import { guideFeedPath, previewImage, siteName } from "@/lib/public-metadata";

function articleMetadata(
    article: GuideArticle,
    ruleData: RuleData,
    day: string,
): Metadata {
    const { language, path, published, updated, cover } = article.meta;
    const isTurkishMethod = path === turkishMethodologyPath;
    const localData = articleLocalData(article.meta);
    const title = withFigures(article.meta.title, ruleData, day, localData);
    const description = withFigures(
        article.meta.description,
        ruleData,
        day,
        localData,
    );
    const image = cover ?? previewImage(language);
    const imageSize = image.url.startsWith("/guides/")
        ? { width: 1344, height: 756 }
        : { width: 1200, height: 630 };
    return {
        title: { absolute: `${title} | Pyracast` },
        description,
        alternates: {
            canonical: path,
            ...(isTurkishMethod && {
                languages: {
                    tr: turkishMethodologyPath,
                    en: methodologyPath,
                    "x-default": methodologyPath,
                },
            }),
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
            ...(isTurkishMethod && { alternateLocale: "en_US" }),
            images: [{ ...image, ...imageSize }],
        },
        twitter: {
            card: "summary_large_image",
            title: `${title} | Pyracast`,
            description,
            images: [image],
        },
    };
}

async function guideAt(path: string) {
    const bundle = await requestPinnedBundle();
    const article = bundle.articles.find(
        (candidate) => candidate.meta.path === path,
    );
    return {
        article,
        ruleData: bundle.ruleData,
        day: plantDay("Europe/Istanbul"),
    };
}

export async function guideMetadata(path: string): Promise<Metadata> {
    const { article, ruleData, day } = await guideAt(path);
    return article ? articleMetadata(article, ruleData, day) : {};
}

export type InstrumentProps = {
    day: string;
    sampleDay: string;
    ruleData: RuleData;
};

export async function GuideRoute({
    path,
    instrument: Instrument,
    frame: Frame,
    parts,
}: {
    path: string;
    instrument?: ComponentType<InstrumentProps>;
    // Holds the state that the instrument shares with its parts.
    frame?: ComponentType<InstrumentProps & { children: ReactNode }>;
    // Further pieces of the instrument by the section they open.
    parts?: Readonly<Record<string, ComponentType<InstrumentProps>>>;
}) {
    const { article, ruleData, day } = await guideAt(path);
    if (!article) notFound();
    const { rules } = ruleData;
    const sampleDay = Frame
        ? [preferredDay, ...marketSample.dates].find((date) =>
              path === kupstPath
                  ? canPriceKupst(rules, date, "licensed")
                  : canPriceImbalance(rules, date),
          )
        : day;
    const available = !!sampleDay;
    const props = { day, ruleData, sampleDay: sampleDay ?? "" };
    const page = (
        <GuidePage
            article={article}
            {...props}
            instrument={
                available ? (
                    Instrument && <Instrument {...props} />
                ) : (
                    <p role="status">Bu dönemin oranı henüz açıklanmadı.</p>
                )
            }
            partOf={(section) => {
                const Part = parts?.[section];
                return available && Part && <Part {...props} />;
            }}
        />
    );
    return Frame && available ? <Frame {...props}>{page}</Frame> : page;
}

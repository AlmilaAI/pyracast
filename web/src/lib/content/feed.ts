import type { GuideArticle } from "@/lib/content/blocks";
import { articleLocalData, withFigures } from "@/lib/content/figures";
import {
    articleReviews,
    quarantineMessage,
    uniqueReviewNotices,
} from "@/lib/content/impact";
import { plainSectionsOf } from "@/lib/content/store";
import type { RuleData } from "@/lib/market-rules";
import {
    guideFeedPath,
    guideListPath,
    siteName,
    siteOrigin,
} from "@/lib/public-metadata";

function xmlEscape(text: string): string {
    return text
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&apos;");
}

export function buildAtomFeed(
    articles: readonly GuideArticle[],
    ruleData: RuleData,
    day: string,
): string {
    const entriesWithUpdated = articles.map((article) => {
        const notices = uniqueReviewNotices(articleReviews(article, ruleData));
        const reviewSince = notices[0]?.since;
        const effectiveUpdated =
            reviewSince && reviewSince > article.meta.updated
                ? reviewSince
                : article.meta.updated;
        return { article, notices, effectiveUpdated };
    });
    const sorted = [...entriesWithUpdated].sort((a, b) =>
        b.effectiveUpdated.localeCompare(a.effectiveUpdated),
    );
    const latest = sorted[0]?.effectiveUpdated ?? "2026-01-01";
    const feedUrl = `${siteOrigin}${guideFeedPath}`;
    const listUrl = `${siteOrigin}${guideListPath}`;

    const entries = sorted.map(({ article, notices, effectiveUpdated }) => {
        const url = `${siteOrigin}${article.meta.path}`;
        const localData = articleLocalData(article.meta);
        const title = withFigures(article.meta.title, ruleData, day, localData);
        const description = withFigures(
            article.meta.description,
            ruleData,
            day,
            localData,
        );
        const noticePrefix = notices
            .map((n) => `${quarantineMessage(n.since)} (${n.gazetteUrl})`)
            .join(" ");
        const summary = noticePrefix
            ? `${noticePrefix} ${description}`
            : description;
        const sectionsBody = plainSectionsOf(article, ruleData, day)
            .filter((section) => section.text.trim().length > 0)
            .map((section) => `${section.title}\n\n${section.text}`)
            .join("\n\n");
        const body = noticePrefix
            ? `${noticePrefix}\n\n${sectionsBody}`
            : sectionsBody;
        return [
            "  <entry>",
            `    <id>${xmlEscape(url)}</id>`,
            `    <title>${xmlEscape(title)}</title>`,
            `    <link href="${xmlEscape(url)}" rel="alternate" type="text/html"/>`,
            `    <published>${article.meta.published}T00:00:00Z</published>`,
            `    <updated>${effectiveUpdated}T00:00:00Z</updated>`,
            ...(notices.length > 0
                ? ['    <category term="under-review" label="İncelemede"/>']
                : []),
            `    <summary>${xmlEscape(summary)}</summary>`,
            `    <content type="text">${xmlEscape(body)}</content>`,
            "  </entry>",
        ].join("\n");
    });

    return [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<feed xmlns="http://www.w3.org/2005/Atom" xml:lang="tr">',
        `  <id>${xmlEscape(feedUrl)}</id>`,
        `  <title>${siteName} — Rehberler</title>`,
        `  <link href="${xmlEscape(feedUrl)}" rel="self" type="application/atom+xml"/>`,
        `  <link href="${xmlEscape(listUrl)}" rel="alternate" type="text/html"/>`,
        `  <updated>${latest}T00:00:00Z</updated>`,
        `  <author><name>${siteName}</name></author>`,
        ...entries,
        "</feed>",
        "",
    ].join("\n");
}

import type {
    Block,
    ContentBundle,
    GuideArticle,
    Inline,
} from "@/lib/content/blocks";
import { formatDay } from "@/lib/format/time";
import {
    kupstCalculatorRuleIds,
    type RuleData,
    type RuleReview,
} from "@/lib/market-rules";
import { marketPages } from "@/lib/public-metadata";

const exampleRuleIds = [
    "kupst.priceFloor",
    "kupst.tolerance.licensed",
    "kupst.coefficient.licensed",
] as const;

const placeholderRe = /\{(rule|from|before|example):([\w.]+)(?:@[^}]+)?\}/g;

export type ActiveRuleReview = RuleReview & {
    ruleId: string;
    appliesTo: string;
};

export type ImpactResult = {
    rules: string[];
    pages: { slug: string; title: string; path: string }[];
    calculators: { title: string; path: string; embedded: boolean }[];
};

export function quarantineMessage(since: string): string {
    return `Bu kural ${formatDay("tr", since)} değişti, metni yeniliyoruz.`;
}

function addTextRules(text: string, ruleData: RuleData, out: Set<string>) {
    for (const [, kind, name] of text.matchAll(placeholderRe)) {
        if (kind === "example") {
            for (const id of exampleRuleIds) {
                if (Object.hasOwn(ruleData.rules, id)) out.add(id);
            }
        } else if (name && Object.hasOwn(ruleData.rules, name)) {
            out.add(name);
        }
    }
}

function addInlineRules(
    runs: readonly Inline[],
    ruleData: RuleData,
    out: Set<string>,
) {
    for (const run of runs) {
        if (typeof run === "string") addTextRules(run, ruleData, out);
        else if ("strong" in run) addInlineRules(run.strong, ruleData, out);
        else if ("em" in run) addInlineRules(run.em, ruleData, out);
        else addInlineRules(run.link.children, ruleData, out);
    }
}

function allBlocksOf(article: GuideArticle): Block[] {
    return [
        ...article.answer,
        ...(article.exercise ? article.exercise.blocks : []),
        ...article.sections.flatMap((s) => s.blocks),
        ...article.closing,
    ];
}

function ruleIdsOfArticle(article: GuideArticle, ruleData: RuleData): string[] {
    const out = new Set<string>();
    const addText = (s: string) => addTextRules(s, ruleData, out);
    addText(article.meta.title);
    addText(article.meta.description);
    if (article.exercise) addText(article.exercise.title);
    for (const s of article.sections) addText(s.title);
    for (const block of allBlocksOf(article)) {
        switch (block.tag) {
            case "text":
                addInlineRules(block.content, ruleData, out);
                break;
            case "note":
                addText(block.text);
                break;
            case "list":
                for (const item of block.items)
                    addInlineRules(item, ruleData, out);
                break;
            case "table":
                for (const cell of block.headers)
                    addInlineRules(cell, ruleData, out);
                for (const row of block.rows)
                    for (const cell of row) addInlineRules(cell, ruleData, out);
                break;
            case "image":
                addText(block.alt);
                if (block.caption) addText(block.caption);
                break;
            case "chart":
                for (const id of block.name === "plan.window"
                    ? [
                          "plan.intradayGateBeforeDelivery",
                          "plan.updateAfterIntradayGate",
                      ]
                    : exampleRuleIds) {
                    if (Object.hasOwn(ruleData.rules, id)) out.add(id);
                }
                break;
            case "calc":
                addText(block.title);
                if (block.inputs.kind === "kupst") {
                    for (const id of kupstCalculatorRuleIds) out.add(id);
                }
                break;
            case "sources":
                for (const ref of block.refs) {
                    if (
                        "rule" in ref &&
                        Object.hasOwn(ruleData.rules, ref.rule)
                    )
                        out.add(ref.rule);
                }
                break;
        }
    }
    return [...out];
}

function activeReviewsForRules(
    ruleData: RuleData,
    ruleIds: readonly string[],
): ActiveRuleReview[] {
    const out: ActiveRuleReview[] = [];
    for (const id of ruleIds) {
        for (const v of ruleData.rules[id] ?? []) {
            if (v.underReview)
                out.push({
                    ruleId: id,
                    ...v.underReview,
                    appliesTo: v.appliesTo,
                });
        }
    }
    return out.sort((a, b) => b.since.localeCompare(a.since));
}

export function uniqueReviewNotices(
    reviews: readonly ActiveRuleReview[],
): RuleReview[] {
    const seen = new Set<string>();
    const out: RuleReview[] = [];
    for (const { since, gazetteUrl, note } of reviews) {
        const key = `${since}|${gazetteUrl}`;
        if (seen.has(key)) continue;
        seen.add(key);
        out.push({ since, gazetteUrl, ...(note ? { note } : {}) });
    }
    return out;
}

export function articleReviews(
    article: GuideArticle,
    ruleData: RuleData,
): ActiveRuleReview[] {
    return activeReviewsForRules(ruleData, ruleIdsOfArticle(article, ruleData));
}

export function kupstCalculatorReviews(ruleData: RuleData): ActiveRuleReview[] {
    return activeReviewsForRules(ruleData, kupstCalculatorRuleIds);
}

export function findImpact(
    bundle: ContentBundle,
    query: { source?: string; article?: string; rule?: string },
): ImpactResult {
    const srcQ = query.source?.trim().toLowerCase();
    const artQ = query.article?.trim().toLowerCase();
    const ruleQ = query.rule?.trim().toLowerCase();
    const matchedSources = new Set<string>();
    if (srcQ) {
        for (const [id, src] of Object.entries(bundle.ruleData.sources)) {
            if (
                id.toLowerCase() === srcQ ||
                src.title.toLowerCase().includes(srcQ) ||
                src.url.toLowerCase().includes(srcQ)
            ) {
                matchedSources.add(id);
            }
        }
    }
    const matchedRules = new Set<string>();
    for (const [id, versions] of Object.entries(bundle.ruleData.rules)) {
        const hitRule = Boolean(ruleQ) && id.toLowerCase().includes(ruleQ!);
        const hitVersion = versions.some((v) =>
            [v, ...(v.also ?? [])].some(
                (c) =>
                    Boolean(srcQ || artQ) &&
                    (!srcQ || matchedSources.has(c.sourceId)) &&
                    (!artQ || c.article.toLowerCase().includes(artQ)),
            ),
        );
        if (hitRule || hitVersion) matchedRules.add(id);
    }

    const kupstSet = new Set<string>(kupstCalculatorRuleIds);
    const touchesKupst = [...matchedRules].some((id) => kupstSet.has(id));
    const calculators: ImpactResult["calculators"] = touchesKupst
        ? [
              {
                  title: marketPages.kupstCalculator.title,
                  path: marketPages.kupstCalculator.path,
                  embedded: false,
              },
          ]
        : [];
    const pages: ImpactResult["pages"] = [];
    for (const article of bundle.articles) {
        const blocks = allBlocksOf(article);
        const byRule = ruleIdsOfArticle(article, bundle.ruleData).some((id) =>
            matchedRules.has(id),
        );
        const bySource =
            !artQ && article.meta.sources.some((s) => matchedSources.has(s));
        const byRef = blocks.some(
            (b) =>
                b.tag === "sources" &&
                b.refs.some((ref) =>
                    "rule" in ref
                        ? matchedRules.has(ref.rule)
                        : Boolean(srcQ || artQ) &&
                          (!srcQ || matchedSources.has(ref.doc)) &&
                          (!artQ || ref.article.toLowerCase().includes(artQ)),
                ),
        );
        if (!byRule && !bySource && !byRef) continue;
        pages.push({
            slug: article.meta.slug,
            title: article.meta.title,
            path: article.meta.path,
        });
        if (touchesKupst) {
            for (const b of blocks) {
                if (b.tag === "calc" && b.inputs.kind === "kupst") {
                    calculators.push({
                        title: b.title,
                        path: article.meta.path,
                        embedded: true,
                    });
                }
            }
        }
    }
    return { rules: [...matchedRules], pages, calculators };
}

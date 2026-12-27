import type { ContentBundle } from "@/lib/content/blocks";
import { allBlocksOf, ruleIdsOfArticle } from "@/lib/content/impact";
import {
    imbalanceCalculatorRuleIds,
    kupstCalculatorRuleIds,
} from "@/lib/market-rules";
import { instrumentRules } from "@/lib/content/instrument-rules";
import { kupstPath } from "@/lib/content/paths";

type ImpactResult = {
    rules: string[];
    pages: { slug: string; title: string; path: string }[];
    calculators: { title: string; path: string; embedded: boolean }[];
};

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

    const calculators: ImpactResult["calculators"] = [];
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
        for (const block of blocks) {
            if (block.tag !== "calc" && block.tag !== "instrument") continue;
            const rules =
                block.tag === "instrument"
                    ? instrumentRules[block.name]
                    : block.inputs.kind === "kupst"
                      ? kupstCalculatorRuleIds
                      : imbalanceCalculatorRuleIds;
            if (!rules.some((id) => matchedRules.has(id))) continue;
            calculators.push({
                title: block.tag === "calc" ? block.title : article.meta.title,
                path: article.meta.path,
                embedded:
                    block.tag !== "calc" ||
                    article.meta.path !== kupstPath ||
                    block.folded === true,
            });
        }
    }
    return { rules: [...matchedRules], pages, calculators };
}

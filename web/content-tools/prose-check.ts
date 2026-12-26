import Markdoc, { type Node } from "@markdoc/markdoc";
import type { ContentIssue } from "@/lib/content/blocks";
import type { MediaCatalog } from "./blocks-schema";
import {
    placeholderPattern,
    resolveExampleRef,
    resolveObservationRef,
    resolveRuleRef,
    type LocalFigureData,
} from "@/lib/content/figures";
import { mediaFilenamePattern } from "./media";
import {
    isIsoDay,
    type MarketRuleBook,
    type RuleData,
    type RuleUnit,
} from "@/lib/market-rules";

const citationPattern =
    /(?<!\d)\d+ sayılı|(?:Yönetmelik |LÜY )?madde \d+(?:\/\d+)?(?: \([a-zçğıöşü]\)(?:(?:,| ve) \([a-zçğıöşü]\))*)?/gi;
const placeholderCandidatePattern = /\{[^}\s]*\}?/g;
const barePercentPattern =
    /(?:%\s*(\d+(?:[.,]\d+)?)|\byüzde\s+(\d+(?:[.,]\d+)?)\b)/gi;
// Find the unit first, then capture its amount backwards in one pass.
const barePricePattern = /TL\/MWh(?<=((\d+(?:\.\d{3})*(?:,\d+)?)\s*TL\/MWh))/gi;
const bareMinutesPattern = /\b(\d+(?:[.,]\d+)?)\s+dakika\b/gi;
const bareFaultCountPattern = /\b(\d+)\s+arıza\b/gi;
const sampleMarketPrefix = /(?:PTF|SMF)(?:['’][a-zçğıöşü]+)?\s*(?:[:=]\s*)?$/i;
const legalPriceContext =
    /^(?:['’][a-zçğıöşü]+)?\s*(?:taban|tavan|eşik|sınır|limit)/i;

const allowedNodes = new Set([
    "document",
    "heading",
    "paragraph",
    "list",
    "item",
    "link",
    "strong",
    "em",
    "image",
    "table",
    "thead",
    "tbody",
    "tr",
    "th",
    "td",
    "hr",
    "text",
    "softbreak",
    "hardbreak",
    "tag",
    "inline",
]);
const safeLinkPattern = /^(?:\/|#|https?:\/\/|mailto:)/i;

function parseTurkishNumber(raw: string): number {
    if (raw.includes(","))
        return Number(raw.replaceAll(".", "").replace(",", "."));
    if (/^\d{1,3}(?:\.\d{3})+$/.test(raw))
        return Number(raw.replaceAll(".", ""));
    return Number(raw);
}

function bareHint(
    rules: MarketRuleBook,
    unit: RuleUnit,
    value: number,
): string {
    const ids = Object.entries(rules)
        .filter(([, vs]) =>
            vs.some((v) => v.unit === unit && Math.abs(v.value - value) < 1e-9),
        )
        .map(([id]) => id);
    if (ids.length === 1) return `write {rule:${ids[0]}}`;
    if (ids.length > 1)
        return `write ${ids.map((id) => `{rule:${id}}`).join(" or ")}`;
    return "add it to content/rules/TR/rules.json and write {rule:id}";
}

export function checkProseFigures(
    text: string,
    file: string,
    line: number,
    ruleData: RuleData,
    day: string,
    issues: ContentIssue[],
    localData?: LocalFigureData,
) {
    for (const [, kind, name, explicitDay] of text.matchAll(
        placeholderPattern,
    ) as Iterable<
        [
            string,
            "rule" | "from" | "before" | "example" | "obs",
            string,
            string | undefined,
        ]
    >) {
        if (kind === "example") {
            if (explicitDay && !isIsoDay(explicitDay)) {
                issues.push({
                    file,
                    line,
                    code: "invalid-date",
                    message: `Invalid date "${explicitDay}" on example "${name}"; write YYYY-MM-DD after @`,
                });
                continue;
            }
            const { error } = resolveExampleRef(
                name,
                ruleData,
                explicitDay ?? day,
                localData,
            );
            if (error) issues.push({ file, line, ...error });
        } else if (kind === "obs") {
            const { error } = resolveObservationRef(name, ruleData, localData);
            if (error) issues.push({ file, line, ...error });
        } else {
            const { error } = resolveRuleRef(
                ruleData.rules,
                kind,
                name,
                explicitDay,
                day,
            );
            if (error) issues.push({ file, line, ...error });
        }
    }

    const stripped = text.replaceAll(placeholderPattern, "");
    const withoutPlaceholders = stripped.replaceAll(
        placeholderCandidatePattern,
        (full) => {
            if (full.length <= 2 || !full.endsWith("}")) return full;
            issues.push({
                file,
                line,
                code: "unknown-placeholder",
                message: `Unknown placeholder "${full}"; use {rule:id}, {from:id}, {before:id}, {example:name} or {obs:name}`,
            });
            return "";
        },
    );

    const cleaned = withoutPlaceholders.replaceAll(citationPattern, "");
    const bareChecks: [
        RegExp,
        string,
        RuleUnit,
        (m: RegExpMatchArray) => number,
    ][] = [
        [
            barePercentPattern,
            "Bare legal rate",
            "ratio",
            (m) => parseTurkishNumber(m[1] ?? m[2] ?? "0") / 100,
        ],
        [
            bareMinutesPattern,
            "Bare time limit",
            "minutes",
            (m) => parseTurkishNumber(m[1] ?? "0"),
        ],
        [
            bareFaultCountPattern,
            "Bare legal limit",
            "count",
            (m) => parseTurkishNumber(m[1] ?? "0"),
        ],
    ];
    for (const [pattern, label, unit, extract] of bareChecks) {
        for (const m of cleaned.matchAll(pattern)) {
            issues.push({
                file,
                line,
                code: "bare-legal-number",
                message: `${label} "${m[0]}" in prose; ${bareHint(ruleData.rules, unit, extract(m))}`,
            });
        }
    }
    for (const {
        0: unit,
        1: full = "",
        2: amount = "",
        index,
    } of cleaned.matchAll(barePricePattern)) {
        const end = index + unit.length;
        const start = end - full.length;
        const before = cleaned.slice(Math.max(0, start - 20), start);
        const after = cleaned.slice(end, end + 24);
        if (sampleMarketPrefix.test(before) && !legalPriceContext.test(after))
            continue;
        issues.push({
            file,
            line,
            code: "bare-legal-number",
            message: `Bare legal price "${full}" in prose; ${bareHint(ruleData.rules, "TL/MWh", parseTurkishNumber(amount))}`,
        });
    }
}

export type AstCheckContext = {
    file: string;
    ruleData: RuleData;
    day: string;
    localData?: LocalFigureData;
    mediaFiles: MediaCatalog;
    issues: ContentIssue[];
    links: { href: string; line: number }[];
};

const hasDynamicExpr = (v: unknown): boolean =>
    Markdoc.Ast.isAst(v) ||
    (Array.isArray(v)
        ? v.some(hasDynamicExpr)
        : v !== null &&
          typeof v === "object" &&
          Object.values(v).some(hasDynamicExpr));

export function standaloneImageNode(paragraph: Node): Node | null {
    const kids =
        paragraph.children[0]?.type === "inline"
            ? paragraph.children[0].children
            : [];
    return kids.length === 1 && kids[0]?.type === "image" ? kids[0] : null;
}

const addIssue = (
    ctx: AstCheckContext,
    line: number,
    code: string,
    message: string,
) => ctx.issues.push({ file: ctx.file, line, code, message });

const checkText = (text: string, line: number, ctx: AstCheckContext) =>
    checkProseFigures(
        text,
        ctx.file,
        line,
        ctx.ruleData,
        ctx.day,
        ctx.issues,
        ctx.localData,
    );

function validateMarkdownImage(node: Node, line: number, ctx: AstCheckContext) {
    const src = String(node.attributes.src ?? "").trim();
    const alt = String(node.attributes.alt ?? "").trim();
    const caption =
        typeof node.attributes.title === "string"
            ? node.attributes.title.trim()
            : "";
    if (!mediaFilenamePattern.test(src))
        addIssue(
            ctx,
            line,
            "invalid-image",
            `Invalid image "${src}"; use a flat lowercase .webp, .png, .jpg, .jpeg or .svg filename in content/media/`,
        );
    else if (!ctx.mediaFiles.has(src))
        addIssue(
            ctx,
            line,
            "image-missing",
            `Image "${src}" not found in content/media/`,
        );
    else if (!ctx.mediaFiles.get(src))
        addIssue(
            ctx,
            line,
            "image-size",
            `Could not read width/height of "${src}"; add viewBox/dimensions or use {% image width=... height=... /%}`,
        );
    if (!alt)
        addIssue(
            ctx,
            line,
            "image-alt",
            `Image "${src}" requires non-empty alternative text in ![alt](...)`,
        );
    else checkText(alt, line, ctx);
    if (caption) checkText(caption, line, ctx);
}

function checkInlineChildren(
    nodes: readonly Node[],
    baseLine: number,
    ctx: AstCheckContext,
    state: { breaks: number },
) {
    for (const child of nodes) {
        if (child.type === "softbreak" || child.type === "hardbreak") {
            state.breaks++;
            continue;
        }
        const line = baseLine + state.breaks;
        if (child.type === "text") {
            checkText(String(child.attributes.content ?? ""), line, ctx);
        } else if (child.type === "link") {
            const href = String(child.attributes.href ?? "").trim();
            if (!safeLinkPattern.test(href))
                addIssue(
                    ctx,
                    line,
                    "invalid-link",
                    `Unsupported link "${href}"; use /path, #section, https:// or mailto:`,
                );
            else if (href.startsWith("/") || href.startsWith("#"))
                ctx.links.push({ href, line });
            checkInlineChildren(child.children, baseLine, ctx, state);
        } else if (child.type === "strong" || child.type === "em") {
            checkInlineChildren(child.children, baseLine, ctx, state);
        } else if (child.type === "image") {
            addIssue(
                ctx,
                line,
                "inline-image",
                "Place images on their own paragraph as ![alt](file.svg) or {% image ... /%}",
            );
        } else {
            checkAst(child, ctx);
        }
    }
}

export function checkAst(node: Node, ctx: AstCheckContext) {
    const line = (node.lines[0] ?? 0) + 1;
    if (!allowedNodes.has(node.type)) {
        addIssue(
            ctx,
            line,
            "forbidden-node",
            `Node "${node.type}" is not allowed; use prose, lists, tables, images or an allowed block tag`,
        );
        return;
    }
    if (node.type === "heading" && node.attributes.level !== 2)
        addIssue(
            ctx,
            line,
            "heading-level",
            `Heading level ${String(node.attributes.level)} is not allowed; use ##`,
        );
    for (const [attr, value] of Object.entries(node.attributes)) {
        if (hasDynamicExpr(value))
            addIssue(
                ctx,
                line,
                "dynamic-expression",
                `Dynamic expression in "${attr}" is not allowed; write a literal value`,
            );
    }
    if (node.type === "tag") {
        if (node.tag === "note")
            checkText(String(node.attributes.text ?? ""), line, ctx);
        if (node.tag === "calc")
            checkText(String(node.attributes.title ?? ""), line, ctx);
        if (node.tag === "image") {
            checkText(String(node.attributes.alt ?? ""), line, ctx);
            if (typeof node.attributes.caption === "string")
                checkText(node.attributes.caption, line, ctx);
        }
    }
    if (node.type === "paragraph") {
        const img = standaloneImageNode(node);
        if (img) {
            validateMarkdownImage(img, line, ctx);
            return;
        }
    }
    if (node.type === "inline") {
        checkInlineChildren(node.children, line, ctx, { breaks: 0 });
        return;
    }
    for (const child of node.children) checkAst(child, ctx);
}

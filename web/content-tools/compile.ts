import { instrumentSlugs } from "@/lib/content/paths";
import Markdoc, { type Node } from "@markdoc/markdoc";
import type {
    Block,
    ContentIssue,
    GuideArticle,
    GuideSection,
    Inline,
    SourceRef,
    TableAlign,
} from "@/lib/content/blocks";
import {
    buildMarkdocConfig,
    tagToBlock,
    type MediaCatalog,
} from "./blocks-schema";
import type { LocalFigureData } from "@/lib/content/figures";
import { parseFrontmatter } from "./frontmatter";
import {
    checkAst,
    checkProseFigures,
    standaloneImageNode,
} from "./prose-check";
import type { RuleData } from "@/lib/market-rules";

const trFold: Record<string, string> = {
    ç: "c",
    ğ: "g",
    ı: "i",
    İ: "i",
    ö: "o",
    ş: "s",
    ü: "u",
};
const slugify = (text: string) =>
    text
        .toLowerCase()
        .replaceAll(/[çğıİöşü]/g, (c) => trFold[c] ?? c)
        .replaceAll(/[^a-z0-9]+/g, "-")
        .replaceAll(/^-|-$/g, "");

const inlineText = (node: Node): string =>
    node.type === "text"
        ? String(node.attributes.content ?? "")
        : node.type === "softbreak" || node.type === "hardbreak"
          ? " "
          : node.children.map(inlineText).join("");

function pushText(runs: Inline[], value: string) {
    if (!value) return;
    const prev = runs.at(-1);
    if (typeof prev === "string") runs[runs.length - 1] = prev + value;
    else runs.push(value);
}

function compileInlines(nodes: readonly Node[]): Inline[] {
    const runs: Inline[] = [];
    for (const child of nodes) {
        if (child.type === "text")
            pushText(runs, String(child.attributes.content ?? ""));
        else if (child.type === "softbreak" || child.type === "hardbreak")
            pushText(runs, " ");
        else if (child.type === "strong" || child.type === "em") {
            const inner = compileInlines(child.children);
            if (inner.length > 0)
                runs.push(
                    child.type === "strong" ? { strong: inner } : { em: inner },
                );
        } else if (child.type === "link") {
            const inner = compileInlines(child.children);
            if (inner.length > 0)
                runs.push({
                    link: {
                        href: String(child.attributes.href ?? ""),
                        children: inner,
                    },
                });
        } else if (child.type === "inline") {
            for (const sub of compileInlines(child.children)) {
                if (typeof sub === "string") pushText(runs, sub);
                else runs.push(sub);
            }
        }
    }
    return runs;
}

function compileTable(node: Node): Block | null {
    const headerRow = node.children
        .find((c) => c.type === "thead")
        ?.children.find((c) => c.type === "tr");
    if (!headerRow) return null;
    const headerCells = headerRow.children.filter(
        (c) => c.type === "th" || c.type === "td",
    );
    const align: (TableAlign | null)[] = headerCells.map((c) => {
        const a = c.attributes.align;
        return a === "left" || a === "center" || a === "right" ? a : null;
    });
    const rows = (node.children.find((c) => c.type === "tbody")?.children ?? [])
        .filter((c) => c.type === "tr")
        .map((tr) =>
            tr.children
                .filter((c) => c.type === "td" || c.type === "th")
                .map((cell) => compileInlines(cell.children)),
        );
    return {
        tag: "table",
        headers: headerCells.map((cell) => compileInlines(cell.children)),
        rows,
        ...(align.some((a) => a !== null) ? { align } : {}),
    };
}

export function compileArticle(
    file: string,
    slug: string,
    raw: string,
    ruleData: RuleData,
    day: string,
    mediaFiles: MediaCatalog = new Map(),
): {
    article: GuideArticle | null;
    issues: ContentIssue[];
    links: { href: string; line: number }[];
    sectionIds: string[];
    coverLine: number;
    questionLines: number[];
} {
    const issues: ContentIssue[] = [];
    const ast = Markdoc.parse(raw);
    const { meta, links, coverLine, questionLines } = parseFrontmatter(
        ast.attributes.frontmatter as string | undefined,
        file,
        slug,
        ruleData,
        day,
        (text, line, localData) =>
            checkProseFigures(
                text,
                file,
                line,
                ruleData,
                day,
                issues,
                localData,
            ),
        issues,
    );
    const localData: LocalFigureData | undefined = meta
        ? {
              ...(meta.examples ? { examples: meta.examples } : {}),
              ...(meta.observations ? { observations: meta.observations } : {}),
          }
        : undefined;

    checkAst(ast, {
        file,
        ruleData,
        day,
        localData,
        mediaFiles,
        issues,
        links,
    });
    for (const err of Markdoc.validate(
        ast,
        buildMarkdocConfig(ruleData, mediaFiles),
    )) {
        issues.push({
            file,
            line: (err.lines[0] ?? 0) + 1,
            code: err.error.id,
            message: err.error.message,
        });
    }
    if (issues.length > 0 || !meta) {
        return {
            article: null,
            issues,
            links,
            sectionIds: [],
            coverLine,
            questionLines,
        };
    }

    const answer: Block[] = [];
    const sections: GuideSection[] = [];
    const closing: Block[] = [];
    let exercise: GuideSection | undefined;
    const seenIds = new Set<string>();
    let hasInstrument = false;
    let current: GuideSection | null = null;
    let refs: SourceRef[] = [];
    let inClosing = false;

    const flush = () => {
        if (current && refs.length > 0)
            current.blocks.push({ tag: "sources", refs });
        refs = [];
    };
    const push = (block: Block) =>
        (inClosing ? closing : current ? current.blocks : answer).push(block);

    for (const node of ast.children) {
        if (node.type === "hr") {
            flush();
            current = null;
            inClosing = true;
        } else if (node.type === "heading") {
            flush();
            inClosing = false;
            const title = inlineText(node);
            const id =
                typeof node.attributes.id === "string" && node.attributes.id
                    ? node.attributes.id
                    : slugify(title);
            if (seenIds.has(id))
                issues.push({
                    file,
                    line: (node.lines[0] ?? 0) + 1,
                    code: "duplicate-section-id",
                    message: `Duplicate section id "${id}"; use a unique {% #id %}`,
                });
            seenIds.add(id);
            current = { id, title, blocks: [] };
            if (!exercise && node.attributes.role === "exercise")
                exercise = current;
            else sections.push(current);
        } else if (node.type === "paragraph") {
            const img = standaloneImageNode(node);
            if (img) {
                const src = String(img.attributes.src ?? "").trim();
                const alt = String(img.attributes.alt ?? "").trim();
                const caption =
                    typeof img.attributes.title === "string"
                        ? img.attributes.title.trim()
                        : "";
                const { width, height } = mediaFiles.get(src)!;
                push({
                    tag: "image",
                    src,
                    alt,
                    width,
                    height,
                    ...(caption ? { caption } : {}),
                });
            } else {
                const content = compileInlines(node.children);
                if (content.length > 0) push({ tag: "text", content });
            }
        } else if (node.type === "list") {
            push({
                tag: "list",
                ordered: Boolean(node.attributes.ordered),
                items: node.children
                    .filter((c) => c.type === "item")
                    .map((item) => compileInlines(item.children)),
            });
        } else if (node.type === "table") {
            const table = compileTable(node);
            if (table) push(table);
        } else if (node.type === "tag") {
            const built = tagToBlock(node, mediaFiles);
            if (!built) continue;
            if ("source" in built) {
                if (!current)
                    issues.push({
                        file,
                        line: (node.lines[0] ?? 0) + 1,
                        code: "source-outside-section",
                        message:
                            "{% source /%} must be placed inside a ## section",
                    });
                else refs.push(built.source);
            } else {
                if (built.tag === "instrument") {
                    if (instrumentSlugs[built.name] !== slug || hasInstrument)
                        issues.push({
                            file,
                            line: (node.lines[0] ?? 0) + 1,
                            code: "instrument-placement",
                            message: `Use ${built.name} only once in ${instrumentSlugs[built.name]}.md`,
                        });
                    hasInstrument = true;
                }
                push(built);
            }
        }
    }
    flush();

    return {
        article:
            issues.length > 0
                ? null
                : {
                      meta,
                      answer,
                      ...(exercise ? { exercise } : {}),
                      sections,
                      closing,
                  },
        issues,
        links,
        sectionIds: [...seenIds],
        coverLine,
        questionLines,
    };
}

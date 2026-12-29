import { guidePath } from "@/lib/content/paths";
import YAML, { LineCounter, isMap, isNode, isSeq } from "yaml";
import { z } from "zod";
import type { ContentIssue, GuideMeta } from "@/lib/content/blocks";
import type { LocalFigureData } from "@/lib/content/figures";
import { exampleEntrySchema, observationEntrySchema } from "./rules-schema";
import { isIsoDay, type RuleData } from "@/lib/market-rules";

const isoDay = z
    .string()
    .refine(isIsoDay, "Invalid calendar date; write a real YYYY-MM-DD date");
const dataKey = /^[a-zA-Z][a-zA-Z0-9_]*$/;

const frontmatterSchema = z
    .object({
        title: z.string().trim().min(1),
        heading: z.string().trim().min(1).optional(),
        headingAccent: z.string().trim().min(1).optional(),
        description: z.string().trim().min(1),
        market: z.literal("TR"),
        language: z.literal("tr"),
        published: isoDay,
        updated: isoDay,
        checked: isoDay,
        sources: z.array(z.string().min(1)).min(1),
        cover: z
            .object({
                url: z.string().startsWith("/"),
                alt: z.string().trim().min(1),
            })
            .strict()
            .optional(),
        topic: z
            .object({
                id: z
                    .string()
                    .regex(/^[a-z0-9-]+$/)
                    .refine(
                        (id) => id !== "hesaplayicilar",
                        'topic.id "hesaplayicilar" is reserved for the calculator strip',
                    ),
                title: z.string().trim().min(1),
            })
            .strict()
            .optional(),
        questions: z
            .array(
                z
                    .object({
                        question: z.string().trim().min(1),
                        type: z.string().trim().min(1),
                        anchor: z
                            .string()
                            .regex(/^[a-z0-9-]+$/)
                            .optional(),
                        href: z.string().startsWith("/").optional(),
                    })
                    .strict()
                    .refine(
                        (q) => !(q.anchor && q.href),
                        "Write either anchor or href on a question, not both",
                    ),
            )
            .min(1)
            .optional(),
        next: z
            .object({
                question: z.string().trim().min(1),
                href: z.string().startsWith("/"),
            })
            .strict()
            .optional(),
        examples: z
            .record(z.string().regex(dataKey), exampleEntrySchema)
            .optional(),
        observations: z
            .record(z.string().regex(dataKey), observationEntrySchema)
            .optional(),
    })
    .strict()
    .refine((fm) => fm.updated >= fm.published, {
        message:
            "updated precedes published; set updated to at least published",
        path: ["updated"],
    });

function yamlLineFor(
    doc: YAML.Document,
    lc: LineCounter,
    keys: readonly PropertyKey[],
): number {
    let node: unknown = doc.contents;
    for (const key of keys) {
        if (isMap(node)) {
            const pair = node.items.find(
                (item) =>
                    isNode(item.key) &&
                    String((item.key as { value?: unknown }).value) ===
                        String(key),
            );
            if (!pair) break;
            node = pair.value ?? pair.key;
        } else if (isSeq(node) && typeof key === "number") {
            if (!node.items[key]) break;
            node = node.items[key];
        } else break;
    }
    return isNode(node) && node.range ? lc.linePos(node.range[0]).line + 1 : 1;
}

export function parseFrontmatter(
    rawFrontmatter: string | undefined,
    file: string,
    slug: string,
    ruleData: RuleData,
    day: string,
    checkProse: (
        text: string,
        line: number,
        localData?: LocalFigureData,
    ) => void,
    issues: ContentIssue[],
): {
    meta: GuideMeta | null;
    links: { href: string; line: number }[];
    coverLine: number;
    questionLines: number[];
} {
    const links: { href: string; line: number }[] = [];
    const empty = { meta: null, links, coverLine: 1, questionLines: [] };
    if (!rawFrontmatter) {
        issues.push({
            file,
            line: 1,
            code: "missing-frontmatter",
            message:
                "Missing YAML frontmatter; start the file with --- metadata",
        });
        return empty;
    }
    const lc = new LineCounter();
    const doc = YAML.parseDocument(rawFrontmatter, { lineCounter: lc });
    if (doc.errors.length > 0) {
        for (const err of doc.errors) {
            issues.push({
                file,
                line: err.pos ? lc.linePos(err.pos[0]).line + 1 : 1,
                code: "yaml-syntax",
                message: `Invalid YAML: ${err.message}`,
            });
        }
        return empty;
    }

    const lineOf = (keys: readonly PropertyKey[]) => yamlLineFor(doc, lc, keys);
    const parsed = frontmatterSchema.safeParse(doc.toJS());
    if (!parsed.success) {
        for (const err of parsed.error.issues) {
            const keyPath =
                err.code === "unrecognized_keys" && err.keys[0]
                    ? [...err.path, err.keys[0]]
                    : err.path;
            issues.push({
                file,
                line: lineOf(keyPath),
                code: err.message.includes("calendar date")
                    ? "invalid-date"
                    : "frontmatter",
                message: `${keyPath.join(".") || "frontmatter"}: ${err.message}`,
            });
        }
        return empty;
    }

    const fm = parsed.data;
    for (const field of ["published", "updated", "checked"] as const) {
        if (fm[field] > day) {
            issues.push({
                file,
                line: lineOf([field]),
                code: "future-date",
                message: `${field}: ${fm[field]} is after ${day}; use a date on or before ${day}`,
            });
        }
    }
    for (const sourceId of fm.sources) {
        if (!Object.hasOwn(ruleData.sources, sourceId)) {
            issues.push({
                file,
                line: lineOf(["sources"]),
                code: "unknown-source",
                message: `Unknown source "${sourceId}"; use one of ${Object.keys(ruleData.sources).join(", ")}`,
            });
        }
    }

    const local: LocalFigureData = {
        ...(fm.examples ? { examples: fm.examples } : {}),
        ...(fm.observations ? { observations: fm.observations } : {}),
    };
    checkProse(fm.title, lineOf(["title"]), local);
    checkProse(fm.description, lineOf(["description"]), local);
    if (fm.heading) checkProse(fm.heading, lineOf(["heading"]), local);
    if (fm.headingAccent)
        checkProse(fm.headingAccent, lineOf(["headingAccent"]), local);
    if (fm.topic) checkProse(fm.topic.title, lineOf(["topic", "title"]), local);
    const questionLines: number[] = [];
    (fm.questions ?? []).forEach((q, idx) => {
        questionLines.push(lineOf(["questions", idx, "anchor"]));
        checkProse(q.question, lineOf(["questions", idx, "question"]), local);
        checkProse(q.type, lineOf(["questions", idx, "type"]), local);
        if (q.href)
            links.push({
                href: q.href,
                line: lineOf(["questions", idx, "href"]),
            });
    });
    if (fm.next) {
        checkProse(fm.next.question, lineOf(["next", "question"]), local);
        links.push({ href: fm.next.href, line: lineOf(["next", "href"]) });
    }
    return {
        meta: { ...fm, slug, path: guidePath(slug) },
        links,
        coverLine: lineOf(["cover", "url"]),
        questionLines,
    };
}

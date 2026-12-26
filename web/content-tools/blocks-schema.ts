import { instrumentSlugs, type InstrumentName } from "@/lib/content/paths";
import Markdoc, {
    type Config,
    type Node,
    type Schema,
    type ValidationError,
} from "@markdoc/markdoc";
import { z } from "zod";
import { chartNames, type Block, type SourceRef } from "@/lib/content/blocks";
import { groupModes, systemDirections } from "@/lib/imbalance";
import { mediaFilenamePattern, type ImageSize } from "./media";
import { plantKinds } from "@/lib/kupst";
import { imbalanceRequiredRuleIds, type RuleData } from "@/lib/market-rules";

export type MediaCatalog = ReadonlyMap<string, ImageSize | null>;

type TagEntry = {
    keys: readonly string[];
    schema: z.ZodType;
    toBlock: (
        attrs: Record<string, unknown>,
        mediaFiles: MediaCatalog,
    ) => Block | { source: SourceRef };
    extra?: (
        parsed: Record<string, unknown>,
        ctx: { ruleData: RuleData; mediaFiles: MediaCatalog },
    ) => ValidationError[];
};

const kupstCalcSchema = z
    .object({
        kind: z.literal("kupst"),
        title: z.string().trim().min(1),
        plant: z.enum(plantKinds),
        plan: z.number().finite().nonnegative(),
        actual: z.number().finite(),
        ptf: z.number().finite(),
        smf: z.number().finite(),
        folded: z.boolean().optional(),
    })
    .strict();
const imbalanceCalcSchema = z
    .object({
        kind: z.literal("imbalance"),
        title: z.string().trim().min(1),
        sold: z.number().finite().nonnegative(),
        actual: z.number().finite(),
        ptf: z.number().finite(),
        smf: z.number().finite(),
        direction: z.enum(systemDirections),
        group: z.enum(groupModes),
        folded: z.boolean().optional(),
    })
    .strict();
const calcSchema = z.discriminatedUnion("kind", [
    kupstCalcSchema,
    imbalanceCalcSchema,
]);
const calcKeys = [
    ...new Set([
        ...Object.keys(kupstCalcSchema.shape),
        ...Object.keys(imbalanceCalcSchema.shape),
    ]),
];
const chartSchema = z.object({ name: z.enum(chartNames) }).strict();
const noteSchema = z.object({ text: z.string().trim().min(1) }).strict();
const imageBase = z
    .object({
        src: z
            .string()
            .regex(
                mediaFilenamePattern,
                "Use a flat lowercase .webp, .png, .jpg, .jpeg or .svg filename in content/media/",
            ),
        alt: z.string().trim().min(1),
        width: z.number().int().positive().optional(),
        height: z.number().int().positive().optional(),
        caption: z.string().trim().min(1).optional(),
    })
    .strict();
const imageSchema = imageBase.refine(
    (v) => (v.width === undefined) === (v.height === undefined),
    "Specify both width and height, or omit both to read from the image file",
);
const sourceBase = z
    .object({
        rule: z.string().optional(),
        doc: z.string().optional(),
        article: z.string().min(1).optional(),
    })
    .strict();
const sourceSchema = sourceBase.refine(
    (v) => Boolean(v.rule) !== Boolean(v.doc && v.article),
    'Write either rule="..." or both doc="..." and article="..."',
);

const err = (id: string, message: string): ValidationError => ({
    id,
    level: "error",
    message,
});

function missingImbalanceRules(ruleData: RuleData): ValidationError[] {
    return imbalanceRequiredRuleIds
        .filter((id) => !Object.hasOwn(ruleData.rules, id))
        .map((id) =>
            err(
                "unknown-rule",
                `Imbalance block requires rule "${id}" in content/rules/TR/rules.json`,
            ),
        );
}

const instrumentTags = Object.fromEntries(
    Object.keys(instrumentSlugs).map((name) => [
        name,
        {
            keys: [],
            schema: z.strictObject({}),
            toBlock: () => ({
                tag: "instrument",
                name: name as InstrumentName,
            }),
            ...(name === "imbalance-instrument" && {
                extra: (_attrs, { ruleData }) =>
                    missingImbalanceRules(ruleData),
            }),
        } satisfies TagEntry,
    ]),
);

const registry: Record<string, TagEntry> = {
    ...instrumentTags,
    calc: {
        keys: calcKeys,
        schema: calcSchema,
        toBlock: (a) => {
            const parsed = calcSchema.parse(a);
            const { title, folded, ...inputs } = parsed;
            return {
                tag: "calc",
                title,
                inputs,
                ...(folded ? { folded: true } : {}),
            };
        },
        extra: (attrs, { ruleData }) =>
            attrs.kind === "imbalance" ? missingImbalanceRules(ruleData) : [],
    },
    chart: {
        keys: Object.keys(chartSchema.shape),
        schema: chartSchema,
        toBlock: (a) => ({ tag: "chart", ...chartSchema.parse(a) }),
        extra: (attrs, { ruleData }) =>
            attrs.name === "imbalance.hour"
                ? missingImbalanceRules(ruleData)
                : [],
    },
    note: {
        keys: Object.keys(noteSchema.shape),
        schema: noteSchema,
        toBlock: (a) => ({ tag: "note", ...noteSchema.parse(a) }),
    },
    image: {
        keys: Object.keys(imageBase.shape),
        schema: imageSchema,
        toBlock: (a, mediaFiles) => {
            const img = imageSchema.parse(a);
            const size = mediaFiles.get(img.src);
            return {
                tag: "image",
                src: img.src,
                alt: img.alt,
                width: img.width ?? size?.width ?? 0,
                height: img.height ?? size?.height ?? 0,
                ...(img.caption ? { caption: img.caption } : {}),
            };
        },
        extra: (attrs, { mediaFiles }) => {
            const src = typeof attrs.src === "string" ? attrs.src : "";
            if (!mediaFiles.has(src))
                return [
                    err(
                        "image-missing",
                        `Image "${src}" not found in content/media/`,
                    ),
                ];
            if (
                !(
                    typeof attrs.width === "number" &&
                    typeof attrs.height === "number"
                ) &&
                !mediaFiles.get(src)
            ) {
                return [
                    err(
                        "image-size",
                        `Could not read width/height of "${src}"; add viewBox/dimensions or set width and height on {% image /%}`,
                    ),
                ];
            }
            return [];
        },
    },
    source: {
        keys: Object.keys(sourceBase.shape),
        schema: sourceSchema,
        toBlock: (a) => {
            const s = sourceSchema.parse(a);
            return {
                source: s.rule
                    ? { rule: s.rule }
                    : { doc: s.doc!, article: s.article! },
            };
        },
        extra: (attrs, { ruleData }) => {
            const rule = typeof attrs.rule === "string" ? attrs.rule : "";
            const doc = typeof attrs.doc === "string" ? attrs.doc : "";
            if (rule && !Object.hasOwn(ruleData.rules, rule))
                return [
                    err(
                        "unknown-rule",
                        `Unknown rule "${rule}"; use an id from content/rules/TR/rules.json`,
                    ),
                ];
            if (doc && !Object.hasOwn(ruleData.sources, doc))
                return [
                    err(
                        "unknown-source",
                        `Unknown source "${doc}"; use ${Object.keys(ruleData.sources).join(", ")}`,
                    ),
                ];
            return [];
        },
    },
};

export function buildMarkdocConfig(
    ruleData: RuleData,
    mediaFiles: MediaCatalog = new Map(),
): Config {
    const tags: Record<string, Schema> = {};
    for (const [name, entry] of Object.entries(registry)) {
        tags[name] = {
            selfClosing: true,
            ...(Object.hasOwn(instrumentSlugs, name) ? { inline: false } : {}),
            attributes: Object.fromEntries(entry.keys.map((k) => [k, {}])),
            validate(node): ValidationError[] {
                const parsed = entry.schema.safeParse(node.attributes);
                if (!parsed.success)
                    return parsed.error.issues.map((i) =>
                        err(
                            "invalid-attribute",
                            `${i.path.join(".") || name}: ${i.message}`,
                        ),
                    );
                return entry.extra
                    ? entry.extra(node.attributes, { ruleData, mediaFiles })
                    : [];
            },
        };
    }
    return {
        nodes: {
            heading: {
                ...Markdoc.nodes.heading,
                attributes: {
                    ...Markdoc.nodes.heading.attributes,
                    id: { type: String },
                    role: { type: String, matches: ["exercise"] },
                },
            },
        },
        tags,
        functions: {},
        validation: { parents: [] },
    };
}

export const tagToBlock = (
    node: Node,
    mediaFiles: MediaCatalog = new Map(),
): Block | { source: SourceRef } | null =>
    node.tag && registry[node.tag]
        ? registry[node.tag]!.toBlock(node.attributes, mediaFiles)
        : null;

import { spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import type { ContentBundle } from "@/lib/content/blocks";
import { articleLocalData, withFigures } from "@/lib/content/figures";
import { runLychee } from "./external-gates";
import type { QualityMessage } from "./quality";
import { marketPages, siteOrigin } from "@/lib/public-metadata";

const lighthouseAudits = [
    "is-crawlable",
    "document-title",
    "meta-description",
    "canonical",
    "link-text",
    "crawlable-anchors",
    "http-status-code",
    "html-has-lang",
    "image-alt",
    "color-contrast",
    "label",
    "button-name",
    "link-name",
    "heading-order",
    "meta-viewport",
    "errors-in-console",
    "deprecations",
    "inspector-issues",
] as const;

const gate = (
    file: string,
    code: string,
    message: string,
    suggestion = "",
): QualityMessage => ({
    severity: "gate",
    file,
    line: 1,
    code,
    message,
    suggestion,
});

const decodeHtml = (s: string) =>
    s
        .replaceAll("&lt;", "<")
        .replaceAll("&gt;", ">")
        .replaceAll("&quot;", '"')
        .replaceAll("&#x27;", "'")
        .replaceAll("&#39;", "'")
        .replaceAll("&amp;", "&");

function extractAttr(html: string, re1: RegExp, re2: RegExp): string | null {
    const hit = html.match(re1)?.[1] ?? html.match(re2)?.[1];
    return hit !== undefined ? decodeHtml(hit) : null;
}

const extractMeta = (html: string, name: string) =>
    extractAttr(
        html,
        new RegExp(
            `<meta[^>]+name=["']${name}["'][^>]+content=["']([^"']*)["']`,
            "i",
        ),
        new RegExp(
            `<meta[^>]+content=["']([^"']*)["'][^>]+name=["']${name}["']`,
            "i",
        ),
    );

const extractCanonical = (html: string) =>
    extractAttr(
        html,
        /<link[^>]+rel=["']canonical["'][^>]+href=["']([^"']+)["']/i,
        /<link[^>]+href=["']([^"']+)["'][^>]+rel=["']canonical["']/i,
    );

function containsType(node: unknown, targetType: string): boolean {
    if (!node || typeof node !== "object") return false;
    if (Array.isArray(node))
        return node.some((n) => containsType(n, targetType));
    const rec = node as Record<string, unknown>;
    return (
        rec["@type"] === targetType ||
        Object.values(rec).some((v) => containsType(v, targetType))
    );
}

function runLighthouse(url: string, routePath: string): QualityMessage[] {
    const profileDir = mkdtempSync(path.join(os.tmpdir(), "pyracast-lh-"));
    const lhCli = fileURLToPath(import.meta.resolve("lighthouse/cli/index.js"));
    try {
        const res = spawnSync(
            process.execPath,
            [
                lhCli,
                url,
                "--output=json",
                "--quiet",
                "--only-categories=performance,accessibility,best-practices,seo",
                `--chrome-flags=--headless=new --no-sandbox --disable-gpu --user-data-dir=${profileDir}`,
            ],
            { encoding: "utf8", timeout: 90_000, maxBuffer: 25 * 1024 * 1024 },
        );
        if (res.error || !res.stdout.trim()) {
            return [
                gate(
                    routePath,
                    "lighthouse-error",
                    `Lighthouse failed on ${url}: ${res.error?.message || res.stderr.slice(0, 200)}`,
                    "Ensure Chrome is installed and the URL serves HTTP 200",
                ),
            ];
        }
        const report = JSON.parse(res.stdout) as {
            audits?: Record<
                string,
                {
                    title?: string;
                    score?: number | null;
                    scoreDisplayMode?: string;
                    numericValue?: number;
                    displayValue?: string;
                }
            >;
        };
        const audits = report.audits ?? {};
        const out: QualityMessage[] = [];
        const isLocal = new URL(url).hostname === "127.0.0.1";
        for (const id of lighthouseAudits) {
            const a = audits[id];
            if (
                !a ||
                a.score == null ||
                a.scoreDisplayMode === "notApplicable" ||
                a.scoreDisplayMode === "informative" ||
                (id === "canonical" && isLocal)
            )
                continue;
            if (a.score < 1) {
                out.push(
                    gate(
                        routePath,
                        `lighthouse/${id}`,
                        `${a.title ?? id}${a.displayValue ? ` (${a.displayValue})` : ""}`,
                        `Fix Lighthouse audit "${id}" on ${routePath}`,
                    ),
                );
            }
        }
        const lcp = audits["largest-contentful-paint"]?.numericValue;
        if (typeof lcp === "number" && lcp > 4000)
            out.push(
                gate(
                    routePath,
                    "lighthouse/lcp",
                    `LCP is ${Math.round(lcp)} ms (> 4000 ms)`,
                ),
            );
        const cls = audits["cumulative-layout-shift"]?.numericValue;
        if (typeof cls === "number" && cls > 0.1)
            out.push(
                gate(
                    routePath,
                    "lighthouse/cls",
                    `CLS is ${cls.toFixed(3)} (> 0.100)`,
                ),
            );
        return out;
    } finally {
        rmSync(profileDir, { recursive: true, force: true });
    }
}

export async function checkRenderedPages(
    origin: string,
    bundle: ContentBundle,
    day: string,
    options: { online: boolean; skipLighthouse: boolean },
): Promise<QualityMessage[]> {
    const out: QualityMessage[] = [];
    let end = origin.length;
    while (end > 0 && origin[end - 1] === "/") end--;
    const base = origin.slice(0, end);
    const htmlRoot = mkdtempSync(path.join(os.tmpdir(), "pyracast-rendered-"));
    const savedFiles: string[] = [];

    const targets = [
        ...bundle.articles.map((article) => {
            const local = articleLocalData(article.meta);
            return {
                path: article.meta.path,
                expectedTitle: `${withFigures(article.meta.title, bundle.ruleData, day, local)} | Pyracast`,
                expectedDesc: withFigures(
                    article.meta.description,
                    bundle.ruleData,
                    day,
                    local,
                ),
                sourceUrls: article.meta.sources
                    .map((id) => bundle.ruleData.sources[id]?.url)
                    .filter((u): u is string => Boolean(u)),
                isArticle: true,
            };
        }),
        {
            path: marketPages.guideIndex.path,
            expectedTitle: `${marketPages.guideIndex.title} | Pyracast`,
            expectedDesc: marketPages.guideIndex.description,
            sourceUrls: [] as string[],
            isArticle: false,
        },
    ];

    try {
        for (const page of targets) {
            const url = `${base}${page.path}`;
            const response = await fetch(url, {
                signal: AbortSignal.timeout(15_000),
                redirect: "manual",
                headers: { Connection: "close" },
            });
            if (response.status !== 200) {
                out.push(
                    gate(
                        page.path,
                        "http-status",
                        `GET ${url} returned HTTP ${response.status}`,
                    ),
                );
                continue;
            }
            const xRobots = response.headers.get("x-robots-tag") ?? "";
            if (/noindex/i.test(xRobots))
                out.push(
                    gate(
                        page.path,
                        "noindex-header",
                        `Response carries X-Robots-Tag: ${xRobots}`,
                    ),
                );
            const html = await response.text();
            const robotsMeta = extractMeta(html, "robots") ?? "";
            if (/noindex/i.test(robotsMeta))
                out.push(
                    gate(
                        page.path,
                        "noindex-meta",
                        `Page carries <meta name="robots" content="${robotsMeta}">`,
                    ),
                );
            const title = decodeHtml(
                html.match(/<title>([^<]+)<\/title>/i)?.[1]?.trim() ?? "",
            );
            if (title !== page.expectedTitle)
                out.push(
                    gate(
                        page.path,
                        "rendered-title",
                        `Rendered <title> is "${title}", expected "${page.expectedTitle}"`,
                    ),
                );
            if ((extractMeta(html, "description") ?? "") !== page.expectedDesc)
                out.push(
                    gate(
                        page.path,
                        "rendered-description",
                        "Rendered meta description is missing or differs from source",
                    ),
                );
            const expectedCanonical = `${siteOrigin}${page.path}`;
            const canonical = extractCanonical(html);
            if (canonical !== expectedCanonical)
                out.push(
                    gate(
                        page.path,
                        "canonical",
                        `Canonical is "${canonical ?? "missing"}", expected "${expectedCanonical}"`,
                    ),
                );
            const ldBlocks: unknown[] = [];
            try {
                for (const m of html.matchAll(
                    /<script[^>]+type=["']application\/ld\+json["'][^>]*>([\s\S]*?)<\/script>/gi,
                )) {
                    if (!m[1]) continue;
                    const data = JSON.parse(m[1]);
                    ldBlocks.push(data);
                    if (Array.isArray(data?.["@graph"]))
                        ldBlocks.push(...data["@graph"]);
                }
            } catch (err) {
                out.push(
                    gate(
                        page.path,
                        "jsonld-invalid",
                        `Invalid JSON-LD: ${err instanceof Error ? err.message : String(err)}`,
                    ),
                );
            }
            if (ldBlocks.some((b) => containsType(b, "FAQPage")))
                out.push(
                    gate(
                        page.path,
                        "forbidden-faqpage",
                        "FAQPage structured data is forbidden",
                    ),
                );
            if (page.isArticle) {
                const articleLd = ldBlocks.find(
                    (b) =>
                        typeof b === "object" &&
                        b !== null &&
                        (b as Record<string, unknown>)["@type"] === "Article",
                ) as Record<string, unknown> | undefined;
                if (!articleLd) {
                    out.push(
                        gate(
                            page.path,
                            "missing-article-schema",
                            "Missing Article JSON-LD structured data",
                        ),
                    );
                } else {
                    const pub = articleLd.publisher as
                        Record<string, unknown> | undefined;
                    if (!pub?.name || !pub.url)
                        out.push(
                            gate(
                                page.path,
                                "missing-publisher",
                                "Article JSON-LD lacks publisher name/url",
                            ),
                        );
                    const citedUrls = new Set(
                        (Array.isArray(articleLd.citation)
                            ? articleLd.citation
                            : []
                        )
                            .map((c) =>
                                typeof c === "string"
                                    ? c
                                    : typeof c === "object" &&
                                        c !== null &&
                                        typeof (c as Record<string, unknown>)
                                            .url === "string"
                                      ? ((c as Record<string, unknown>)
                                            .url as string)
                                      : "",
                            )
                            .filter(Boolean),
                    );
                    for (const expectedUrl of page.sourceUrls) {
                        if (!citedUrls.has(expectedUrl))
                            out.push(
                                gate(
                                    page.path,
                                    "missing-citation",
                                    `Article JSON-LD citation misses ${expectedUrl}`,
                                ),
                            );
                    }
                }
            }
            const dir = path.join(htmlRoot, page.path.replace(/^\/+/, ""));
            mkdirSync(dir, { recursive: true });
            const file = path.join(dir, "index.html");
            writeFileSync(file, html, "utf8");
            savedFiles.push(file);
            if (!options.skipLighthouse && page.isArticle)
                out.push(...runLighthouse(url, page.path));
        }

        const host = base
            .replace(/^https?:\/\//, "")
            .replaceAll(/[.*+?^${}()|[\]\\]/g, "\\$&");
        out.push(
            ...runLychee(
                [
                    "--base-url",
                    base,
                    ...(options.online
                        ? []
                        : ["--exclude", `^https?://(?!${host})`]),
                    "--exclude",
                    "^mailto:",
                    ...savedFiles,
                ],
                (fp) =>
                    `/${path.relative(htmlRoot, fp).replace(/\/index\.html$/, "/")}`,
                options.online,
            ),
        );
    } finally {
        rmSync(htmlRoot, { recursive: true, force: true });
    }
    return out;
}

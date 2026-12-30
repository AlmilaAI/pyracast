import { kupstPath, legacyKupstPath } from "@/lib/content/paths";
import { clippingLabPath } from "@/lib/clipping-lab-metadata";
import { eu15Path } from "@/lib/eu15-metadata";
import { forecastFilePath } from "@/lib/forecast-file-metadata";
import { methodologyPath } from "@/lib/methodology-metadata";
import { timestampAlignmentPath } from "@/lib/timestamp-alignment-metadata";
import { marketPages } from "@/lib/public-metadata";
import { legacyTurkishContactPath, publicPagePath } from "@/lib/public-paths";
import { existsSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { ZodError } from "zod";
import {
    SCHEMA_VERSION,
    type ContentBundle,
    type ContentIssue,
    type GuideArticle,
} from "@/lib/content/blocks";
import { compileArticle } from "./compile";
import { scanMediaDir } from "./media";
import { guideRules, marketRates, withRates } from "@/lib/content/market-file";
import { freshRegister } from "./fresh-register";
import { parseRuleData } from "./rules-schema";
import { resolveReleaseDir } from "@/lib/content/store";
import { plantDay } from "@/lib/format/time";
import type { RuleData } from "@/lib/market-rules";

const staticAppPaths = new Set<string>([
    "/",
    "/tr/",
    "/privacy/",
    "/terms/",
    "/data-processing/",
    "/contact/",
    "/tr/privacy/",
    "/tr/terms/",
    "/tr/data-processing/",
    publicPagePath("tr", "contact"),
    legacyTurkishContactPath,
    eu15Path,
    methodologyPath,
    timestampAlignmentPath,
    clippingLabPath,
    forecastFilePath,
    ...Object.values(marketPages).map((page) => page.path),
]);

const slugPattern = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;

function compareCodeUnits(a: string, b: string): number {
    if (a < b) return -1;
    if (a > b) return 1;
    return 0;
}

const defaultPublicDir = () =>
    [
        path.resolve(process.cwd(), "public"),
        path.resolve(process.cwd(), "web", "public"),
    ].find(existsSync);

function listArticles(releaseDir: string) {
    const trDir = path.join(releaseDir, "TR", "tr");
    if (!existsSync(trDir)) return [];
    return readdirSync(trDir, { withFileTypes: true })
        .filter((e) => e.isFile() && e.name.endsWith(".md"))
        .sort((a, b) => compareCodeUnits(a.name, b.name))
        .map((e) => ({
            file: path.join(trDir, e.name),
            slug: e.name.slice(0, -3),
        }));
}

export const loadRuleDataFrom = (
    releaseDir: string,
    rates = localRates(),
): RuleData =>
    withRates(
        parseRuleData(
            JSON.parse(
                readFileSync(
                    path.join(releaseDir, "rules", "TR", "rules.json"),
                    "utf8",
                ),
            ),
        ),
        rates,
    );

function localRates() {
    const root = process.env.PYRACAST_MARKET_RULES_DIR;
    if (root)
        return marketRates(
            JSON.parse(readFileSync(path.join(root, "TR.json"), "utf8")),
        );
    const cwd = process.cwd();
    return marketRates(
        freshRegister(
            path.basename(cwd) === "web" ? cwd : path.join(cwd, "web"),
        ),
    );
}

function loadWithdrawnFrom(releaseDir: string): {
    slugs: string[];
    issue?: ContentIssue;
} {
    const file = path.join(releaseDir, "withdrawn.json");
    if (!existsSync(file)) return { slugs: [] };
    try {
        const slugs = (
            JSON.parse(readFileSync(file, "utf8")) as { slugs?: unknown } | null
        )?.slugs;
        if (
            !Array.isArray(slugs) ||
            !slugs.every(
                (item): item is string =>
                    typeof item === "string" && slugPattern.test(item),
            )
        ) {
            return {
                slugs: [],
                issue: {
                    file: "withdrawn.json",
                    line: 1,
                    code: "invalid-withdrawn",
                    message:
                        "withdrawn.json must be an object with a slugs array of kebab-case slugs",
                },
            };
        }
        return { slugs: [...new Set(slugs)].sort(compareCodeUnits) };
    } catch (error) {
        return {
            slugs: [],
            issue: {
                file: "withdrawn.json",
                line: 1,
                code: "invalid-withdrawn",
                message: error instanceof Error ? error.message : String(error),
            },
        };
    }
}

export function buildContentBundle(
    root: string,
    day: string = plantDay("Europe/Istanbul"),
    publicDir: string | undefined = defaultPublicDir(),
    rates?: RuleData["rules"],
): { bundle: ContentBundle | null; issues: ContentIssue[] } {
    const issues: ContentIssue[] = [];
    const { dir: releaseDir, version } = resolveReleaseDir(root);
    let ruleData: RuleData;
    try {
        ruleData = loadRuleDataFrom(releaseDir, rates);
    } catch (error) {
        issues.push({
            file: "rules/TR/rules.json",
            line: 1,
            code: "invalid-rules",
            message:
                error instanceof ZodError
                    ? error.issues
                          .map((i) => `${i.path.join(".")}: ${i.message}`)
                          .join("; ")
                    : error instanceof Error
                      ? error.message
                      : String(error),
        });
        return { bundle: null, issues };
    }

    const { slugs: withdrawn, issue: withdrawnIssue } =
        loadWithdrawnFrom(releaseDir);
    if (withdrawnIssue) issues.push(withdrawnIssue);
    const withdrawnSet = new Set(withdrawn);
    const mediaFiles = scanMediaDir(path.join(releaseDir, "media"));

    const articles: GuideArticle[] = [];
    const byPath = new Map<string, GuideArticle>();
    const sectionIds = new Map<string, Set<string>>();
    const pendingLinks: {
        file: string;
        from: string;
        href: string;
        line: number;
    }[] = [];

    for (const entry of listArticles(releaseDir)) {
        const rel = path.relative(releaseDir, entry.file);
        if (withdrawnSet.has(entry.slug)) {
            issues.push({
                file: rel,
                line: 1,
                code: "withdrawn-slug",
                message: `Article "${entry.slug}" is listed in withdrawn.json and cannot be republished`,
            });
            continue;
        }
        const compiled = compileArticle(
            rel,
            entry.slug,
            readFileSync(entry.file, "utf8"),
            ruleData,
            day,
            mediaFiles,
        );
        issues.push(...compiled.issues);
        if (!compiled.article) continue;
        const cover = compiled.article.meta.cover;
        if (cover) {
            const missingMedia =
                cover.url.startsWith("/content-media/") &&
                !mediaFiles.has(cover.url.slice("/content-media/".length));
            const missingPublic =
                !cover.url.startsWith("/content-media/") &&
                Boolean(publicDir) &&
                !existsSync(path.join(publicDir!, cover.url.slice(1)));
            if (missingMedia || missingPublic) {
                issues.push({
                    file: rel,
                    line: compiled.coverLine,
                    code: "cover-missing",
                    message: `Cover "${cover.url}" not found`,
                });
            }
        }
        articles.push(compiled.article);
        byPath.set(compiled.article.meta.path, compiled.article);
        sectionIds.set(
            compiled.article.meta.path,
            new Set(compiled.sectionIds),
        );
        for (const link of compiled.links)
            pendingLinks.push({
                file: rel,
                from: compiled.article.meta.path,
                ...link,
            });
        (compiled.article.meta.questions ?? []).forEach((q, idx) => {
            if (q.anchor && !compiled.sectionIds.includes(q.anchor)) {
                issues.push({
                    file: rel,
                    line: compiled.questionLines[idx] ?? 1,
                    code: "broken-anchor",
                    message: `Question anchor "#${q.anchor}" does not match any section id (${compiled.sectionIds.join(", ")})`,
                });
            }
        });
    }

    for (const link of pendingLinks) {
        const hashIndex = link.href.indexOf("#");
        const rawPath =
            hashIndex >= 0 ? link.href.slice(0, hashIndex) : link.href;
        const hash =
            hashIndex >= 0 ? link.href.slice(hashIndex + 1) : undefined;
        const target =
            rawPath === legacyKupstPath
                ? kupstPath
                : rawPath === legacyTurkishContactPath
                  ? publicPagePath("tr", "contact")
                  : rawPath || link.from;
        const knownMedia =
            target.startsWith("/content-media/") &&
            mediaFiles.has(target.slice("/content-media/".length));
        if (!staticAppPaths.has(target) && !byPath.has(target) && !knownMedia) {
            issues.push({
                file: link.file,
                line: link.line,
                code: "broken-link",
                message: `Broken internal link "${link.href}"; link to an existing guide or app page`,
            });
        } else if (hash !== undefined) {
            const validAnchor =
                hash === "main-content" ||
                Boolean(sectionIds.get(target)?.has(hash));
            if (!validAnchor) {
                const known = [...(sectionIds.get(target) ?? [])]
                    .map((id) => `#${id}`)
                    .join(", ");
                issues.push({
                    file: link.file,
                    line: link.line,
                    code: "broken-anchor",
                    message: known
                        ? `Unknown anchor "#${hash}" on "${target}"; use ${known}`
                        : `Unknown anchor "#${hash}" on "${target}"`,
                });
            }
        }
    }

    return issues.length > 0
        ? { bundle: null, issues }
        : {
              bundle: {
                  schemaVersion: SCHEMA_VERSION,
                  version,
                  ruleData,
                  articles,
                  withdrawn,
              },
              issues: [],
          };
}

export function writeContentBundle(
    root: string,
    day: string = plantDay("Europe/Istanbul"),
    outFile?: string,
    rates?: RuleData["rules"],
): { bundle: ContentBundle | null; issues: ContentIssue[] } {
    const result = buildContentBundle(root, day, undefined, rates);
    if (result.bundle) {
        const target =
            outFile ?? path.join(resolveReleaseDir(root).dir, "bundle.json");
        writeFileSync(
            target,
            `${JSON.stringify({ ...result.bundle, ruleData: guideRules(result.bundle.ruleData) }, null, 4)}\n`,
            "utf8",
        );
    }
    return result;
}

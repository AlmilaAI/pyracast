import { existsSync, readFileSync } from "node:fs";
import path from "node:path";
import { analyze } from "okunur";
import type { ContentBundle } from "@/lib/content/blocks";
import { articleLocalData, withFigures } from "@/lib/content/figures";
import { quarantineMessage } from "@/lib/content/impact";
import { findImpact } from "./find-impact";

export type QualityMessage = {
    severity: "gate" | "advice" | "quarantine";
    file: string;
    line: number;
    code: string;
    message: string;
    suggestion: string;
};

const msg = (
    severity: QualityMessage["severity"],
    file: string,
    line: number,
    code: string,
    message: string,
    suggestion = "",
): QualityMessage => ({ severity, file, line, code, message, suggestion });

function frontmatterLine(raw: string, key: string): number {
    const lines = raw.split("\n");
    if (lines[0]?.trim() !== "---") return 1;
    for (let i = 1; i < lines.length && lines[i]?.trim() !== "---"; i++) {
        if (lines[i]?.trimStart().startsWith(`${key}:`)) return i + 1;
    }
    return 1;
}

export function checkArticleMeta(
    bundle: ContentBundle,
    releaseDir: string,
    day: string,
): QualityMessage[] {
    const out: QualityMessage[] = [];
    const seenTitles = new Map<string, string>();
    const seenDescs = new Map<string, string>();

    for (const article of bundle.articles) {
        const rel = path.join("TR", "tr", `${article.meta.slug}.md`);
        const full = path.join(releaseDir, rel);
        const raw = existsSync(full) ? readFileSync(full, "utf8") : "";
        const local = articleLocalData(article.meta);
        const title = withFigures(
            article.meta.title,
            bundle.ruleData,
            day,
            local,
        );
        const desc = withFigures(
            article.meta.description,
            bundle.ruleData,
            day,
            local,
        );
        const tLine = frontmatterLine(raw, "title");
        const dLine = frontmatterLine(raw, "description");

        if (title.length < 15 || title.length > 65)
            out.push(
                msg(
                    "gate",
                    rel,
                    tLine,
                    "meta-title-length",
                    `Title is ${title.length} chars ("${title}")`,
                    "Keep title between 15 and 65 characters",
                ),
            );
        if (desc.length < 70 || desc.length > 160)
            out.push(
                msg(
                    "gate",
                    rel,
                    dLine,
                    "meta-description-length",
                    `Description is ${desc.length} chars`,
                    "Keep description between 70 and 160 characters",
                ),
            );
        const tKey = title.toLowerCase();
        if (seenTitles.has(tKey))
            out.push(
                msg(
                    "gate",
                    rel,
                    tLine,
                    "duplicate-title",
                    `Duplicate title also used in ${seenTitles.get(tKey)}`,
                    "Write a distinct title",
                ),
            );
        else seenTitles.set(tKey, rel);
        const dKey = desc.toLowerCase();
        if (seenDescs.has(dKey))
            out.push(
                msg(
                    "gate",
                    rel,
                    dLine,
                    "duplicate-description",
                    `Duplicate description also used in ${seenDescs.get(dKey)}`,
                    "Write a unique description",
                ),
            );
        else seenDescs.set(dKey, rel);
        if (article.meta.sources.length === 0)
            out.push(
                msg(
                    "gate",
                    rel,
                    frontmatterLine(raw, "sources"),
                    "missing-citation",
                    "No sources listed for Article citation JSON-LD",
                    "List at least one source id in frontmatter sources",
                ),
            );
    }
    return out;
}

function withoutLinkDestinations(text: string): string {
    const chunks: string[] = [];
    let copied = 0;
    let open = text.indexOf("[");
    while (open !== -1) {
        const close = text.indexOf("]", open + 1);
        if (close === -1) break;
        let next = close + 1;
        if (close > open + 1 && text[next] === "(") {
            const end = text.indexOf(")", next + 1);
            if (end === -1) break;
            if (end > next + 1) {
                chunks.push(
                    text.slice(copied, open),
                    text.slice(open + 1, close),
                );
                copied = next = end + 1;
            }
        }
        open = text.indexOf("[", next);
    }
    chunks.push(text.slice(copied));
    return chunks.join("");
}

export function collectAdvice(
    releaseDir: string,
    mdFiles: readonly string[],
    bundle: ContentBundle | null,
    day: string,
): QualityMessage[] {
    const out: QualityMessage[] = [];
    const bySlug = new Map(
        (bundle?.articles ?? []).map((a) => [
            a.meta.slug,
            articleLocalData(a.meta),
        ]),
    );
    for (const full of mdFiles) {
        if (!existsSync(full)) continue;
        const rel = path.relative(releaseDir, full);
        const local = bySlug.get(path.basename(full, ".md"));
        const lines = readFileSync(full, "utf8").split("\n");
        let i = 0;
        if (lines[0]?.trim() === "---") {
            for (i = 1; i < lines.length && lines[i]?.trim() !== "---"; i++);
            i++;
        }
        const proseChunks: string[] = [];
        let sectionWords = 0;
        let sectionLine = 1;
        for (; i < lines.length; i++) {
            const trimmed = lines[i]?.trim() ?? "";
            if (
                !trimmed ||
                trimmed === "---" ||
                trimmed.startsWith("|") ||
                (trimmed.startsWith("{%") && trimmed.endsWith("%}"))
            )
                continue;
            if (trimmed.startsWith("## ")) {
                sectionWords = 0;
                sectionLine = i + 1;
                continue;
            }
            const rawText = withoutLinkDestinations(trimmed).replace(
                /^[-*]\s+|^\d+\.\s+/,
                "",
            );
            const text = bundle
                ? withFigures(rawText, bundle.ruleData, day, local)
                : rawText;
            if (!text) continue;
            proseChunks.push(text);
            const analyzed = analyze(text);
            const words = analyzed.counts.words;
            sectionWords += words;
            if (words > 90)
                out.push(
                    msg(
                        "advice",
                        rel,
                        i + 1,
                        "structure/long-paragraph",
                        `Paragraph has ${words} words (recommended <= 90)`,
                        "Split into two shorter paragraphs",
                    ),
                );
            let prevStart = "";
            let run = 1;
            for (const s of analyzed.sentences) {
                if (s.wordCount > 18) {
                    const snippet =
                        s.text.length > 64
                            ? `${s.text.slice(0, 61)}...`
                            : s.text;
                    out.push(
                        msg(
                            "advice",
                            rel,
                            i + 1,
                            "okunur/long-sentence",
                            `${s.wordCount}-word sentence ("${snippet}")`,
                            "Split into sentences of at most 18 words",
                        ),
                    );
                }
                const first = (
                    s.text.match(/[A-Za-zÇĞİÖŞÜçğıöşü]+/)?.[0] ?? ""
                ).toLowerCase();
                if (first && first === prevStart) {
                    if (++run === 3)
                        out.push(
                            msg(
                                "advice",
                                rel,
                                i + 1,
                                "structure/consecutive-starts",
                                `Three consecutive sentences start with "${first}"`,
                                "Vary sentence openings",
                            ),
                        );
                } else {
                    prevStart = first;
                    run = 1;
                }
            }
            if (sectionWords > 300) {
                out.push(
                    msg(
                        "advice",
                        rel,
                        sectionLine,
                        "structure/long-section",
                        "Section exceeds 300 words without a subheading",
                        "Break into two ## headings",
                    ),
                );
                sectionWords = 0;
            }
        }
        const wholeText = proseChunks.join("\n");
        if (!wholeText.trim()) continue;
        const whole = analyze(wholeText);
        if (
            whole.scores &&
            whole.averages &&
            (whole.scores.atesman.level === "zor" ||
                whole.scores.atesman.level === "cok-zor" ||
                whole.scores.bezirciYilmaz.level === "akademik")
        ) {
            out.push(
                msg(
                    "advice",
                    rel,
                    1,
                    "okunur/readability",
                    `Okunur band: Ateşman "${whole.scores.atesman.label}", Bezirci-Yılmaz "${whole.scores.bezirciYilmaz.label}" (avg ${whole.averages.wordsPerSentence.toFixed(1)} words/sentence)`,
                    "Shorten multi-clause sentences into plain Turkish",
                ),
            );
        }
    }
    return out;
}

export function collectQuarantineNotices(
    bundle: ContentBundle,
): QualityMessage[] {
    const out: QualityMessage[] = [];
    for (const [id, versions] of Object.entries(bundle.ruleData.rules)) {
        for (const v of versions) {
            if (!v.underReview) continue;
            const impact = findImpact(bundle, { rule: id });
            const targets = [
                ...impact.pages.map((p) => p.path),
                ...impact.calculators
                    .filter((c) => !c.embedded)
                    .map((c) => c.path),
            ];
            out.push(
                msg(
                    "quarantine",
                    "rules/TR/rules.json",
                    1,
                    "under-review",
                    `${id}: ${quarantineMessage(v.underReview.since)} (${v.underReview.gazetteUrl})`,
                    `Update ${id} and remove underReview; quarantined: ${targets.join(", ") || "none"}`,
                ),
            );
        }
    }
    return out;
}

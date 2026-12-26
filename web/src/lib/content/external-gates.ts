import { spawnSync } from "node:child_process";
import {
    existsSync,
    mkdirSync,
    mkdtempSync,
    readdirSync,
    rmSync,
    writeFileSync,
} from "node:fs";
import os from "node:os";
import path from "node:path";
import type { ContentBundle } from "@/lib/content/blocks";
import type { QualityMessage } from "@/lib/content/quality";

const staticRoutes = [
    "/",
    "/tr/",
    "/privacy/",
    "/terms/",
    "/tr/privacy/",
    "/tr/terms/",
    "/tr/hesapla/kupst/",
    "/tr/rehber/",
];

const gate = (
    file: string,
    line: number,
    code: string,
    message: string,
    suggestion = "",
): QualityMessage => ({
    severity: "gate",
    file,
    line,
    code,
    message,
    suggestion,
});

export function runVale(
    releaseDir: string,
    mdFiles: readonly string[],
    repoContentDir: string,
): QualityMessage[] {
    if (mdFiles.length === 0) return [];
    const local = path.join(releaseDir, ".vale.ini");
    const config = existsSync(local)
        ? local
        : path.join(repoContentDir, ".vale.ini");
    if (!existsSync(config)) {
        return [
            gate(
                ".vale.ini",
                1,
                "vale-config-missing",
                `Vale config not found at ${config}`,
                "Restore content/.vale.ini and content/styles/Pyracast/",
            ),
        ];
    }
    const res = spawnSync(
        "vale",
        ["--config", config, "--output=JSON", ...mdFiles],
        { encoding: "utf8", timeout: 30_000 },
    );
    if (res.error)
        return [
            gate(
                "content",
                1,
                "vale-missing",
                `Could not run vale: ${res.error.message}`,
                "Install vale 3.33.1 on PATH",
            ),
        ];
    let parsed: Record<
        string,
        { Check: string; Line: number; Message: string; Match: string }[]
    >;
    try {
        parsed = JSON.parse((res.stdout || "{}").trim()) as typeof parsed;
    } catch {
        return [
            gate(
                "content",
                1,
                "vale-error",
                `Vale output could not be parsed: ${(res.stderr || res.stdout).slice(0, 200)}`,
            ),
        ];
    }
    const out: QualityMessage[] = [];
    for (const [filePath, alerts] of Object.entries(parsed)) {
        const rel = path.relative(releaseDir, filePath);
        for (const a of alerts) {
            const [problem, suggestion] = a.Message.split(" -> ");
            out.push(
                gate(
                    rel,
                    a.Line || 1,
                    `vale/${a.Check}`,
                    problem?.trim() || a.Message,
                    suggestion?.trim() ||
                        `Rewrite "${a.Match}" in plain Turkish`,
                ),
            );
        }
    }
    return out;
}

export function runLychee(
    args: readonly string[],
    formatFile: (filePath: string) => string,
    online: boolean,
): QualityMessage[] {
    const res = spawnSync(
        "lychee",
        [
            "--include-fragments",
            "--timeout",
            "15",
            "--max-retries",
            "1",
            "--format",
            "json",
            ...args,
        ],
        { encoding: "utf8", timeout: online ? 60_000 : 30_000 },
    );
    if (res.error)
        return [
            gate(
                "content",
                1,
                "lychee-missing",
                `Could not run lychee: ${res.error.message}`,
                "Install lychee 0.24.2 on PATH",
            ),
        ];
    let parsed: {
        error_map?: Record<
            string,
            {
                url: string;
                status?: { text?: string; details?: string };
                span?: { line?: number };
            }[]
        >;
    };
    try {
        parsed = JSON.parse((res.stdout || "{}").trim()) as typeof parsed;
    } catch {
        return [
            gate(
                "content",
                1,
                "lychee-error",
                `Lychee output could not be parsed: ${(res.stderr || res.stdout).slice(0, 200)}`,
            ),
        ];
    }
    const out: QualityMessage[] = [];
    for (const [filePath, errs] of Object.entries(parsed.error_map ?? {})) {
        const file = formatFile(filePath);
        for (const err of errs) {
            const detail = err.status?.details || err.status?.text || err.url;
            out.push(
                gate(
                    file,
                    err.span?.line ?? 1,
                    "lychee",
                    `Broken link or anchor (${err.url}): ${detail}`,
                    "Fix the target path, fragment #id, or external URL",
                ),
            );
        }
    }
    return out;
}

export function runLycheeMarkdown(
    releaseDir: string,
    bundle: ContentBundle | null,
    mdFiles: readonly string[],
    online: boolean,
): QualityMessage[] {
    if (mdFiles.length === 0) return [];
    const stubRoot = mkdtempSync(path.join(os.tmpdir(), "pyracast-lychee-"));
    const writeStub = (routePath: string, body: string) => {
        const dir = path.join(stubRoot, routePath.replace(/^\/+/, ""));
        mkdirSync(dir, { recursive: true });
        writeFileSync(
            path.join(dir, "index.html"),
            `<!doctype html><html lang="tr"><body><main id="main-content">${body}</main></body></html>`,
            "utf8",
        );
    };
    try {
        for (const route of staticRoutes) writeStub(route, "");
        for (const article of bundle?.articles ?? []) {
            const ids = [
                ...(article.exercise ? [article.exercise.id] : []),
                ...article.sections.map((s) => s.id),
            ];
            writeStub(
                article.meta.path,
                ids.map((id) => `<section id="${id}"></section>`).join(""),
            );
        }
        const mediaDir = path.join(releaseDir, "media");
        if (existsSync(mediaDir)) {
            const target = path.join(stubRoot, "content-media");
            mkdirSync(target, { recursive: true });
            for (const entry of readdirSync(mediaDir))
                writeFileSync(path.join(target, entry), "");
        }
        return runLychee(
            [
                ...(online ? [] : ["--offline"]),
                "--root-dir",
                stubRoot,
                ...mdFiles,
            ],
            (fp) =>
                fp.startsWith(releaseDir) ? path.relative(releaseDir, fp) : fp,
            online,
        );
    } finally {
        rmSync(stubRoot, { recursive: true, force: true });
    }
}

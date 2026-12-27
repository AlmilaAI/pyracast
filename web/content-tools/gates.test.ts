import assert from "node:assert/strict";
import {
    cpSync,
    mkdtempSync,
    readdirSync,
    readFileSync,
    rmSync,
    writeFileSync,
} from "node:fs";
import os from "node:os";
import path from "node:path";
import { test, type TestContext } from "node:test";
import { runCli } from "./cli";
import { runLychee, runLycheeMarkdown, runVale } from "./external-gates";
import { buildContentBundle } from "./package";
import { collectAdvice } from "./quality";
import { checkRenderedPages } from "./rendered-check";

const day = "2026-12-26";
const repoContent = path.resolve(import.meta.dirname, "../../content");
const guide = "TR/tr/kupst-nedir.md";
const markdown = readFileSync(path.join(repoContent, guide), "utf8");
const guidePath = "/tr/hesapla/kupst/";
const indexPath = "/tr/rehber/";
const origin = "http://127.0.0.1:3291";

function tempDir(t: TestContext) {
    const dir = mkdtempSync(path.join(os.tmpdir(), "content-gates-"));
    t.after(() => rmSync(dir, { recursive: true, force: true }));
    return dir;
}

function fakeCheckers(t: TestContext) {
    const dir = tempDir(t);
    const original = process.env.PATH;
    process.env.PATH = dir;
    t.after(() => {
        if (original === undefined) delete process.env.PATH;
        else process.env.PATH = original;
    });
    return (name: "vale" | "lychee", script: string) =>
        writeFileSync(path.join(dir, name), `#!/bin/sh\n${script}\n`, {
            mode: 0o700,
        });
}

function contentCopy(t: TestContext) {
    const dir = tempDir(t);
    cpSync(repoContent, dir, { recursive: true });
    rmSync(path.join(dir, "bundle.json"), { force: true });
    return dir;
}

await test("advice skips link destinations and scans long unmatched brackets", (t) => {
    const root = tempDir(t);
    const file = path.join(root, "prose.md");
    writeFileSync(
        file,
        "[".repeat(50_000) + "]\n[Ölçüm](" + "kelime ".repeat(100) + ")",
    );
    const start = performance.now();
    assert.deepEqual(collectAdvice(root, [file], null, day), []);
    const elapsed = performance.now() - start;
    assert.ok(elapsed < 2_000, "advice took " + elapsed.toFixed(1) + " ms");
});

await test("rendered checks trim only trailing origin slashes", async (t) => {
    const { bundle } = buildContentBundle(repoContent, day);
    assert.ok(bundle);
    const base = origin + "/".repeat(50_000) + "prefix";
    const request = t.mock.method(globalThis, "fetch", () =>
        Promise.resolve(new Response(null, { status: 404 })),
    );
    const start = performance.now();
    const issues = await checkRenderedPages(base + "///", bundle, day, {
        online: false,
        skipLighthouse: true,
    });
    const elapsed = performance.now() - start;
    assert.ok(
        elapsed < 2_000,
        "rendered checks took " + elapsed.toFixed(1) + " ms",
    );
    const expectedPaths = [
        ...bundle.articles.map((article) => article.meta.path),
        indexPath,
    ];
    assert.deepEqual(
        request.mock.calls.map((call) => call.arguments[0]),
        expectedPaths.map((p) => base + p),
    );
    assert.deepEqual(
        issues
            .map((issue) => issue.code)
            .filter((code) => code !== "lychee-missing"),
        expectedPaths.map(() => "http-status"),
    );
});

await test("the publisher can compile, validate, and identify the pages affected by a rule change", async (t) => {
    const root = contentCopy(t);
    const fake = fakeCheckers(t);
    fake("vale", "printf '{}'");
    fake("lychee", "printf '{}'");
    const output = t.mock.method(console, "log", () => {});
    const errors = t.mock.method(console, "error", () => {});
    const lastOutput = () => String(output.mock.calls.at(-1)?.arguments[0]);
    const lastError = () => String(errors.mock.calls.at(-1)?.arguments[0]);
    const out = path.join(root, "bundle.json");
    const file = path.join(root, guide);

    assert.equal(await runCli(["--write", "--help"]), 0);
    assert.match(lastOutput(), /Usage:/);
    assert.equal(await runCli([root, day, "--out", out]), 0);
    assert.match(lastOutput(), /Built bundle\.json with \d+ article/);
    assert.equal(await runCli([root, day]), 0);
    assert.match(lastOutput(), /OK: \d+ article/);

    assert.equal(await runCli(["--impact", "--dir", root]), 2);
    assert.match(
        lastError(),
        /Pass at least one of --source, --article, or --rule/,
    );
    const impact = [
        root,
        "--impact",
        "--dir",
        root,
        "--rule",
        "kupst.priceFloor",
        day,
    ];
    assert.equal(await runCli(impact), 0);
    assert.match(lastOutput(), /Calculators .*\/tr\/hesapla\/kupst\//);
    assert.equal(await runCli([...impact, "--json"]), 0);
    assert.deepEqual(JSON.parse(lastOutput()).rules, ["kupst.priceFloor"]);

    const query = [root, day, "--impact", "--json"];
    assert.equal(await runCli([...query, "--source", "deviationDecision"]), 0);
    const bySource = JSON.parse(lastOutput());
    assert.ok(bySource.rules.includes("kupst.tolerance.licensed"));
    assert.ok(
        bySource.pages.some(
            (page: { path: string }) => page.path === guidePath,
        ),
    );
    assert.ok(
        bySource.calculators.some(
            (calculator: { path: string; embedded: boolean }) =>
                calculator.path === "/tr/hesapla/kupst/" && calculator.embedded,
        ),
    );
    assert.equal(
        await runCli([
            ...query,
            "--source",
            "amendmentDecember2026",
            "--article",
            "madde 5",
        ]),
        0,
    );
    assert.deepEqual(JSON.parse(lastOutput()).rules, ["balancing.quarterHour"]);
    assert.equal(
        await runCli([
            ...query,
            "--source",
            "missing source",
            "--article",
            "madde 5",
        ]),
        0,
    );
    assert.deepEqual(JSON.parse(lastOutput()), {
        rules: [],
        pages: [],
        calculators: [],
    });

    writeFileSync(out, "{}");
    assert.equal(await runCli([root, day, "--json"]), 1);
    assert.deepEqual(
        JSON.parse(lastOutput()).gate.map((g: { code: string }) => g.code),
        ["stale-bundle"],
    );

    writeFileSync(
        file,
        markdown.replace("/identity/kupst.png", "/content-media/yok.png"),
    );
    assert.equal(await runCli([root, day, "--write"]), 1);
    assert.match(lastError(), /\[cover-missing\]/);
    assert.equal(await runCli(impact), 1);
    assert.match(lastError(), /\[cover-missing\]/);

    writeFileSync(
        file,
        markdown.replace("{rule:kupst.priceFloor}", "500 TL/MWh"),
    );
    assert.equal(await runCli([root, day, "--json"]), 1);
    assert.ok(
        JSON.parse(lastOutput()).gate.some(
            (g: { code: string }) => g.code === "bare-legal-number",
        ),
    );
    assert.equal(await runCli([root, day]), 1);
    assert.match(
        errors.mock.calls.map((c) => c.arguments.join(" ")).join("\n"),
        /GATE \(must pass\):[\s\S]*\[bare-legal-number\]/,
    );
});

await test("Vale and lychee diagnostics keep the publisher's file, line, and guidance", (t) => {
    const root = contentCopy(t);
    const file = path.join(root, guide);
    const fake = fakeCheckers(t);
    assert.deepEqual(runVale(root, [], root), []);
    assert.deepEqual(runLycheeMarkdown(root, [], false), []);
    assert.deepEqual(runLycheeMarkdown(root, [file], false), []);
    assert.equal(runVale(root, [file], root)[0]?.code, "vale-missing");
    assert.equal(runLychee([], String, false)[0]?.code, "lychee-missing");
    assert.equal(
        runVale(
            path.join(root, "nowhere"),
            [file],
            path.join(root, "nowhere"),
        )[0]?.code,
        "vale-config-missing",
    );

    fake("vale", "printf 'invalid JSON'; exit 2");
    fake("lychee", "printf 'invalid JSON'; exit 2");
    assert.match(runVale(root, [file], root)[0]?.message ?? "", /invalid JSON/);
    assert.match(
        runLychee([], String, false)[0]?.message ?? "",
        /invalid JSON/,
    );
    fake(
        "vale",
        `shift 3
printf '{"%s":[{"Check":"Pyracast.Units","Line":14,"Message":"Use the unit -> Write TL/MWh","Match":"tl/mwh"},{"Check":"Pyracast.BannedPhrases","Line":0,"Message":"Vague","Match":"en iyi"}]}' "$1"
exit 1`,
    );
    assert.deepEqual(
        runVale(tempDir(t), [file], repoContent).map((g) => [
            g.line,
            g.code,
            g.suggestion,
        ]),
        [
            [14, "vale/Pyracast.Units", "Write TL/MWh"],
            [
                1,
                "vale/Pyracast.BannedPhrases",
                'Rewrite "en iyi" in plain Turkish',
            ],
        ],
    );
    assert.equal(runVale(root, [file], repoContent)[0]?.file, guide);
    fake(
        "lychee",
        `args="$*"
case "$args" in *"--scheme https"*"--base-url https://internal.invalid"*) ;; *) echo "unexpected args: $args" >&2; exit 9;; esac
for file do :; done
printf '{"error_map":{"%s":[{"url":"https://example.test/missing","status":{"text":"404","details":"Not Found"},"span":{"line":8}},{"url":"https://example.test/bad","status":{"text":"Timeout"}},{"url":"https://example.test/gone"}]}}' "$file"
exit 2`,
    );
    const [dead, timeout, gone] = runLycheeMarkdown(root, [file], true);
    assert.deepEqual(dead, {
        severity: "gate",
        file: guide,
        line: 8,
        code: "lychee",
        message:
            "Broken link or anchor (https://example.test/missing): Not Found",
        suggestion: "Fix the target path, fragment #id, or external URL",
    });
    assert.match(timeout?.message ?? "", /Timeout/);
    assert.equal(gone?.line, 1);
    assert.match(gone?.message ?? "", /: https:\/\/example\.test\/gone$/);
});

await test("duplicate metadata blocks publication while prose remains advisory", async (t) => {
    const root = contentCopy(t);
    const fake = fakeCheckers(t);
    fake("vale", "exit 0");
    fake("lychee", "exit 0");
    const file = path.join(root, guide);
    const second = path.join(root, "TR/tr/ikinci.md");
    for (const name of readdirSync(path.dirname(file))) {
        if (name.endsWith(".md") && name !== path.basename(file))
            rmSync(path.join(path.dirname(file), name));
    }
    const rulesFile = path.join(root, "rules/TR/rules.json");
    const rules = JSON.parse(readFileSync(rulesFile, "utf8"));
    rules.rules["plan.firstNotice"][0].underReview = {
        since: day,
        gazetteUrl: "https://example.test/yayin",
    };
    writeFileSync(rulesFile, JSON.stringify(rules));
    const frontmatter = `---
title: KÜPST
description: Hesap
market: TR
language: tr
published: "2026-12-25"
updated: "2026-12-25"
checked: "2026-12-25"
sources: [deviationDecision]
---`;
    const prose = "Santral üretim sonuçlarını değerlendirir. ".repeat(80);
    writeFileSync(file, `${frontmatter}\n\n## Ölçüm\n\n${prose}\n`);
    writeFileSync(
        second,
        frontmatter + "\n\nÜretim için {rule:plan.firstNotice} kullanılır.\n",
    );
    const output = t.mock.method(console, "log", () => {});
    assert.equal(await runCli([root, day, "--json"]), 1);
    const report = JSON.parse(String(output.mock.calls.at(-1)?.arguments[0]));
    assert.ok(
        report.gate.some((g: { code: string }) => g.code === "duplicate-title"),
    );
    assert.ok(
        report.gate.some(
            (g: { code: string }) => g.code === "duplicate-description",
        ),
    );
    assert.ok(
        report.gate.some(
            (g: { code: string }) => g.code === "meta-title-length",
        ),
    );
    assert.ok(
        report.gate.some(
            (g: { code: string }) => g.code === "meta-description-length",
        ),
    );
    assert.match(
        report.quarantine[0]?.suggestion ?? "",
        /\/tr\/rehber\/ikinci\//,
    );
    assert.ok(
        report.advice.some(
            (g: { code: string }) => g.code === "structure/long-paragraph",
        ),
    );
    assert.ok(
        report.advice.some(
            (g: { code: string }) => g.code === "structure/consecutive-starts",
        ),
    );
    assert.ok(
        report.advice.some(
            (g: { code: string }) => g.code === "structure/long-section",
        ),
    );
    const missing = collectAdvice(
        root,
        [path.join(root, "missing.md")],
        null,
        day,
    );
    assert.deepEqual(missing, []);
});

await test("rendered gates report different metadata, missing citations and broken published links", async (t) => {
    const root = contentCopy(t);
    const fake = fakeCheckers(t);
    fake(
        "lychee",
        `for file do case "$file" in */kupst/index.html) break;; esac; done
printf '{"error_map":{"%s":[{"url":"/missing/#bolum","span":{"line":6}}]}}' "$file"
exit 2`,
    );
    const built = buildContentBundle(root, day);
    assert.ok(built.bundle);
    const guideCount = built.bundle.articles.length;
    const response = t.mock.method(globalThis, "fetch", (url: string) => {
        if (url === origin + indexPath)
            return Promise.resolve(new Response(null, { status: 503 }));
        if (url === origin + guidePath)
            return Promise.resolve(
                new Response(
                    `
<title>Başka bir yazı &amp; &lt; &quot; &gt; &#39; &#x27;</title>
<meta content="noindex" name="robots">
<meta name="description" content="Farklı açıklama">
<link href="https://example.test/old/" rel="canonical">
<script type="application/ld+json">{"@graph":[null,"x",{"@type":"FAQPage"}]}</script>
<script type="application/ld+json">{"@graph":[{"@type":"BreadcrumbList"},{"@type":"Article","citation":[{"url":"https://example.test/reference"},{},"https://example.test/reference"]}]}</script>
<script type="application/ld+json">{ invalid }</script>
`,
                    { headers: { "X-Robots-Tag": "noindex" } },
                ),
            );
        return Promise.resolve(new Response(null, { status: 503 }));
    });
    const issues = await checkRenderedPages(origin + "/", built.bundle, day, {
        online: false,
        skipLighthouse: true,
    });
    const kupstArticle = built.bundle.articles.find(
        (a) => a.meta.slug === "kupst-nedir",
    )!;
    const citations = issues.filter((i) => i.code === "missing-citation");
    assert.deepEqual(
        citations.map((i) => i.message),
        kupstArticle.meta.sources.map(
            (id) =>
                `Article JSON-LD citation misses ${built.bundle!.ruleData.sources[id]!.url}`,
        ),
    );
    const otherPaths = built.bundle.articles
        .filter((a) => a.meta.slug !== "kupst-nedir")
        .map((a) => [a.meta.path, "http-status", 1] as const);
    assert.equal(guideCount >= 1, true);
    assert.deepEqual(
        issues
            .filter((i) => i.code !== "missing-citation")
            .map(({ file, code, line }) => [file, code, line]),
        [
            ...otherPaths,
            ...[
                "noindex-header",
                "noindex-meta",
                "rendered-title",
                "rendered-description",
                "canonical",
                "jsonld-invalid",
                "forbidden-faqpage",
                "missing-publisher",
            ].map((code) => [guidePath, code, 1]),
            [indexPath, "http-status", 1],
            [guidePath, "lychee", 6],
        ],
    );
    assert.match(
        issues.find((i) => i.code === "rendered-title")?.message ?? "",
        /Başka bir yazı & < " > ' '/,
    );

    fake("vale", "exit 0");
    fake("lychee", "exit 0");
    response.mock.mockImplementation((url: string) =>
        Promise.resolve(
            new Response("", {
                status: url === origin + guidePath ? 200 : 404,
            }),
        ),
    );
    const output = t.mock.method(console, "log", () => {});
    assert.equal(
        await runCli([
            root,
            day,
            "--url",
            origin,
            "--skip-lighthouse",
            "--online",
            "--json",
        ]),
        1,
    );
    assert.ok(
        JSON.parse(String(output.mock.calls.at(-1)?.arguments[0])).gate.some(
            (g: { code: string }) => g.code === "missing-article-schema",
        ),
    );
});

await test("the content check takes current rates from the public site", async (t) => {
    const rates = readFileSync(
        path.resolve(
            import.meta.dirname,
            "../../src/pyracast/market_rules/migrations/TR.json",
        ),
        "utf8",
    );
    const get = t.mock.method(globalThis, "fetch", () =>
        Promise.resolve(new Response(rates)),
    );
    assert.equal(
        await runCli([
            "--live",
            "--impact",
            "--rule",
            "imbalance.formula",
            repoContent,
            day,
        ]),
        0,
    );
    assert.equal(
        get.mock.calls[0]?.arguments[0],
        "https://pyracast.app/market-rules.json",
    );
    get.mock.mockImplementation(() =>
        Promise.resolve(new Response(null, { status: 503 })),
    );
    await assert.rejects(runCli(["--live"]), /Market rates unavailable/);
});

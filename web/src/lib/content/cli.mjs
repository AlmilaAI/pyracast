import { existsSync, readdirSync, readFileSync } from "node:fs";
import { registerHooks } from "node:module";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const srcRoot = path.resolve(
    path.dirname(fileURLToPath(import.meta.url)),
    "../..",
);

const resolveTs = (base) =>
    [`${base}.ts`, `${base}.tsx`, path.join(base, "index.ts")].find(existsSync);

registerHooks({
    resolve(specifier, context, nextResolve) {
        const target = specifier.startsWith("@/")
            ? resolveTs(path.join(srcRoot, specifier.slice(2)))
            : (specifier.startsWith("./") || specifier.startsWith("../")) &&
                context.parentURL?.startsWith("file://")
              ? resolveTs(
                    path.resolve(
                        path.dirname(fileURLToPath(context.parentURL)),
                        specifier,
                    ),
                )
              : undefined;
        return target
            ? { url: pathToFileURL(target).href, shortCircuit: true }
            : nextResolve(specifier, context);
    },
});

const args = process.argv.slice(2);
if (args.includes("--help") || args.includes("-h")) {
    console.log(`Usage:
  npm --prefix web run check:content [-- <contentDir> [YYYY-MM-DD]] [options]
  npm --prefix web run content:build [-- <contentDir> [YYYY-MM-DD]] [--out <file>]
  npm --prefix web run content:impact -- [--source ID|TEXT] [--article TEXT] [--rule ID] [--dir DIR] [--json]

Options:
  --write            Validate guides and write bundle.json
  --out <file>       Write bundle.json to a specific path
  --impact           Find rules, guides and calculators resting on a law/article/rule
  --url <origin>     Check rendered pages, JSON-LD and Lighthouse against a running server
  --online           Include external HTTP checks in lychee
  --skip-lighthouse  Skip Lighthouse audit when using --url
  --json             Emit JSON report
  -h, --help         Show this help message and exit

See content/README.md for the guide schema, tags, and placeholders.`);
    process.exit(0);
}

const opt = (flag) => {
    const i = args.indexOf(flag);
    return i >= 0 ? args[i + 1] : undefined;
};
const valueFlags = new Set([
    "--url",
    "--out",
    "--source",
    "--article",
    "--rule",
    "--dir",
]);
const positional = [];
for (let i = 0; i < args.length; i++) {
    if (valueFlags.has(args[i])) i++;
    else if (!args[i].startsWith("--")) positional.push(args[i]);
}

const { defaultContentRoot, resolveReleaseDir } = await import("./store.ts");
const { buildContentBundle, writeContentBundle } = await import("./package.ts");
const { plantDay } = await import("../format/time.ts");

const repoContentDir = defaultContentRoot();
const dir = path.resolve(opt("--dir") ?? positional[0] ?? repoContentDir);
const day = positional[1] ?? plantDay("Europe/Istanbul");
const asJson = args.includes("--json");

if (args.includes("--impact")) {
    const source = opt("--source");
    const article = opt("--article");
    const rule = opt("--rule");
    if (!source && !article && !rule) {
        console.error(
            "Pass at least one of --source, --article, or --rule with --impact.",
        );
        process.exit(2);
    }
    const { bundle, issues } = buildContentBundle(dir, day);
    if (!bundle || issues.length > 0) {
        for (const i of issues)
            console.error(`${i.file}:${i.line}: [${i.code}] ${i.message}`);
        process.exit(1);
    }
    const { findImpact } = await import("./impact.ts");
    const res = findImpact(bundle, { source, article, rule });
    if (asJson) console.log(JSON.stringify(res, null, 2));
    else {
        console.log(
            `Rules (${res.rules.length}): ${res.rules.join(", ") || "none"}`,
        );
        console.log(
            `Pages (${res.pages.length}): ${res.pages.map((p) => `${p.path} (${p.title})`).join("; ") || "none"}`,
        );
        console.log(
            `Calculators (${res.calculators.length}): ${res.calculators.map((c) => `${c.path} — ${c.title}${c.embedded ? " [embedded]" : ""}`).join("; ") || "none"}`,
        );
    }
    process.exit(0);
}

const write = args.includes("--write");
const outFile = opt("--out");
const { bundle, issues } =
    write || outFile
        ? writeContentBundle(
              dir,
              day,
              outFile ? path.resolve(outFile) : undefined,
          )
        : buildContentBundle(dir, day);

if (write || outFile) {
    if (issues.length > 0 || !bundle) {
        for (const i of issues)
            console.error(`${i.file}:${i.line}: [${i.code}] ${i.message}`);
        process.exitCode = 1;
    } else {
        console.log(
            `Built bundle.json with ${bundle.articles.length} article(s) in ${outFile ?? dir}`,
        );
    }
} else {
    const { runLycheeMarkdown, runVale } = await import("./external-gates.ts");
    const { checkArticleMeta, collectAdvice, collectQuarantineNotices } =
        await import("./quality.ts");
    const { checkRenderedPages } = await import("./rendered-check.ts");
    const online = args.includes("--online");
    const url = opt("--url");
    const { dir: releaseDir } = resolveReleaseDir(dir);
    const trDir = path.join(releaseDir, "TR", "tr");
    const mdFiles = existsSync(trDir)
        ? readdirSync(trDir, { withFileTypes: true })
              .filter((e) => e.isFile() && e.name.endsWith(".md"))
              .sort((a, b) => a.name.localeCompare(b.name))
              .map((e) => path.join(trDir, e.name))
        : [];
    const gate = issues.map((i) => ({
        severity: "gate",
        ...i,
        suggestion: "",
    }));
    const quarantine = [];
    if (bundle) {
        const builtPath = path.join(releaseDir, "bundle.json");
        if (
            existsSync(builtPath) &&
            readFileSync(builtPath, "utf8") !==
                `${JSON.stringify(bundle, null, 4)}\n`
        ) {
            gate.push({
                severity: "gate",
                file: "bundle.json",
                line: 1,
                code: "stale-bundle",
                message: "bundle.json differs from Markdown/rules",
                suggestion: "Run npm --prefix web run content:build",
            });
        }
        gate.push(...checkArticleMeta(bundle, releaseDir, day));
        quarantine.push(...collectQuarantineNotices(bundle));
        if (url) {
            gate.push(
                ...(await checkRenderedPages(url, bundle, day, {
                    online,
                    skipLighthouse: args.includes("--skip-lighthouse"),
                })),
            );
        }
    }
    gate.push(...runLycheeMarkdown(releaseDir, bundle, mdFiles, online));
    gate.push(...runVale(releaseDir, mdFiles, repoContentDir));
    const advice = collectAdvice(releaseDir, mdFiles, bundle, day);
    if (asJson) {
        console.log(
            JSON.stringify(
                { ok: gate.length === 0, gate, quarantine, advice },
                null,
                2,
            ),
        );
    } else {
        const fmt = (m) =>
            `  ${m.file}:${m.line}: [${m.code}] ${m.message}${m.suggestion ? ` -> ${m.suggestion}` : ""}`;
        if (gate.length) {
            console.error("GATE (must pass):");
            for (const m of gate) console.error(fmt(m));
        }
        if (quarantine.length) {
            console.log("QUARANTINE (active rule review):");
            for (const m of quarantine) console.log(fmt(m));
        }
        if (advice.length) {
            console.log("ADVICE (non-blocking, no score):");
            for (const m of advice) console.log(fmt(m));
        }
        if (!gate.length && bundle)
            console.log(
                `OK: ${bundle.articles.length} article(s) validated in ${dir}`,
            );
    }
    if (gate.length > 0 || !bundle) process.exitCode = 1;
}

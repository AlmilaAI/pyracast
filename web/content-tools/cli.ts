import "./register.mjs";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import path from "node:path";
import type { QualityMessage } from "./quality";

export async function runCli(args: readonly string[]): Promise<number> {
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
        return 0;
    }

    const opt = (flag: string) => {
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
        if (valueFlags.has(args[i]!)) i++;
        else if (!args[i]!.startsWith("--")) positional.push(args[i]!);
    }

    const { guideRules } = await import("@/lib/content/market-file");
    const { defaultContentRoot, resolveReleaseDir } =
        await import("@/lib/content/store");
    const { buildContentBundle, writeContentBundle } =
        await import("./package");
    const { plantDay } = await import("@/lib/format/time");

    const repoContentDir = defaultContentRoot();
    const dir = path.resolve(opt("--dir") ?? positional[0] ?? repoContentDir);
    const day = positional[1] ?? plantDay("Europe/Istanbul");
    const asJson = args.includes("--json");
    const rates = args.includes("--live") ? await liveRates() : undefined;

    if (args.includes("--impact")) {
        const source = opt("--source");
        const article = opt("--article");
        const rule = opt("--rule");
        if (!source && !article && !rule) {
            console.error(
                "Pass at least one of --source, --article, or --rule with --impact.",
            );
            return 2;
        }
        const { bundle, issues } = buildContentBundle(
            dir,
            day,
            undefined,
            rates,
        );
        if (!bundle || issues.length > 0) {
            for (const i of issues)
                console.error(`${i.file}:${i.line}: [${i.code}] ${i.message}`);
            return 1;
        }
        const { findImpact } = await import("./find-impact");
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
        return 0;
    }

    const write = args.includes("--write");
    const outFile = opt("--out");
    const { bundle, issues } =
        write || outFile
            ? writeContentBundle(
                  dir,
                  day,
                  outFile ? path.resolve(outFile) : undefined,
                  rates,
              )
            : buildContentBundle(dir, day, undefined, rates);

    if (write || outFile) {
        if (issues.length > 0 || !bundle) {
            for (const i of issues)
                console.error(`${i.file}:${i.line}: [${i.code}] ${i.message}`);
            return 1;
        } else {
            console.log(
                `Built bundle.json with ${bundle.articles.length} article(s) in ${outFile ?? dir}`,
            );
        }
    } else {
        const { runLycheeMarkdown, runVale } = await import("./external-gates");
        const { checkArticleMeta, collectAdvice, collectQuarantineNotices } =
            await import("./quality");
        const { checkRenderedPages } = await import("./rendered-check");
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
        const gate: QualityMessage[] = issues.map((i) => ({
            severity: "gate",
            ...i,
            suggestion: "",
        }));
        const quarantine: QualityMessage[] = [];
        if (bundle) {
            const builtPath = path.join(releaseDir, "bundle.json");
            if (
                existsSync(builtPath) &&
                readFileSync(builtPath, "utf8") !==
                    `${JSON.stringify({ ...bundle, ruleData: guideRules(bundle.ruleData) }, null, 4)}\n`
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
        gate.push(...runLycheeMarkdown(releaseDir, mdFiles, online));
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
            const fmt = (m: QualityMessage) =>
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
        if (gate.length > 0 || !bundle) return 1;
    }
    return 0;
}

async function liveRates() {
    const { marketRates } = await import("@/lib/content/market-file");
    const response = await fetch("https://pyracast.app/market-rules.json", {
        signal: AbortSignal.timeout(10000),
    });
    if (!response.ok) throw new Error("Market rates unavailable");
    return marketRates(await response.json());
}

if (import.meta.main) process.exitCode = await runCli(process.argv.slice(2));

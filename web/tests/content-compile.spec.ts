import { spawnSync } from "node:child_process";
import {
    cpSync,
    mkdirSync,
    mkdtempSync,
    readFileSync,
    rmSync,
    symlinkSync,
    writeFileSync,
} from "node:fs";
import os from "node:os";
import path from "node:path";
import { test, expect } from "./support/test";
import { compileArticle } from "../src/lib/content/compile";
import { buildAtomFeed } from "../src/lib/content/feed";
import {
    buildContentBundle,
    loadRuleDataFrom,
    writeContentBundle,
} from "../src/lib/content/package";
import { defaultContentRoot } from "../src/lib/content/store";

const repoContentDir = defaultContentRoot();
const kupstRaw = readFileSync(
    path.join(repoContentDir, "TR", "tr", "kupst-nedir.md"),
    "utf8",
);
const ruleData = loadRuleDataFrom(repoContentDir);
const checkDay = "2026-12-26";

function makeTempReleaseRoot(): string {
    const root = mkdtempSync(path.join(os.tmpdir(), "pyracast-compile-"));
    const v1 = path.join(root, "releases", "v1");
    cpSync(repoContentDir, v1, { recursive: true });
    symlinkSync("releases/v1", path.join(root, "current"));
    return root;
}

const runCli = (args: string[]) =>
    spawnSync(
        "node",
        [
            "--disable-warning=MODULE_TYPELESS_PACKAGE_JSON",
            "src/lib/content/cli.mjs",
            ...args,
        ],
        { encoding: "utf8" },
    );

test("validator catches rule, date, link, tag, attribute and multiline errors with exact lines", () => {
    const root = makeTempReleaseRoot();
    try {
        const v1 = path.join(root, "releases", "v1");
        const target = path.join(v1, "TR", "tr", "kupst-nedir.md");
        expect(writeContentBundle(v1, checkDay).bundle).not.toBeNull();
        const lines = kupstRaw.split("\n");
        const lineOf = (needle: string) =>
            lines.findIndex((line) => line.includes(needle)) + 1;

        const cases: [string, (s: string) => string, string, number][] = [
            [
                "unknown rule",
                (s) =>
                    s.replace(
                        "{rule:kupst.priceFloor}",
                        "{rule:kupst.priceCeiling}",
                    ),
                "unknown-rule",
                lineOf("{rule:kupst.priceFloor}"),
            ],
            [
                "out of force",
                (s) =>
                    s.replace(
                        "{rule:kupst.tolerance.licensed}",
                        "{rule:kupst.tolerance.licensed@2026-10-01}",
                    ),
                "rule-out-of-force",
                lineOf("{rule:kupst.tolerance.licensed}"),
            ],
            [
                "bare number",
                (s) => s.replace("{rule:kupst.tolerance.licensed}", "%8"),
                "bare-legal-number",
                lineOf("{rule:kupst.tolerance.licensed}"),
            ],
            [
                "broken link",
                (s) =>
                    s.replace(
                        "/tr/hesapla/kupst/",
                        "/tr/hesapla/kupst-yanlis/",
                    ),
                "broken-link",
                lineOf("/tr/hesapla/kupst/"),
            ],
            [
                "invalid date",
                (s) =>
                    s.replace('updated: "2026-12-25"', 'updated: "2026-02-30"'),
                "invalid-date",
                lineOf('updated: "2026-12-25"'),
            ],
            [
                "unknown tag",
                (s) =>
                    s.replace(
                        '{% chart name="kupst.hour" /%}',
                        '{% widget name="bar" /%}',
                    ),
                "tag-undefined",
                lineOf('{% chart name="kupst.hour" /%}'),
            ],
            [
                "duplicate attr",
                (s) => s.replace("plan=10 actual=8", "plan=10 plan=9 actual=8"),
                "duplicate-attribute",
                lineOf("plan=10 actual=8"),
            ],
        ];
        for (const [name, mutate, code, expectedLine] of cases) {
            writeFileSync(target, mutate(kupstRaw));
            const { bundle, issues } = buildContentBundle(root, checkDay);
            expect(bundle, name).toBeNull();
            const hit = issues.find((i) => i.code === code);
            expect(hit, `${name}: ${JSON.stringify(issues)}`).toBeDefined();
            expect(hit!.file, name).toBe("TR/tr/kupst-nedir.md");
            expect(hit!.line, name).toBe(expectedLine);
        }

        const targetLine = lineOf("Fark tolerans içinde kalırsa KÜPST çıkmaz.");
        writeFileSync(
            target,
            kupstRaw.replace(
                "Fark tolerans içinde kalırsa KÜPST çıkmaz.",
                "Fark tolerans içinde\nkalırsa KÜPST çıkmaz ve\nbu satırda {rule:kupst.yok} yazıldı.",
            ),
        );
        expect(
            buildContentBundle(root, checkDay).issues.find(
                (i) => i.code === "unknown-rule",
            )?.line,
        ).toBe(targetLine + 2);

        const forbidden = compileArticle(
            "TR/tr/bad.md",
            "bad",
            kupstRaw.replace(
                '{% chart name="kupst.hour" /%}',
                "```js\nalert(1)\n```",
            ),
            ruleData,
            checkDay,
        );
        expect(forbidden.issues.some((i) => i.code === "forbidden-node")).toBe(
            true,
        );
    } finally {
        rmSync(root, { recursive: true, force: true });
    }
});

test("any rule id, Markdown tables, inlines, SVG media and frontmatter placeholders compile cleanly", () => {
    const root = makeTempReleaseRoot();
    try {
        const v1 = path.join(root, "releases", "v1");
        const rulesPath = path.join(v1, "rules", "TR", "rules.json");
        const raw = JSON.parse(readFileSync(rulesPath, "utf8"));
        raw.rules["imbalance.k.deficit"] = [
            {
                value: 0.06,
                unit: "ratio",
                appliesTo: "Negatif dengesizlik",
                validFrom: "2026-01-01",
                source: "deviationDecision",
                article: "madde 1",
            },
        ];
        writeFileSync(rulesPath, JSON.stringify(raw, null, 4));
        writeFileSync(
            path.join(v1, "TR", "tr", "dengesizlik-deneme.md"),
            `---
title: "Dengesizlik oranı {rule:imbalance.k.deficit}"
description: "Ceza oranı {rule:imbalance.k.deficit} ve eşik {rule:kupst.priceFloor}."
market: TR
language: tr
published: "2026-12-26"
updated: "2026-12-26"
checked: "2026-12-26"
sources:
  - deviationDecision
examples:
  sample:
    shortfall: { value: 2, unit: "MWh" }
    loss: { value: 1884, unit: "TL" }
observations:
  noon:
    from: "2026-01-01"
    until: "2026-12-21"
    days: 355
---

10 Aralık 2026 öğle saatinde (12:00–13:00) **10 MWh** sattınız, *8 MWh* ürettiniz. PTF 2.450 TL/MWh, SMF 3.200 TL/MWh iken [KÜPST rehberi](/tr/rehber/kupst-nedir/) ayrı işler; kayıp {example:sample.loss} ({example:sample.shortfall}) olur.

![Saatlik örnek grafik](ornek.svg "Örnek grafik alt yazısı")

## Karşılaştırma {% #karsilastirma %}

| Konu | Dengesizlik | KÜPST |
| --- | --- | ---: |
| Oran | {rule:imbalance.k.deficit} | {rule:kupst.tolerance.licensed} |

EPİAŞ {obs:noon.period} döneminde {obs:noon.days} gün incelendi.

{% source rule="imbalance.k.deficit" /%}
`,
        );

        expect(
            buildContentBundle(root, checkDay).issues.some(
                (i) => i.code === "image-missing",
            ),
        ).toBe(true);

        const mediaDir = path.join(v1, "media");
        mkdirSync(mediaDir, { recursive: true });
        writeFileSync(
            path.join(mediaDir, "ornek.svg"),
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 420"><rect width="800" height="420"/></svg>',
        );
        const ok = buildContentBundle(root, checkDay);
        expect(ok.issues).toEqual([]);
        const art = ok.bundle!.articles.find(
            (a) => a.meta.slug === "dengesizlik-deneme",
        )!;
        expect(art.answer[1]).toEqual({
            tag: "image",
            src: "ornek.svg",
            alt: "Saatlik örnek grafik",
            width: 800,
            height: 420,
            caption: "Örnek grafik alt yazısı",
        });
        expect(art.sections[0]!.blocks[0]).toMatchObject({
            tag: "table",
            align: [null, null, "right"],
        });

        const feed = buildAtomFeed(
            ok.bundle!.articles,
            ok.bundle!.ruleData,
            checkDay,
        );
        expect(feed).not.toContain("{rule:");
        expect(feed).toContain("Dengesizlik oranı %6");

        raw.rules["imbalance.k.deficit"][0].source = "nonExistentSource";
        writeFileSync(rulesPath, JSON.stringify(raw, null, 4));
        expect(buildContentBundle(root, checkDay).issues[0]?.code).toBe(
            "invalid-rules",
        );
    } finally {
        rmSync(root, { recursive: true, force: true });
    }
});

test("bare-figure check names full legal phrases and lets worked examples pass", () => {
    const base = `---\ntitle: "Örnek"\ndescription: "Açıklama"\nmarket: TR\nlanguage: tr\npublished: "2026-12-26"\nupdated: "2026-12-26"\nchecked: "2026-12-26"\nsources:\n  - deviationDecision\n---\n\n`;
    expect(
        compileArticle(
            "TR/tr/ok.md",
            "ok",
            `${base}10 Aralık 2026 saat 12:00–13:00 arasında 10 MWh plan, 8 MWh üretim, PTF 2.450 TL/MWh ve SMF 3.200 TL/MWh ile 1.884 TL kayıp oluştu.`,
            ruleData,
            checkDay,
        ).issues,
    ).toEqual([]);

    for (const [sentence, phrase, expectedRule] of [
        [
            "Tolerans %8 olarak uygulanır.",
            "%8",
            "{rule:kupst.tolerance.licensed}",
        ],
        [
            "Oran yüzde 5 seviyesindedir.",
            "yüzde 5",
            "{rule:kupst.tolerance.storage}",
        ],
        [
            "Taban fiyat 750 TL/MWh olur.",
            "750 TL/MWh",
            "{rule:kupst.priceFloor}",
        ],
        [
            "Süre 30 dakika olarak uygulanır.",
            "30 dakika",
            "{rule:plan.updateAfterIntradayGate}",
        ],
        [
            "Ayda 30 arıza kaydı aşılırsa katsayı artar.",
            "30 arıza",
            "{rule:kupst.manyFaults}",
        ],
    ] as const) {
        const issue = compileArticle(
            "TR/tr/bad.md",
            "bad",
            `${base}${sentence}`,
            ruleData,
            checkDay,
        ).issues.find((i) => i.code === "bare-legal-number");
        expect(issue?.message, sentence).toContain(`"${phrase}"`);
        expect(issue?.message, sentence).toContain(expectedRule);
    }

    expect(
        compileArticle(
            "TR/tr/old.md",
            "old",
            `${base}{% example name="kupst.hour" /%}`,
            ruleData,
            checkDay,
        ).issues.some((i) => i.code === "tag-undefined"),
    ).toBe(true);
});

test("CLI --help, cover check, and 3-way check:content gate work end to end", () => {
    const help = runCli(["--write", "--help"]);
    expect(help.status).toBe(0);
    expect(help.stdout).toContain("Usage:");

    const ok = runCli([]);
    expect(ok.status, ok.stderr).toBe(0);
    expect(ok.stdout).toContain("OK: 1 article(s)");

    const root = makeTempReleaseRoot();
    try {
        const v1 = path.join(root, "releases", "v1");
        const target = path.join(v1, "TR", "tr", "kupst-nedir.md");
        expect(writeContentBundle(v1, checkDay).bundle).not.toBeNull();

        const ours = runCli([v1, checkDay, "--json"]);
        expect(ours.status, ours.stderr).toBe(0);
        expect(JSON.parse(ours.stdout).gate).toEqual([]);

        writeFileSync(
            target,
            kupstRaw.replace("/identity/kupst.png", "/content-media/yok.png"),
        );
        expect(
            buildContentBundle(root, checkDay).issues.some(
                (i) => i.code === "cover-missing",
            ),
        ).toBe(true);

        writeFileSync(
            target,
            kupstRaw.replace("{rule:kupst.priceFloor}", "500 TL/MWh"),
        );
        const wrong = runCli([v1, checkDay, "--json"]);
        expect(wrong.status).toBe(1);
        expect(
            (JSON.parse(wrong.stdout).gate as { code: string }[]).some(
                (g) => g.code === "bare-legal-number",
            ),
        ).toBe(true);

        writeFileSync(
            target,
            `---\ntitle: "KÜPST hakkında kapsamlı değerlendirme rehberi"\ndescription: "Günümüzde güneş enerjisi santralleri için kapsamlı ve en iyi KÜPST tahmin rehberi ile tüm detayları kolayca öğrenin."\nmarket: TR\nlanguage: tr\npublished: "2026-12-26"\nupdated: "2026-12-26"\nchecked: "2026-12-26"\nsources:\n  - deviationDecision\n---\n\nGünümüzde güneş enerjisi santralleri piyasada önemli bir rol oynar ve kapsamlı sistemimiz sadece sapmayı azaltmakla kalmaz, aynı zamanda en iyi ve en doğru sonucu garanti ederiz.\n\n## Hesaplama {% #hesap %}\n\nSonuç olarak, sapmanın belirlenen sınırların dahilinde kalması durumunda hiçbir ek ödeme yapılmaz ancak 8% oran ve 750 tl/mwh taban fiyat unutmayın ki her saat geçerlidir.\n`,
        );
        const slop = runCli([v1, checkDay, "--json"]);
        expect(slop.status).toBe(1);
        const codes = (JSON.parse(slop.stdout).gate as { code: string }[]).map(
            (g) => g.code,
        );
        for (const prefix of [
            "vale/Pyracast.BannedPhrases",
            "vale/Pyracast.ParallelFormula",
            "vale/Pyracast.Units",
            "vale/Pyracast.UnmeasuredClaims",
        ]) {
            expect(
                codes.some((c) => c.startsWith(prefix)),
                prefix,
            ).toBe(true);
        }
    } finally {
        rmSync(root, { recursive: true, force: true });
    }
});

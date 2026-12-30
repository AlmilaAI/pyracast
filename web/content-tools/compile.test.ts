import { findImpact } from "./find-impact";
import { parseRuleData } from "./rules-schema";
import { collectQuarantineNotices } from "./quality";
import assert from "node:assert/strict";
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
import { test } from "node:test";
import { compileArticle } from "./compile";
import { buildAtomFeed } from "../src/lib/content/feed";
import {
    buildContentBundle,
    loadRuleDataFrom,
    writeContentBundle,
} from "./package";
import { defaultContentRoot } from "../src/lib/content/store";
import type { ContentIssue } from "../src/lib/content/blocks";
import { checkProseFigures } from "./prose-check";

const repoContentDir = defaultContentRoot();
const kupstRaw = readFileSync(
    path.join(repoContentDir, "TR", "tr", "kupst-nedir.md"),
    "utf8",
);
const ruleData = loadRuleDataFrom(repoContentDir);
const checkDay = "2026-12-27";

function makeTempReleaseRoot(): string {
    const root = mkdtempSync(path.join(os.tmpdir(), "pyracast-compile-"));
    const v1 = path.join(root, "releases", "v1");
    cpSync(repoContentDir, v1, { recursive: true });
    symlinkSync("releases/v1", path.join(root, "current"));
    return root;
}

await test("validator catches rule, date, link, tag, attribute and multiline errors with exact lines", () => {
    const root = makeTempReleaseRoot();
    try {
        const v1 = path.join(root, "releases", "v1");
        const target = path.join(v1, "TR", "tr", "kupst-nedir.md");
        assert.notEqual(writeContentBundle(v1, checkDay).bundle, null);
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
                        "{rule:kupst.coefficient.aggregatorGroup}",
                        "{rule:kupst.coefficient.aggregatorGroup@2024-10-01}",
                    ),
                "rule-out-of-force",
                lineOf("{rule:kupst.coefficient.aggregatorGroup}"),
            ],
            [
                "bare number",
                (s) =>
                    s.replace("{rule:kupst.coefficient.aggregatorGroup}", "%5"),
                "bare-legal-number",
                lineOf("{rule:kupst.coefficient.aggregatorGroup}"),
            ],
            [
                "broken link",
                (s) =>
                    s.replace(
                        "/tr/rehber/ges-2027-degisiklikleri/",
                        "/tr/rehber/kupst-yanlis/",
                    ),
                "broken-link",
                lineOf("/tr/rehber/ges-2027-degisiklikleri/"),
            ],
            [
                "invalid date",
                (s) =>
                    s.replace('updated: "2026-12-27"', 'updated: "2026-02-30"'),
                "invalid-date",
                lineOf('updated: "2026-12-27"'),
            ],
            [
                "future updated",
                (s) =>
                    s.replace('updated: "2026-12-27"', 'updated: "2027-01-05"'),
                "future-date",
                lineOf('updated: "2026-12-27"'),
            ],
            [
                "future published",
                (s) =>
                    s
                        .replace(
                            'published: "2026-12-25"',
                            'published: "2027-01-05"',
                        )
                        .replace(
                            'updated: "2026-12-27"',
                            'updated: "2027-01-05"',
                        ),
                "future-date",
                lineOf('published: "2026-12-25"'),
            ],
            [
                "future checked",
                (s) =>
                    s.replace('checked: "2026-12-27"', 'checked: "2027-01-05"'),
                "future-date",
                lineOf('checked: "2026-12-27"'),
            ],
            [
                "unknown tag",
                (s) =>
                    s.replace(
                        "{% kupst-instrument /%}",
                        '{% widget name="bar" /%}',
                    ),
                "tag-undefined",
                lineOf("{% kupst-instrument /%}"),
            ],
            [
                "duplicate attr",
                (s) =>
                    s.replace(
                        "{% kupst-instrument /%}",
                        '{% chart name="kupst.hour" name="kupst.floor" /%}',
                    ),
                "duplicate-attribute",
                lineOf("{% kupst-instrument /%}"),
            ],
        ];
        for (const [name, mutate, code, expectedLine] of cases) {
            writeFileSync(target, mutate(kupstRaw));
            const { bundle, issues } = buildContentBundle(root, checkDay);
            assert.equal(bundle, null, name);
            const hit = issues.find((i) => i.code === code);
            assert.ok(hit, `${name}: ${JSON.stringify(issues)}`);
            assert.equal(hit.file, "TR/tr/kupst-nedir.md", name);
            assert.equal(hit.line, expectedLine, name);
        }

        const targetLine = lineOf(
            "Bir saatin fazlası diğerinin eksiğini kapatmaz.",
        );
        writeFileSync(
            target,
            kupstRaw.replace(
                "Bir saatin fazlası diğerinin eksiğini kapatmaz.",
                "Bir saatin fazlası\ndiğerinin eksiğini kapatmaz ve\nbu satırda {rule:kupst.yok} yazıldı.",
            ),
        );
        assert.equal(
            buildContentBundle(root, checkDay).issues.find(
                (i) => i.code === "unknown-rule",
            )?.line,
            targetLine + 2,
        );

        const forbidden = compileArticle(
            "TR/tr/bad.md",
            "bad",
            kupstRaw.replace("{% kupst-instrument /%}", "```js\nalert(1)\n```"),
            ruleData,
            checkDay,
        );
        assert.equal(
            forbidden.issues.some((i) => i.code === "forbidden-node"),
            true,
        );
    } finally {
        rmSync(root, { recursive: true, force: true });
    }
});

await test("any rule id, Markdown tables, inlines, SVG media and frontmatter placeholders compile cleanly", () => {
    const root = makeTempReleaseRoot();
    try {
        const v1 = path.join(root, "releases", "v1");
        const rulesPath = path.join(v1, "rules", "TR", "rules.json");
        const raw = JSON.parse(readFileSync(rulesPath, "utf8"));
        raw.rules["example.penalty"] = [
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

10 Aralık 2026 öğle saatinde (12:00–13:00) **10 MWh** sattınız, *8 MWh* ürettiniz. PTF 2.450 TL/MWh, SMF 3.200 TL/MWh iken [KÜPST oranları](/tr/rehber/kupst-nedir/#oranlar) ve [görsel](/content-media/ornek.svg) ayrı işler; kayıp {example:sample.loss} ({example:sample.shortfall}) olur.

![Saatlik örnek grafik](ornek.svg "Örnek grafik alt yazısı")

## Karşılaştırma {% #karsilastirma %}

| Konu | Dengesizlik | KÜPST |
| --- | --- | ---: |
| Oran | {rule:imbalance.k.deficit} | {rule:kupst.tolerance.licensed} |

EPİAŞ {obs:noon.period} döneminde {obs:noon.days} gün incelendi.

{% source rule="imbalance.k.deficit" /%}
`,
        );

        assert.equal(
            buildContentBundle(root, checkDay).issues.some(
                (i) => i.code === "image-missing",
            ),
            true,
        );

        const mediaDir = path.join(v1, "media");
        mkdirSync(mediaDir, { recursive: true });
        writeFileSync(
            path.join(mediaDir, "ornek.svg"),
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 420"><rect width="800" height="420"/></svg>',
        );
        const ok = buildContentBundle(root, checkDay);
        assert.deepEqual(ok.issues, []);
        const art = ok.bundle!.articles.find(
            (a) => a.meta.slug === "dengesizlik-deneme",
        )!;
        assert.deepEqual(art.answer[1], {
            tag: "image",
            src: "ornek.svg",
            alt: "Saatlik örnek grafik",
            width: 800,
            height: 420,
            caption: "Örnek grafik alt yazısı",
        });
        assert.partialDeepStrictEqual(art.sections[0]!.blocks[0], {
            tag: "table",
            align: [null, null, "right"],
        });

        const feed = buildAtomFeed(
            ok.bundle!.articles,
            ok.bundle!.ruleData,
            checkDay,
        );
        assert.ok(!feed.includes("{rule:"));
        assert.ok(feed.includes("Dengesizlik oranı %6"));

        raw.rules["example.penalty"][0].source = "nonExistentSource";
        writeFileSync(rulesPath, JSON.stringify(raw, null, 4));
        assert.equal(
            buildContentBundle(root, checkDay).issues[0]?.code,
            "invalid-rules",
        );
    } finally {
        rmSync(root, { recursive: true, force: true });
    }
});

await test("bare-figure check names full legal phrases and lets worked examples pass", () => {
    const base = `---\ntitle: "Örnek"\ndescription: "Açıklama"\nmarket: TR\nlanguage: tr\npublished: "2026-12-26"\nupdated: "2026-12-26"\nchecked: "2026-12-26"\nsources:\n  - deviationDecision\n---\n\n`;
    assert.deepEqual(
        compileArticle(
            "TR/tr/ok.md",
            "ok",
            `${base}10 Aralık 2026 saat 12:00–13:00 arasında 10 MWh plan, 8 MWh üretim, PTF 2.450 TL/MWh ve SMF 3.200 TL/MWh ile 1.884 TL kayıp oluştu.`,
            ruleData,
            checkDay,
        ).issues,
        [],
    );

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
        assert.ok(issue?.message.includes(`"${phrase}"`), sentence);
        assert.ok(issue?.message.includes(expectedRule), sentence);
    }

    assert.equal(
        compileArticle(
            "TR/tr/old.md",
            "old",
            `${base}{% example name="kupst.hour" /%}`,
            ruleData,
            checkDay,
        ).issues.some((i) => i.code === "tag-undefined"),
        true,
    );
});

const metadata = `---
title: "Güneş santralinde üretim"
description: "Saatlik üretim planını karşılaştırırken kullanılan kaynaklar ve ölçüm örnekleri."
market: TR
language: tr
published: "2026-12-25"
updated: "2026-12-25"
checked: "2026-12-25"
sources: [deviationDecision]
---\n\n`;

await test("long heading punctuation collapses without leaving edge hyphens", () => {
    const punctuation = "—".repeat(50_000);
    const start = performance.now();
    const result = compileArticle(
        "TR/tr/ornek.md",
        "ornek",
        metadata + "## " + punctuation + "Ölçüm ve Üretim" + punctuation + "\n",
        ruleData,
        checkDay,
    );
    assert.ok(performance.now() - start < 2_000);
    assert.deepEqual(result.issues, []);
    assert.deepEqual(result.sectionIds, ["olcum-ve-uretim"]);
});

for (const [name, input, expected] of [
    ["citation", "7".repeat(50_000) + " sayılx; %8 sayılı; %5.", ['"%5"']],
    ["placeholder", "{".repeat(50_000) + " x {{typo} {}", ['"{{typo}"']],
    [
        "price",
        "1," + "7".repeat(50_000) + " TL/MW; 1.2345 TL/MWh; 2.450,50 TL/MWh.",
        ['"2345 TL/MWh"', '"2.450,50 TL/MWh"'],
    ],
    [
        "sample price prefix",
        "PTF" + " ".repeat(50_000) + "750 TL/MWh; PTF’nin   =   800 TL/MWh.",
        ['"750 TL/MWh"'],
    ],
] as const) {
    await test("long prose near a " + name + " keeps its diagnostics", () => {
        const issues: ContentIssue[] = [];
        const start = performance.now();
        checkProseFigures(
            input,
            "TR/tr/ornek.md",
            1,
            ruleData,
            checkDay,
            issues,
        );
        const elapsed = performance.now() - start;
        assert.ok(
            elapsed < 2_000,
            name + " check took " + elapsed.toFixed(1) + " ms",
        );
        assert.deepEqual(
            issues.map((issue) => issue.message.match(/"[^"]+"/)?.[0]),
            expected,
        );
    });
}

await test("bundle orders article filenames and withdrawn slugs by code unit", () => {
    const root = makeTempReleaseRoot();
    try {
        const release = path.join(root, "releases/v1");
        writeFileSync(path.join(release, "TR/tr/Zincir.md"), metadata);
        writeFileSync(
            path.join(release, "withdrawn.json"),
            '{"slugs":["a0","a-b","a","a-b"]}',
        );
        const { bundle, issues } = buildContentBundle(root, checkDay);
        assert.deepEqual(issues, []);
        const slugs =
            bundle?.articles.map((article) => article.meta.slug) ?? [];
        assert.equal(slugs[0], "Zincir");
        assert.ok(slugs.includes("kupst-nedir"));
        assert.deepEqual(
            slugs,
            [...slugs].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0)),
        );
        assert.deepEqual(bundle?.withdrawn, ["a", "a-b", "a0"]);
    } finally {
        rmSync(root, { recursive: true, force: true });
    }
});

await test("content errors point to the author's Markdown and tag inputs", () => {
    const media = new Map([
        ["chart.svg", { width: 120, height: 80 }],
        ["broken.png", null],
    ]);
    for (const [text, code, header] of [
        ["![](chart.svg)", "image-alt", metadata],
        ["![Üretim](broken.png)", "image-size", metadata],
        ["![Üretim](../chart.svg)", "invalid-image", metadata],
        ["Grafik: ![Üretim](chart.svg)", "inline-image", metadata],
        [
            '{% image src="chart.svg" alt="Üretim" width=120 /%}',
            "invalid-attribute",
            metadata,
        ],
        [
            '{% image src="missing.svg" alt="Üretim" /%}',
            "image-missing",
            metadata,
        ],
        ['{% image src="broken.png" alt="Üretim" /%}', "image-size", metadata],
        ["{% note text=$draft /%}", "dynamic-expression", metadata],
        ["### Dönem", "heading-level", metadata],
        ["[Üretim](ftp://example.test)", "invalid-link", metadata],
        ["{example:hour.amount@2026-02-31}", "invalid-date", metadata],
        ["{number:sample}", "unknown-placeholder", metadata],
        [
            '## Kaynak\n\n{% source doc="yok" article="madde 1" /%}',
            "unknown-source",
            metadata,
        ],
        ['## Kaynak\n\n{% source rule="yok" /%}', "unknown-rule", metadata],
        [
            '{% source doc="deviationDecision" article="madde 1" /%}',
            "source-outside-section",
            metadata,
        ],
        ["## Ölçüm\n\n## Ölçüm", "duplicate-section-id", metadata],
        [
            "Ölçüm bilgileri.",
            "unknown-source",
            metadata.replace("deviationDecision", "yok"),
        ],
        ["Ölçüm bilgileri.", "missing-frontmatter", ""],
        [
            "Ölçüm bilgileri.",
            "yaml-syntax",
            metadata.replace("[deviationDecision]", "["),
        ],
        [
            "Ölçüm bilgileri.",
            "frontmatter",
            metadata.replace("title:", "headline:"),
        ],
        [
            "Ölçüm bilgileri.",
            "frontmatter",
            metadata.replace(
                "sources: [deviationDecision]\n",
                "sources: [deviationDecision]\ntopic:\n  id: hesaplayicilar\n  title: Hesaplayıcılar\n",
            ),
        ],
    ] as const) {
        const built = compileArticle(
            "TR/tr/ornek.md",
            "ornek",
            header + text,
            ruleData,
            checkDay,
            media,
        );
        assert.equal(built.article, null, text);
        assert.ok(
            built.issues.some((issue) => issue.code === code),
            JSON.stringify(built.issues),
        );
    }
    const ok = compileArticle(
        "TR/tr/ornek.md",
        "ornek",
        metadata +
            `{% image src="chart.svg" alt="Üretim" caption="İlk saat" /%}

## Ölçüm

1. Beklenen üretim
2. Ölçülen üretim

{% image src="broken.png" alt="Ölçüm" width=33 height=12 /%}

{% source doc="deviationDecision" article="madde 1" /%}
`,
        ruleData,
        checkDay,
        media,
    );
    assert.deepEqual(ok.issues, []);
    assert.deepEqual(ok.article?.answer, [
        {
            tag: "image",
            src: "chart.svg",
            alt: "Üretim",
            width: 120,
            height: 80,
            caption: "İlk saat",
        },
    ]);
    assert.deepEqual(ok.article?.sections[0], {
        id: "olcum",
        title: "Ölçüm",
        blocks: [
            {
                tag: "list",
                ordered: true,
                items: [["Beklenen üretim"], ["Ölçülen üretim"]],
            },
            {
                tag: "image",
                src: "broken.png",
                alt: "Ölçüm",
                width: 33,
                height: 12,
            },
            {
                tag: "sources",
                refs: [{ doc: "deviationDecision", article: "madde 1" }],
            },
        ],
    });
});

await test("a withdrawn guide, a broken rules file, and an absent question anchor block packaging", () => {
    const root = makeTempReleaseRoot();
    try {
        const release = path.join(root, "releases/v1");
        const guidePath = path.join(release, "TR/tr/kupst-nedir.md");
        const rulesPath = path.join(release, "rules/TR/rules.json");
        const withdrawn = path.join(release, "withdrawn.json");
        for (const invalid of ['{"slugs":["Wrong slug"]}', "{"]) {
            writeFileSync(withdrawn, invalid);
            const built = buildContentBundle(root, checkDay);
            assert.equal(built.bundle, null);
            assert.equal(built.issues[0]?.code, "invalid-withdrawn");
        }
        writeFileSync(withdrawn, '{"slugs":["kupst-nedir"]}');
        assert.equal(
            buildContentBundle(root, checkDay).issues[0]?.code,
            "withdrawn-slug",
        );
        writeFileSync(withdrawn, '{"slugs":[]}');

        writeFileSync(
            guidePath,
            kupstRaw.replace('anchor: "hangi-plan"', 'anchor: "olmayan"'),
        );
        const brokenAnchor = buildContentBundle(root, checkDay);
        assert.equal(brokenAnchor.bundle, null);
        assert.match(
            brokenAnchor.issues.find((i) => i.code === "broken-anchor")
                ?.message ?? "",
            /#olmayan/,
        );
        writeFileSync(
            guidePath,
            kupstRaw +
                "\n[Ayrıntılar](#olmayan)\n[Hesap](/tr/hesapla/kupst/#yok)\n[Boş](#)\n",
        );
        const anchorIssues = buildContentBundle(root, checkDay).issues.filter(
            (i) => i.code === "broken-anchor",
        );
        assert.equal(anchorIssues.length, 3);
        assert.match(anchorIssues[0]?.message ?? "", /#olmayan/);
        assert.match(anchorIssues[1]?.message ?? "", /#yok/);
        assert.match(anchorIssues[2]?.message ?? "", /#"/);

        writeFileSync(
            guidePath,
            kupstRaw + "\n[Ana içerik](/tr/hesapla/kupst/#main-content)\n",
        );
        assert.deepEqual(buildContentBundle(root, checkDay).issues, []);

        writeFileSync(
            guidePath,
            kupstRaw +
                "\n[Arıza](/tr/hesapla/ariza/)\n[EU 15m](/eu-15min/)\n[Method](/how-we-measure-forecasts/)\n[Sunrise](/solar-timestamp-alignment/)\n[İletişim](/tr/iletisim/)\n[Eski iletişim](/tr/contact/)\n",
        );
        assert.deepEqual(buildContentBundle(root, checkDay).issues, []);

        writeFileSync(
            guidePath,
            kupstRaw + "\n[Yok](/tr/hesapla/olmayan-hesap/)\n",
        );
        assert.equal(
            buildContentBundle(root, checkDay).issues.some(
                (i) =>
                    i.code === "broken-link" &&
                    i.message.includes("/tr/hesapla/olmayan-hesap/"),
            ),
            true,
        );

        const rules = JSON.parse(readFileSync(rulesPath, "utf8"));
        rules.rules["imbalance.ceilingStep"] = rules.rules["plan.firstNotice"];
        writeFileSync(rulesPath, JSON.stringify(rules));
        assert.equal(
            buildContentBundle(root, checkDay).issues.some(
                (i) =>
                    i.code === "invalid-rules" &&
                    i.message.includes("imbalance.ceilingStep"),
            ),
            true,
        );

        const freshRules = JSON.parse(
            readFileSync(
                path.join(repoContentDir, "rules/TR/rules.json"),
                "utf8",
            ),
        );
        freshRules.rules["plan.firstNotice"][0].value = "750";
        writeFileSync(rulesPath, JSON.stringify(freshRules));
        const wrongNumber = buildContentBundle(root, checkDay);
        assert.equal(wrongNumber.bundle, null);
        assert.match(
            wrongNumber.issues[0]?.message ?? "",
            /rules\.plan\.firstNotice\.0\.value:.*expected number/i,
        );

        writeFileSync(rulesPath, "{");
        const brokenFile = buildContentBundle(root, checkDay);
        assert.equal(brokenFile.bundle, null);
        assert.equal(brokenFile.issues[0]?.file, "rules/TR/rules.json");
        assert.equal(brokenFile.issues[0]?.code, "invalid-rules");
    } finally {
        rmSync(root, { recursive: true, force: true });
    }
});

await test("the content package accepts each reserved instrument and rejects unknown, misplaced and duplicate blocks", () => {
    const frontmatter = `---
title: "Üretim planı"
heading: "Kapılar kapanmadan"
headingAccent: "planı güncelleyin"
description: "Güneş santralinin planını bildirdiği saat."
market: TR
language: tr
published: "2026-12-26"
updated: "2026-12-26"
checked: "2026-12-26"
sources: [consolidatedDuy]
---

Üretim planını {rule:plan.firstNotice} sonrasında güncelleyin.

## Hesap {% #hesapla role="exercise" %}

`;
    const compile = (slug: string, text: string) =>
        compileArticle(
            `TR/tr/${slug}.md`,
            slug,
            frontmatter + text,
            ruleData,
            checkDay,
        );
    for (const [slug, name, url] of [
        ["kupst-nedir", "kupst-instrument", "/tr/hesapla/kupst/"],
        [
            "enerji-dengesizligi",
            "imbalance-instrument",
            "/tr/rehber/enerji-dengesizligi/",
        ],
        ["kgup", "kgup-instrument", "/tr/rehber/kgup/"],
    ]) {
        const result = compile(slug!, `{% ${name} /%}`);
        assert.deepEqual(result.issues, []);
        assert.equal(result.article?.meta.path, url);
        assert.equal(result.article?.meta.headingAccent, "planı güncelleyin");
        assert.deepEqual(result.article?.exercise?.blocks, [
            { tag: "instrument", name },
        ]);
        const impact = findImpact(
            {
                schemaVersion: 1,
                version: "test",
                articles: [result.article],
                ruleData,
            },
            { rule: "market.dayAheadOfferClose" },
        );
        assert.deepEqual(impact.calculators, [
            { title: "Üretim planı", path: url, embedded: true },
        ]);
    }
    const incompleteRules = { ...ruleData.rules };
    delete incompleteRules["imbalance.k.deficit"];
    const missingRule = compileArticle(
        "TR/tr/enerji-dengesizligi.md",
        "enerji-dengesizligi",
        frontmatter + "{% imbalance-instrument /%}",
        { ...ruleData, rules: incompleteRules },
        checkDay,
    );
    assert.ok(
        missingRule.issues.some(
            ({ code, message }) =>
                code === "unknown-rule" &&
                message.includes("imbalance.k.deficit"),
        ),
    );
    for (const [slug, block, issue] of [
        ["kgup", "{% future-instrument /%}", "tag-undefined"],
        ["kgup", "{% kupst-instrument /%}", "instrument-placement"],
        [
            "kgup",
            "{% kgup-instrument /%}\n\n{% kgup-instrument /%}",
            "instrument-placement",
        ],
        ["kgup", '{% kgup-instrument value="oops" /%}', "invalid-attribute"],
    ]) {
        const result = compile(slug!, block!);
        assert.equal(result.article, null);
        assert.ok(result.issues.some(({ code }) => code === issue));
    }
});

await test("the rule register rejects a clock outside the local day or between minutes", () => {
    const raw = JSON.parse(
        readFileSync(path.join(repoContentDir, "rules/TR/rules.json"), "utf8"),
    );
    const rule = raw.rules["plan.firstNotice"][0];
    for (const value of [-1, 0.5, 1440]) {
        rule.value = value;
        assert.throws(
            () => parseRuleData(raw),
            /clockMinutes must be whole minutes from 0 through 1439/,
        );
    }
    for (const value of [0, 1439]) {
        rule.value = value;
        assert.equal(
            parseRuleData(raw).rules["plan.firstNotice"]?.[0].value,
            value,
        );
    }
});

await test("the calculator, chart and note tags of published guides still compile", () => {
    const compiled = compileArticle(
        "TR/tr/kupst-nedir.md",
        "kupst-nedir",
        `---
title: "KÜPST hesaplama"
description: "Güneş santralinin teslim saati için uygulanacak piyasa adımları."
market: TR
language: tr
published: "2026-12-25"
updated: "2026-12-25"
checked: "2026-12-25"
sources: [consolidatedDuy]
---

{% calc kind="kupst" title="Saatinizi hesaplayın" plant="licensed" plan=10 actual=8 ptf=600 smf=400 /%}

{% chart name="imbalance.hour" /%}

{% note text="Oranlar değişmiyor." /%}
`,
        ruleData,
        checkDay,
    );
    assert.deepEqual(compiled.issues, []);
    assert.ok(compiled.article);
    assert.deepEqual(
        compiled.article.answer.map(({ tag }) => tag),
        ["calc", "chart", "note"],
    );
    const reviewed = structuredClone(ruleData);
    reviewed.rules["kupst.priceFloor"]![0].underReview = {
        since: checkDay,
        gazetteUrl: "https://example.test/yayin",
    };
    const [notice] = collectQuarantineNotices({
        schemaVersion: 2,
        version: "test",
        articles: [compiled.article],
        ruleData: reviewed,
    });
    assert.match(notice?.suggestion ?? "", /\/tr\/hesapla\/kupst\//);
});

await test("a guide cannot supply a calculator rate", () => {
    const raw = JSON.parse(
        readFileSync(
            path.join(repoContentDir, "rules", "TR", "rules.json"),
            "utf8",
        ),
    );
    for (const code of [
        "imbalance.k.deficit",
        "kupst.priceFloor",
        "market.priceCeiling",
        "balancing.quarterHour",
        "yekdem.solarJ",
    ]) {
        assert.throws(
            () =>
                parseRuleData({
                    ...raw,
                    rules: {
                        ...raw.rules,
                        [code]: raw.rules["plan.firstNotice"],
                    },
                }),
            /Set this rate in the console/,
        );
    }
});

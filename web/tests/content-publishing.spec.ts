import { spawn, spawnSync } from "node:child_process";
import {
    cpSync,
    mkdtempSync,
    readFileSync,
    rmSync,
    symlinkSync,
    unlinkSync,
    writeFileSync,
} from "node:fs";
import os from "node:os";
import path from "node:path";
import { test, expect } from "./support/test";
import { buildAtomFeed } from "../src/lib/content/feed";
import { MISSING_RULE_NOTICE } from "../src/lib/content/figures";
import { findImpact } from "../src/lib/content/impact";
import { writeContentBundle } from "../src/lib/content/package";
import {
    clearContentCache,
    defaultContentRoot,
    plainSectionsOf,
    readBundle,
} from "../src/lib/content/store";

const repoContentDir = defaultContentRoot();
const checkDay = "2026-12-26";

function makeTempReleaseRoot(): string {
    const root = mkdtempSync(path.join(os.tmpdir(), "pyracast-content-"));
    const v1 = path.join(root, "releases", "v1");
    cpSync(repoContentDir, v1, { recursive: true });
    expect(writeContentBundle(v1, checkDay).bundle).not.toBeNull();
    symlinkSync("releases/v1", path.join(root, "current"));
    return root;
}

async function withLiveServer(
    root: string,
    port: number,
    probePath: string,
    fn: (origin: string) => Promise<void>,
) {
    const child = spawn(
        "npm",
        ["start", "--", "--hostname", "127.0.0.1", "--port", String(port)],
        {
            env: {
                ...process.env,
                PYRACAST_CONTENT_DIR: root,
                NODE_ENV: "production",
            },
            stdio: "ignore",
        },
    );
    try {
        const origin = `http://127.0.0.1:${port}`;
        let ready = false;
        for (let i = 0; i < 60; i++) {
            try {
                if ((await fetch(`${origin}${probePath}`)).status === 200) {
                    ready = true;
                    break;
                }
            } catch {
                // wait for server start
            }
            await new Promise((r) => setTimeout(r, 250));
        }
        expect(ready, `server ready at ${probePath}`).toBe(true);
        await fn(origin);
    } finally {
        child.kill("SIGTERM");
        rmSync(root, { recursive: true, force: true });
    }
}

const madeUpArticle = `---
title: "Dengesizlik ve plan notu"
description: "Güneş santrallerinde kod değiştirmeden eklenen örnek rehber: taban fiyat, tolerans ve gün içi plan güncelleme süresi."
market: TR
language: tr
published: "2026-12-26"
updated: "2026-12-26"
checked: "2026-12-26"
sources:
  - deviationDecision
topic:
  id: "plan"
  title: "Üretim planı ve KÜPST"
questions:
  - question: "Plan notu nasıl işler?"
    type: "Deneme rehberi"
---

Taban fiyat {rule:kupst.priceFloor} düzeyindedir ve lisanslı GES toleransı {rule:kupst.tolerance.licensed} olarak uygulanır.

## Deneme hesabı {% #deneme-hesabi %}

{% calc kind="kupst" title="Deneme saati" plant="licensed" plan=10 actual=8 ptf=600 smf=400 /%}

{% note text="GİP kapanışından sonraki {rule:plan.updateAfterIntradayGate} içinde son plan güncellenebilir." /%}

{% source rule="kupst.priceFloor" /%}
`;

test("runtime bundle reader switches symlink releases and keeps last good on bad or dangling pointer", () => {
    const root = makeTempReleaseRoot();
    clearContentCache();
    try {
        expect(readBundle(root).version).toBe("v1");
        const v2 = path.join(root, "releases", "v2");
        cpSync(repoContentDir, v2, { recursive: true });
        writeFileSync(
            path.join(v2, "TR", "tr", "deneme-rehberi.md"),
            madeUpArticle,
        );
        expect(writeContentBundle(v2, checkDay).bundle).not.toBeNull();
        unlinkSync(path.join(root, "current"));
        symlinkSync("releases/v2", path.join(root, "current"));

        const b2 = readBundle(root);
        expect(b2.version).toBe("v2");
        expect(b2.articles).toHaveLength(2);

        const kupst = b2.articles.find((a) => a.meta.slug === "kupst-nedir")!;
        const sections = plainSectionsOf(kupst, b2.ruleData, checkDay);
        expect(sections.map((s) => s.id)).toEqual([
            "ozet",
            "hesapla",
            "nasil-hesaplanir",
            "oranlar",
            "hangi-plan",
            "ne-degisiyor",
            "notlar",
        ]);
        const allPlain = sections.map((s) => s.text).join("\n");
        expect(allPlain).not.toMatch(/\{%|%\}|\{rule:/);
        expect(allPlain).toContain("Lisanslı GES");
        expect(allPlain).toContain("45,00");
        expect(allPlain).toContain("EPİAŞ nihai uzlaştırma");

        const atom = buildAtomFeed(b2.articles, b2.ruleData, checkDay);
        expect(atom).toContain("<updated>2026-12-26T00:00:00Z</updated>");
        expect(atom).toContain(
            "https://pyracast.app/tr/rehber/deneme-rehberi/",
        );

        const v3 = path.join(root, "releases", "v3-bad");
        cpSync(v2, v3, { recursive: true });
        writeFileSync(
            path.join(v3, "bundle.json"),
            JSON.stringify({ schemaVersion: 99, articles: [] }),
        );
        unlinkSync(path.join(root, "current"));
        symlinkSync("releases/v3-bad", path.join(root, "current"));
        expect(readBundle(root).version).toBe("v2");

        writeFileSync(
            path.join(root, "bundle.json"),
            readFileSync(path.join(root, "releases", "v1", "bundle.json")),
        );
        unlinkSync(path.join(root, "current"));
        symlinkSync("releases/missing", path.join(root, "current"));
        expect(readBundle(root).version).toBe("v2");

        rmSync(path.join(root, "bundle.json"), { force: true });
        unlinkSync(path.join(root, "current"));
        expect(readBundle(root).version).toBe("v2");
    } finally {
        clearContentCache();
        rmSync(root, { recursive: true, force: true });
    }
});

test("feed works and unknown guide paths carry noindex", async ({
    request,
}) => {
    const feedRes = await request.get("/tr/rehber/feed.xml");
    expect(feedRes.status()).toBe(200);
    expect(feedRes.headers()["content-type"]).toContain("application/atom+xml");
    expect(await feedRes.text()).toContain(
        "https://pyracast.app/tr/rehber/kupst-nedir/",
    );
    const missing = await request.get("/tr/rehber/olmayan-rehber/");
    expect(missing.status()).toBe(404);
    expect(missing.headers()["x-robots-tag"]).toBe("noindex, nofollow");
});

test("a second article serves live with list, feed, sitemap, noindex guard and rendered gate", async () => {
    const root = makeTempReleaseRoot();
    const v1 = path.join(root, "releases", "v1");
    writeFileSync(
        path.join(v1, "TR", "tr", "deneme-rehberi.md"),
        madeUpArticle,
    );
    expect(writeContentBundle(v1, checkDay).bundle).not.toBeNull();

    await withLiveServer(
        root,
        3191,
        "/tr/rehber/deneme-rehberi/",
        async (origin) => {
            const res = await fetch(`${origin}/tr/rehber/deneme-rehberi/`);
            expect(res.headers.get("x-robots-tag")).toBeNull();
            const html = await res.text();
            expect(html).toContain("Dengesizlik ve plan notu");
            expect(html).toContain("45,00");

            expect(
                await (await fetch(`${origin}/tr/rehber/`)).text(),
            ).toContain("Plan notu nasıl işler?");
            expect(
                await (await fetch(`${origin}/tr/rehber/feed.xml`)).text(),
            ).toContain("https://pyracast.app/tr/rehber/deneme-rehberi/");
            const sitemap = await (await fetch(`${origin}/sitemap.xml`)).text();
            expect(sitemap).toContain(
                "https://pyracast.app/tr/rehber/deneme-rehberi/",
            );
            expect(
                sitemap
                    .split("<url>")
                    .find((b) =>
                        b.includes("https://pyracast.app/tr/rehber/</loc>"),
                    ),
            ).toContain("<lastmod>2026-12-26</lastmod>");

            const missing = await fetch(`${origin}/tr/rehber/yok-boyle-yazi/`);
            expect(missing.status).toBe(404);
            expect(missing.headers.get("x-robots-tag")).toBe(
                "noindex, nofollow",
            );

            const gate = spawnSync(
                "node",
                [
                    "--disable-warning=MODULE_TYPELESS_PACKAGE_JSON",
                    "src/lib/content/cli.mjs",
                    v1,
                    checkDay,
                    "--url",
                    origin,
                    "--skip-lighthouse",
                ],
                { encoding: "utf8" },
            );
            expect(gate.status, gate.stderr).toBe(0);
        },
    );
});

test("expired rule renders marked notice, and underReview quarantine propagates to guide, calculator, gate and feed", async () => {
    const root = makeTempReleaseRoot();
    const v1 = path.join(root, "releases", "v1");
    const rulesFile = path.join(v1, "rules", "TR", "rules.json");
    const raw = JSON.parse(readFileSync(rulesFile, "utf8"));
    const gazette =
        "https://www.resmigazete.gov.tr/eskiler/2026/12/20261226-1.htm";
    raw.rules["kupst.priceFloor"][0].underReview = {
        since: "2026-12-26",
        gazetteUrl: gazette,
    };
    raw.rules["demo.expiredRate"] = [
        {
            value: 0.04,
            unit: "ratio",
            appliesTo: "Deneme",
            validFrom: "2026-11-01",
            validUntil: "2026-12-01",
            source: "deviationDecision",
            article: "madde 1",
        },
    ];
    writeFileSync(rulesFile, `${JSON.stringify(raw, null, 4)}\n`);
    writeFileSync(
        path.join(v1, "TR", "tr", "sure-dolmus.md"),
        `---\ntitle: "Eski oran {rule:demo.expiredRate}"\ndescription: "Süresi dolmuş kural testi {rule:demo.expiredRate}."\nmarket: TR\nlanguage: tr\npublished: "2026-11-01"\nupdated: "2026-11-01"\nchecked: "2026-11-01"\nsources:\n  - deviationDecision\n---\n\nBu kural {rule:demo.expiredRate} olarak uygulanıyordu.\n\n## Örnek bölüm {% #ornek role="exercise" %}\n\nBu bölümde hesaplayıcı olmadan başlık görünmelidir.\n`,
    );
    const built = writeContentBundle(v1, "2026-11-15");
    expect(built.bundle).not.toBeNull();

    const bySource = findImpact(built.bundle!, { source: "deviationDecision" });
    expect(bySource.rules).toContain("kupst.tolerance.licensed");
    expect(bySource.pages.map((p) => p.path)).toContain(
        "/tr/rehber/kupst-nedir/",
    );
    expect(bySource.calculators.map((c) => c.path)).toContain(
        "/tr/hesapla/kupst/",
    );
    expect(findImpact(built.bundle!, { article: "madde 5" }).rules).toEqual([
        "balancing.quarterHour",
    ]);

    const feed = buildAtomFeed(
        built.bundle!.articles,
        built.bundle!.ruleData,
        checkDay,
    );
    expect(feed).toContain(
        '<category term="under-review" label="İncelemede"/>',
    );
    expect(feed).toContain(
        "Bu kural 26 Aralık 2026 değişti, metni yeniliyoruz.",
    );

    const gate = spawnSync(
        "node",
        [
            "--disable-warning=MODULE_TYPELESS_PACKAGE_JSON",
            "src/lib/content/cli.mjs",
            v1,
            "2026-11-15",
        ],
        { encoding: "utf8" },
    );
    expect(gate.stdout).toContain("QUARANTINE");

    await withLiveServer(
        root,
        3192,
        "/tr/rehber/sure-dolmus/",
        async (origin) => {
            const expiredHtml = await (
                await fetch(`${origin}/tr/rehber/sure-dolmus/`)
            ).text();
            expect(expiredHtml).toContain(MISSING_RULE_NOTICE);
            expect(expiredHtml).toContain('data-rule-notice="missing"');
            expect(expiredHtml).toContain("Örnek bölüm");

            const guideHtml = await (
                await fetch(`${origin}/tr/rehber/kupst-nedir/`)
            ).text();
            expect(guideHtml).toContain(
                "Bu kural 26 Aralık 2026 değişti, metni yeniliyoruz.",
            );
            expect(guideHtml).toContain(gazette);

            const calcHtml = await (
                await fetch(`${origin}/tr/hesapla/kupst/`)
            ).text();
            expect(
                (
                    calcHtml.match(
                        /Bu kural 26 Aralık 2026 değişti, metni yeniliyoruz\./g,
                    ) ?? []
                ).length,
            ).toBeGreaterThanOrEqual(2);
        },
    );
});

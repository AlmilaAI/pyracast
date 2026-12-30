import { createHash } from "node:crypto";
import { execFile, spawn } from "node:child_process";
import { once } from "node:events";
import {
    cpSync,
    existsSync,
    mkdirSync,
    mkdtempSync,
    readdirSync,
    readFileSync,
    renameSync,
    rmSync,
    symlinkSync,
    unlinkSync,
    writeFileSync,
} from "node:fs";
import os from "node:os";
import path from "node:path";
import { promisify } from "node:util";
import { test, expect } from "./support/test";
import type { ContentBundle } from "../src/lib/content/blocks";
import { MISSING_RULE_NOTICE } from "../src/lib/content/figures";
import { writeContentBundle } from "../content-tools/package";
import {
    contentVersionHeader,
    defaultContentRoot,
    readBundle,
    readBundleVersion,
} from "../src/lib/content/store";
import { ingestServerSnapshot, runSnapshot } from "../testing/server-coverage";
import { coverageRun } from "./support/server";
import { gzipBytes } from "../testing/bundle-budget";
import budget from "../bundle-budget.json";

const repoContentDir = defaultContentRoot();
const checkDay = "2026-12-27";

function makeTempReleaseRoot(articles?: Record<string, string>): string {
    const root = mkdtempSync(path.join(os.tmpdir(), "pyracast-content-"));
    const v1 = path.join(root, "releases", "v1");
    cpSync(repoContentDir, v1, { recursive: true });
    if (articles) {
        const guides = path.join(v1, "TR", "tr");
        rmSync(guides, { recursive: true });
        mkdirSync(guides, { recursive: true });
        for (const [slug, markdown] of Object.entries(articles)) {
            writeFileSync(path.join(guides, slug + ".md"), markdown);
        }
    }
    expect(writeContentBundle(v1, checkDay).bundle).not.toBeNull();
    symlinkSync("releases/v1", path.join(root, "current"));
    return root;
}

async function withLiveServer(
    root: string,
    fn: (origin: string) => Promise<void>,
) {
    const snapshots = coverageRun() ? path.join(root, "coverage") : undefined;
    const child = spawn(
        process.execPath,
        [
            "node_modules/next/dist/bin/next",
            "start",
            "--hostname",
            "127.0.0.1",
            "--port",
            "0",
        ],
        {
            env: {
                ...process.env,
                PYRACAST_CONTENT_DIR: root,
                PYRACAST_MARKET_RULES_DIR: existsSync(path.join(root, "rates"))
                    ? path.join(root, "rates")
                    : process.env.PYRACAST_MARKET_RULES_DIR,
                NODE_ENV: "production",
                ...(snapshots ? { NODE_V8_COVERAGE: snapshots } : {}),
            },
            stdio: ["ignore", "pipe", "pipe"],
        },
    );
    let output = "";
    child.stdout.on("data", (chunk: Buffer) => {
        output += chunk.toString();
    });
    child.stderr.on("data", (chunk: Buffer) => {
        output += chunk.toString();
    });
    const exited = once(child, "close");
    let origin: string | undefined;
    try {
        await expect
            .poll(
                async () => {
                    if (child.exitCode !== null) throw new Error(output);
                    origin = output.match(
                        /Local:\s+(http:\/\/127\.0\.0\.1:\d+)/,
                    )?.[1];
                    if (!origin) return false;
                    try {
                        return (await fetch(origin + "/identity/microsoft.svg"))
                            .ok;
                    } catch {
                        return false;
                    }
                },
                { timeout: 15_000 },
            )
            .toBe(true);
        await fn(origin!);
    } finally {
        try {
            child.kill("SIGTERM");
            await exited;
            if (snapshots && child.pid && origin)
                await ingestServerSnapshot(
                    runSnapshot(snapshots, { pid: child.pid, threadId: 0 }),
                );
        } finally {
            rmSync(root, { recursive: true, force: true });
        }
    }
}

const secondGuide = `---
title: "Dengesizlik & plan notu"
description: "Güneş santrallerinde kod değiştirmeden eklenen örnek rehber: taban fiyat, tolerans ve gün içi plan güncelleme süresi."
market: TR
language: tr
published: "2026-12-24"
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

**Üretim planı**, *piyasa kapanmadan* [güncellenebilir](/tr/hesapla/kupst/). [EPİAŞ](https://www.epias.com.tr/) veriyi yayımlar.

{% image src="ornek.svg" alt="Saatlik üretim" caption="Ölçüm grafiği" /%}

## Deneme hesabı {% #deneme-hesabi %}

1. Planlanan üretimi girin.
2. Ölçülen üretimi girin.

- Piyasa fiyatını girin.

| Santral | Tolerans |
| --- | ---: |
| Lisanslı | {rule:kupst.tolerance.licensed} |

{% image src="ornek.svg" alt="Üretim planı çizimi" /%}

{% chart name="kupst.floor" /%}

{% calc kind="kupst" title="Deneme saati" plant="licensed" plan=10 actual=8 ptf=600 smf=400 /%}

{% note text="GİP kapanışından sonraki {rule:plan.updateAfterIntradayGate} içinde son plan güncellenebilir." /%}

{% source rule="kupst.priceFloor" /%}
{% source doc="deviationDecision" article="madde 2" /%}
`;

test("a running site keeps the last good package during a failed publication", async () => {
    const root = makeTempReleaseRoot();
    const pointer = path.join(root, "current");
    unlinkSync(pointer);
    await withLiveServer(root, async (origin) => {
        const feedPath = origin + "/tr/rehber/feed.xml";
        const unavailable = await fetch(feedPath);
        expect(unavailable.status).toBe(503);
        expect(unavailable.headers.get("retry-after")).toBe("60");

        const home = await fetch(origin + "/tr/");
        expect(home.status).toBe(200);
        expect(await home.text()).not.toContain('id="hour-cost"');

        const v1 = path.join(root, "releases/v1");
        const trDir = path.join(v1, "TR/tr");
        const guideFile = path.join(trDir, "kupst-nedir.md");
        const guide = readFileSync(guideFile, "utf8");
        rmSync(trDir, { recursive: true, force: true });
        mkdirSync(trDir, { recursive: true });
        expect(writeContentBundle(v1, checkDay).issues).toEqual([]);
        symlinkSync("releases/v1", pointer);
        const emptyFeed = await (await fetch(feedPath)).text();
        expect(emptyFeed).toContain("<updated>2026-01-01T00:00:00Z</updated>");
        expect(emptyFeed).not.toContain("<entry>");

        const v2 = path.join(root, "releases/v2");
        cpSync(v1, v2, { recursive: true });
        writeFileSync(
            path.join(v2, "TR/tr/kupst-nedir.md"),
            guide.replace(
                "[1 Ocak 2027'deki diğer değişiklikler](/tr/rehber/ges-2027-degisiklikleri/)",
                "",
            ),
        );
        expect(writeContentBundle(v2, checkDay).issues).toEqual([]);
        unlinkSync(pointer);
        symlinkSync("releases/v2", pointer);
        const healthy = await (await fetch(feedPath)).text();
        expect(healthy).toContain("<updated>2026-12-27T00:00:00Z</updated>");
        expect(healthy).toContain("45,00");
        expect(healthy).toContain("KÜPST nasıl hesaplanır?");
        expect(healthy).not.toContain("Bir saati veya günü hesaplayın");
        expect(healthy).not.toContain("(#");
        expect(healthy).not.toMatch(/\{%|%\}|\{rule:/);
        expect(await (await fetch(feedPath)).text()).toBe(healthy);

        const bundleFile = path.join(v2, "bundle.json");
        const bundle = JSON.parse(readFileSync(bundleFile, "utf8"));
        writeFileSync(
            bundleFile,
            JSON.stringify({ ...bundle, withdrawn: [99] }),
        );
        expect(await (await fetch(feedPath)).text()).toBe(healthy);
        writeFileSync(
            bundleFile,
            JSON.stringify({ ...bundle, schemaVersion: 99 }),
        );
        expect(await (await fetch(feedPath)).text()).toBe(healthy);
        unlinkSync(pointer);
        symlinkSync("releases/missing", pointer);
        expect(await (await fetch(feedPath)).text()).toBe(healthy);
        const missingMedia = await fetch(origin + "/content-media/ornek.svg");
        expect(missingMedia.status).toBe(404);
        expect(missingMedia.headers.get("cache-control")).toBe("no-store");
        const traversalMedia = await fetch(
            origin + "/content-media/..%2Fsecret",
        );
        expect(traversalMedia.status).toBe(404);
        expect(traversalMedia.headers.get("cache-control")).toBe("no-store");
    });
});

test("feed works and unknown guide paths carry noindex", async ({
    request,
}) => {
    const feedRes = await request.get("/tr/rehber/feed.xml");
    expect(feedRes.status()).toBe(200);
    expect(feedRes.headers()["content-type"]).toContain("application/atom+xml");
    expect(await feedRes.text()).toContain(
        "https://pyracast.app/tr/hesapla/kupst/",
    );
    const missing = await request.get("/tr/rehber/olmayan-rehber/");
    expect(missing.status()).toBe(404);
    expect(missing.headers()["x-robots-tag"]).toBe("noindex, nofollow");
});

test("a second article serves live with list, feed, sitemap, noindex guard and rendered gate", async () => {
    const root = makeTempReleaseRoot();
    const v1 = path.join(root, "releases", "v1");
    writeFileSync(path.join(v1, "TR", "tr", "deneme-rehberi.md"), secondGuide);
    const media = path.join(v1, "media");
    mkdirSync(media, { recursive: true });
    writeFileSync(
        path.join(media, "ornek.svg"),
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 80"><rect width="120" height="80"/></svg>',
    );
    expect(writeContentBundle(v1, checkDay).issues).toEqual([]);

    await withLiveServer(root, async (origin) => {
        const res = await fetch(`${origin}/tr/rehber/deneme-rehberi/`);
        expect(res.headers.get("x-robots-tag")).toBeNull();
        const html = await res.text();
        expect(html).toContain("Dengesizlik &amp; plan notu");
        expect(html).toContain("<strong>Üretim planı</strong>");
        expect(html).toContain("<em>piyasa kapanmadan</em>");
        expect(html).toContain(
            'href="https://www.epias.com.tr/" rel="noopener noreferrer"',
        );
        expect(html).toContain('alt="Saatlik üretim"');
        expect(html).toContain("<figcaption>Ölçüm grafiği</figcaption>");
        expect(html).toContain('alt="Üretim planı çizimi"');
        expect(html).toContain('<th scope="row">Lisanslı</th>');
        expect(html).toContain('data-align="right"');
        expect(html).toContain("<li>Planlanan üretimi girin.</li>");
        expect(html).toContain("<li>Piyasa fiyatını girin.</li>");
        expect(html).toContain("madde 2");
        const image = await fetch(`${origin}/content-media/ornek.svg`);
        expect(image.status).toBe(200);
        expect(image.headers.get("content-type")).toContain("image/svg+xml");
        expect(html).toContain("45,00");

        expect(await (await fetch(`${origin}/tr/rehber/`)).text()).toContain(
            "Plan notu nasıl işler?",
        );
        const feed = await (await fetch(`${origin}/tr/rehber/feed.xml`)).text();
        expect(feed).toMatch(
            /<entry>\s*<id>https:\/\/pyracast.app\/tr\/rehber\/deneme-rehberi\//,
        );
        expect(feed).toContain("Dengesizlik &amp; plan notu");
        expect(feed).toContain("Saatlik üretim — Ölçüm grafiği");
        expect(feed).toContain("Üretim planı çizimi");
        expect(feed).toContain("Lisanslı — Tolerans: %8");
        expect(feed).toContain("1. Planlanan üretimi girin.");
        expect(feed).toContain("- Piyasa fiyatını girin.");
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
        ).toContain("<lastmod>2026-12-27</lastmod>");

        const missing = await fetch(`${origin}/tr/rehber/yok-boyle-yazi/`);
        expect(missing.status).toBe(404);
        expect(missing.headers.get("x-robots-tag")).toBe("noindex, nofollow");

        const { stdout } = await promisify(execFile)(process.execPath, [
            "--disable-warning=MODULE_TYPELESS_PACKAGE_JSON",
            "content-tools/cli.ts",
            v1,
            checkDay,
            "--url",
            origin,
            "--skip-lighthouse",
            "--json",
        ]).catch((error: { stdout: string }) => error);
        const { gate } = JSON.parse(stdout) as { gate: { code: string }[] };
        // Vale and lychee are installed only where guides are published.
        expect(
            gate.filter(
                ({ code }) =>
                    !["vale-missing", "lychee-missing"].includes(code),
            ),
        ).toEqual([]);
    });
});

test("expired rule renders marked notice, and a newer review reaches the guide, calculator and feed", async () => {
    const root = makeTempReleaseRoot();
    const v1 = path.join(root, "releases", "v1");
    const rulesFile = path.join(v1, "rules", "TR", "rules.json");
    const raw = JSON.parse(readFileSync(rulesFile, "utf8"));
    const gazette =
        "https://www.resmigazete.gov.tr/eskiler/2026/12/20261226-1.htm";
    raw.rules["plan.updateAfterIntradayGate"][0].underReview = {
        since: "2026-12-26",
        gazetteUrl: gazette,
    };
    const rates = JSON.parse(
        readFileSync(
            path.join(process.env.PYRACAST_MARKET_RULES_DIR!, "TR.json"),
            "utf8",
        ),
    );
    for (const [firstDay, code] of [
        ["2026-12-10", "imbalance.k.deficit"],
        ["2026-12-25", "kupst.coefficient.storage"],
    ] as const) {
        rates.decisions.push({
            ...rates.decisions[0],
            firstDay,
            values: { [code]: [null, "ratio"] },
        });
    }
    rates.checksum = createHash("sha256")
        .update(JSON.stringify(rates.decisions))
        .digest("hex");
    mkdirSync(path.join(root, "rates"));
    writeFileSync(path.join(root, "rates", "TR.json"), JSON.stringify(rates));
    raw.rules["plan.intradayGateBeforeDelivery"][0].validUntil = "2026-12-24";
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
        `---\ntitle: "Eski oran {rule:demo.expiredRate}"\ndescription: "Süresi dolmuş kural testi {rule:demo.expiredRate}."\nmarket: TR\nlanguage: tr\npublished: "2026-11-01"\nupdated: "2026-11-01"\nchecked: "2026-11-01"\nsources:\n  - deviationDecision\nexamples:\n  hour: {kind: kupst, plant: storage, plan: 10, actual: 8, ptf: 600, smf: 400}\n---\n\nBu kural {rule:demo.expiredRate} olarak uygulanıyordu.\n\n## Örnek bölüm {% #ornek role="exercise" %}\n\nBu bölümde hesaplayıcı olmadan başlık görünmelidir.\n\n{% chart name="plan.window" /%}\n\n{% chart name="kupst.hour" /%}\n\n{% source rule="demo.expiredRate" /%}\n`,
    );
    // Adapt copied guides so the bundle can be published on the historical build day.
    const trDir = path.join(v1, "TR", "tr");
    for (const name of readdirSync(trDir)) {
        if (!name.endsWith(".md")) continue;
        const filePath = path.join(trDir, name);
        let text = readFileSync(filePath, "utf8").replaceAll(
            /^(published|updated|checked): "2026-12-\d\d"$/gm,
            '$1: "2026-11-15"',
        );
        if (name === "enerji-dengesizligi.md") {
            text = text.replace(
                /^.*\{example:.*$/m,
                "Enerji dengesizliği saat saat hesaplanır.",
            );
        }
        writeFileSync(filePath, text);
    }
    const built = writeContentBundle(v1, "2026-11-15");
    expect(built.bundle).not.toBeNull();

    await withLiveServer(root, async (origin) => {
        const feed = await (await fetch(`${origin}/tr/rehber/feed.xml`)).text();
        expect(feed).toContain(
            '<category term="under-review" label="İncelemede"/>',
        );
        expect(feed).toContain(
            "Bu kural 26 Aralık 2026 değişti, metni yeniliyoruz.",
        );
        expect(feed).toContain("<updated>2026-12-26T00:00:00Z</updated>");
        expect(feed).toContain(MISSING_RULE_NOTICE);

        const expiredHtml = await (
            await fetch(`${origin}/tr/rehber/sure-dolmus/`)
        ).text();
        expect(expiredHtml).toContain(MISSING_RULE_NOTICE);
        expect(expiredHtml).toContain('data-rule-notice="missing"');
        expect(expiredHtml).toContain("Örnek bölüm");
        expect(expiredHtml).not.toContain("<summary>Dayanak</summary>");
        expect(expiredHtml).toContain(
            "Bu örnek için güncel mevzuat bekleniyor.",
        );

        const guideHtml = await (
            await fetch(`${origin}/tr/hesapla/kupst/`)
        ).text();
        expect(guideHtml).toContain(
            "Bu kural 26 Aralık 2026 değişti, metni yeniliyoruz.",
        );
        expect(guideHtml).toContain(gazette);
        const imbalance = await fetch(
            origin + "/tr/rehber/enerji-dengesizligi/",
        );
        expect(imbalance.ok).toBe(true);
        expect(await imbalance.text()).toContain(
            'aria-label="Bir saatin dengesizlik hesabı"',
        );

        const calcHtml = await (
            await fetch(`${origin}/tr/hesapla/kupst/`)
        ).text();
        expect(calcHtml).not.toContain("Dengesizlik ayrı faturadır");
        expect(
            (
                calcHtml.match(
                    /Bu kural 26 Aralık 2026 değişti, metni yeniliyoruz\./g,
                ) ?? []
            ).length,
        ).toBeGreaterThanOrEqual(2);
    });
});

test("deployed instrument slots stay private until valid Markdoc is published", async () => {
    const guide = (title: string) => `---
title: "${title}"
description: "Güneş santralinin teslim saati için uygulanacak piyasa adımları."
market: TR
language: tr
published: "2026-12-26"
updated: "2026-12-26"
checked: "2026-12-26"
sources: [consolidatedDuy]
---

Üretim planını bildirin.

`;
    const anchors = [
        "hesapla",
        "nasil-hesaplanir",
        "oranlar",
        "hangi-plan",
        "ne-degisiyor",
    ];
    const root = makeTempReleaseRoot({
        "kupst-nedir":
            guide("KÜPST hesaplama") +
            anchors
                .map(
                    (id) => `## KÜPST ${id} {% #${id} %}

`,
                )
                .join(""),
        "enerji-dengesizligi": guide("Enerji dengesizliği"),
    });
    const release = path.join(root, "releases/v1");
    const kgup = path.join(release, "TR/tr/kgup.md");
    const bundleFile = path.join(release, "bundle.json");
    const previous = JSON.parse(
        readFileSync(bundleFile, "utf8"),
    ) as ContentBundle;
    previous.articles.find(
        ({ meta }) => meta.slug === "kupst-nedir",
    )!.meta.path = "/tr/rehber/kupst-nedir/";
    writeFileSync(bundleFile, JSON.stringify(previous));
    const sources = [
        ["kupst-nedir", "kupst-instrument", "/tr/hesapla/kupst/"],
        [
            "enerji-dengesizligi",
            "imbalance-instrument",
            "/tr/rehber/enerji-dengesizligi/",
        ],
        ["kgup", "kgup-instrument", "/tr/rehber/kgup/"],
    ] as const;
    await withLiveServer(root, async (origin) => {
        const fetchAt = (pathname: string) =>
            fetch(origin + pathname, { redirect: "manual" });
        const html = async (pathname: string) =>
            (await fetchAt(pathname)).text();
        const old = await fetchAt("/tr/rehber/kupst-nedir/?case=1");
        expect(old.status).toBe(308);
        expect(new URL(old.headers.get("location")!, origin).href).toBe(
            origin + "/tr/hesapla/kupst/?case=1",
        );
        const canonical = await html("/tr/hesapla/kupst/");
        for (const id of anchors) expect(canonical).toContain(`id="${id}"`);
        expect((await fetchAt("/tr/rehber/kgup/")).status).toBe(404);
        const extractCalculatorsSection = (pageHtml: string) =>
            /<section[^>]*id="hesaplayicilar"[\s\S]*?<\/section>/.exec(
                pageHtml,
            )?.[0] ?? "";

        for (const listing of [
            "/sitemap.xml",
            "/tr/rehber/feed.xml",
            "/tr/rehber/",
        ]) {
            const body = await html(listing);
            expect(body).not.toContain("/tr/rehber/kgup/");
            expect(body).not.toContain("/tr/rehber/kupst-nedir/");
            expect(body).toContain("/tr/hesapla/kupst/");
            if (listing === "/tr/rehber/") {
                // Text-only articles without instrument/calc blocks must not appear in #hesaplayicilar.
                const calcStripHtml = extractCalculatorsSection(body);
                expect(calcStripHtml).not.toBe("");
                expect(calcStripHtml).not.toContain("/tr/hesapla/kupst/");
                expect(calcStripHtml).not.toContain(
                    "/tr/rehber/enerji-dengesizligi/",
                );
            }
        }

        const kgupArticle = guide("Üretim planı");
        writeFileSync(kgup, kgupArticle + "\n{% future-instrument /%}\n");
        expect(writeContentBundle(release, checkDay).issues).toEqual(
            expect.arrayContaining([
                expect.objectContaining({ code: "tag-undefined" }),
            ]),
        );
        expect((await fetchAt("/tr/rehber/kgup/")).status).toBe(404);

        writeFileSync(kgup, kgupArticle);
        for (const [slug, name] of sources) {
            const filename = path.join(release, "TR/tr", slug + ".md");
            writeFileSync(
                filename,
                readFileSync(filename, "utf8") + `\n{% ${name} /%}\n`,
            );
        }
        expect(writeContentBundle(release, checkDay).issues).toEqual([]);
        for (const [, name, href] of sources) {
            const article = await fetchAt(href);
            expect(article.status).toBe(200);
            const body = await article.text();
            expect(body).toContain(`<div data-instrument="${name}">`);
            expect(body).toContain("BreadcrumbList");
            expect(gzipBytes(body)).toBeLessThanOrEqual(
                budget.instruments.htmlGzip,
            );
        }
        expect(await html("/sitemap.xml")).toContain("/tr/rehber/kgup/");
        const liveCalcStrip = extractCalculatorsSection(
            await html("/tr/rehber/"),
        );
        expect(liveCalcStrip).toContain("/tr/hesapla/kupst/");
        expect(liveCalcStrip).toContain("/tr/rehber/enerji-dengesizligi/");
    });
});

test("an old calculator article leaves no empty box without scripts", async ({
    browser,
}) => {
    const root = makeTempReleaseRoot({
        "kupst-nedir": `---
title: "KÜPST hesaplama"
description: "Güneş santralinin teslim saati için uygulanacak piyasa adımları."
market: TR
language: tr
published: "2026-12-26"
updated: "2026-12-26"
checked: "2026-12-26"
sources: [consolidatedDuy]
---

Üretim planını bildirin.

## Saatinizi hesaplayın {% #hesapla role="exercise" %}

{% calc kind="kupst" title="Saatinizi hesaplayın" plant="licensed" plan=10 actual=8 ptf=600 smf=400 /%}
`,
    });
    await withLiveServer(root, async (origin) => {
        const context = await browser.newContext({ javaScriptEnabled: false });
        const page = await context.newPage();
        await page.goto(origin + "/tr/hesapla/kupst/");
        await expect(page.locator("#gunluk-hesap")).toHaveCSS(
            "display",
            "none",
        );
        await context.close();
    });
});

test("a content rollback cannot change a rate or hide a damaged register", async () => {
    const root = makeTempReleaseRoot();
    const file = path.join(root, "rates", "TR.json");
    const raw = readFileSync(
        path.join(process.env.PYRACAST_MARKET_RULES_DIR!, "TR.json"),
        "utf8",
    );
    mkdirSync(path.dirname(file));
    writeFileSync(file, raw);
    const v1 = path.join(root, "releases", "v1", "bundle.json");
    const old = JSON.parse(readFileSync(v1, "utf8"));
    old.ruleData.rules["imbalance.k.deficit"] = [{ value: 0.99 }];
    writeFileSync(v1, JSON.stringify(old));
    await withLiveServer(root, async (origin) => {
        const rates = () => fetch(origin + "/market-rules.json");
        const guide = async () =>
            (await fetch(origin + "/tr/rehber/enerji-dengesizligi/")).text();
        expect(await (await rates()).json()).toEqual(JSON.parse(raw));
        expect(await guide()).toContain("1.884");
        const changed = JSON.parse(raw);
        changed.decisions.push({
            ...changed.decisions[0],
            firstDay: "2026-12-01",
            values: { "imbalance.k.deficit": ["0.07", "ratio"] },
        });
        writeFileSync(file, JSON.stringify(changed));
        expect((await rates()).status).toBe(503);
        expect(await guide()).toContain("Bu dönemin oranı henüz açıklanmadı.");
        changed.checksum = createHash("sha256")
            .update(JSON.stringify(changed.decisions))
            .digest("hex");
        writeFileSync(file, JSON.stringify(changed));
        expect(await guide()).toContain("1.948");
        writeFileSync(v1, JSON.stringify({ ...old, version: "legacy" }));
        expect(await guide()).toContain("1.948");
        changed.decisions.push({
            ...changed.decisions[0],
            firstDay: "2028-01-01",
            values: { "balancing.quarterHour": [null, "minutes"] },
        });
        changed.checksum = createHash("sha256")
            .update(JSON.stringify(changed.decisions))
            .digest("hex");
        writeFileSync(file, JSON.stringify(changed));
        const postponed = await guide();
        expect(postponed).toContain("1.948");
        expect(postponed).not.toContain("Bu dönemin oranı henüz açıklanmadı.");
        unlinkSync(file);
        expect((await rates()).status).toBe(503);
        const missing = await guide();
        expect(missing).not.toContain("1.948");
        expect(missing).toContain("Bu dönemin oranı henüz açıklanmadı.");
        expect((await fetch(origin + "/tr/rehber/feed.xml")).status).toBe(503);
        writeFileSync(file, raw);
        expect(await guide()).toContain("1.884");
    });
});

const turkishMethodGuide = `---
title: "Güneş üretim tahminini nasıl ölçüyoruz?"
heading: "Tahmin doğruluğunu"
headingAccent: "nasıl ölçüyoruz?"
description: "Yayımlanan sabah kesim puanı, otomatik Karşılaştırma seçimi ve sonradan hesaplanan günler."
market: TR
language: tr
published: "2026-12-24"
updated: "2026-12-26"
checked: "2026-12-26"
sources:
  - deviationDecision
topic:
  id: "tahmin-dogrulugu"
  title: "Tahmin doğruluğu ve yöntem"
questions:
  - question: "Güneş üretim tahminini nasıl ölçüyoruz?"
    type: "Yöntem"
---

Yayımlanan ve satış doğruluğunda her teslim günü için sabah kesim saatinde sabitlenen tek tahmini puanlarız.

## Yayımlanan puan ve Karşılaştırma {% #gecmis-gunler %}

Aynı sabahtan birden fazla uygun tahmin varsa ekran toplam mutlak hatası en düşük olanı seçebilir.

{% source doc="deviationDecision" article="madde 2" /%}
`;

test("English methodology and Turkish guide pair reciprocally when served and degrade cleanly when absent, withdrawn (410), or cold (503)", async ({
    browser,
}) => {
    const trMethodPath = "/tr/rehber/gecmis-gunleri-nasil-hesapliyoruz/";
    const enMethodPath = "/how-we-measure-forecasts/";
    const root = makeTempReleaseRoot({
        "kupst-nedir": readFileSync(
            path.join(repoContentDir, "TR/tr/kupst-nedir.md"),
            "utf8",
        ).replace(
            "[1 Ocak 2027'deki diğer değişiklikler](/tr/rehber/ges-2027-degisiklikleri/)",
            "",
        ),
        "gecmis-gunleri-nasil-hesapliyoruz": turkishMethodGuide,
    });

    await withLiveServer(root, async (origin) => {
        // 1. Slash and legacy KÜPST 308 redirects keep query intact.
        const slashRes = await fetch(
            `${origin}/tr/rehber/gecmis-gunleri-nasil-hesapliyoruz?from=test`,
            { redirect: "manual" },
        );
        expect(slashRes.status).toBe(308);
        expect(slashRes.headers.get("location")).toBe(
            `${trMethodPath}?from=test`,
        );
        const legacyRes = await fetch(
            `${origin}/tr/rehber/kupst-nedir/?from=legacy`,
            { redirect: "manual" },
        );
        expect(legacyRes.status).toBe(308);
        expect(legacyRes.headers.get("location")).toBe(
            "/tr/hesapla/kupst/?from=legacy",
        );

        // 2. Proxy 307 redirects switch the explicit pair in both directions.
        const enToTr = await fetch(
            `${origin}${enMethodPath}?language=tr&from=pair`,
            { redirect: "manual" },
        );
        expect(enToTr.status).toBe(307);
        expect(enToTr.headers.get("location")).toBe(
            `${trMethodPath}?from=pair`,
        );
        const trToEn = await fetch(
            `${origin}${trMethodPath}?language=en&from=pair`,
            { redirect: "manual" },
        );
        expect(trToEn.status).toBe(307);
        expect(trToEn.headers.get("location")).toBe(
            `${enMethodPath}?from=pair`,
        );

        // 3. Reciprocal hreflang, self-canonicals, sitemap alternates, nav/footer/comparison links,
        // and JS-off desktop/mobile switching in both directions.
        const sitemapXml = await (await fetch(`${origin}/sitemap.xml`)).text();
        expect(sitemapXml).toContain(
            `<loc>https://pyracast.app${trMethodPath}</loc>`,
        );
        expect(sitemapXml).toContain(
            `href="https://pyracast.app${trMethodPath}"`,
        );

        for (const viewport of [
            { width: 1440, height: 900 },
            { width: 390, height: 844 },
        ]) {
            const context = await browser.newContext({
                javaScriptEnabled: false,
                viewport,
            });
            try {
                const page = await context.newPage();
                await page.goto(`${origin}/tr/`);
                if (viewport.width === 390) {
                    await page.locator("header details summary").click();
                }
                await expect(
                    page
                        .locator("header")
                        .getByRole("link", {
                            name: "Nasıl ölçüyoruz",
                            exact: true,
                        })
                        .first(),
                ).toHaveAttribute("href", trMethodPath);
                await expect(
                    page.locator("footer").getByRole("link", {
                        name: "Nasıl ölçüyoruz",
                        exact: true,
                    }),
                ).toHaveAttribute("href", trMethodPath);
                await expect(
                    page.locator("#comparison").getByRole("link", {
                        name: "Nasıl ölçüyoruz",
                        exact: true,
                    }),
                ).toHaveAttribute("href", trMethodPath);

                // EN -> TR paired switch without script
                await page.goto(`${origin}${enMethodPath}`);
                await expect(
                    page.locator('link[rel="canonical"]'),
                ).toHaveAttribute(
                    "href",
                    `https://pyracast.app${enMethodPath}`,
                );
                await expect(
                    page.locator('link[rel="alternate"][hreflang="tr"]'),
                ).toHaveAttribute(
                    "href",
                    `https://pyracast.app${trMethodPath}`,
                );
                await expect(
                    page.locator('link[rel="alternate"][hreflang="en"]'),
                ).toHaveAttribute(
                    "href",
                    `https://pyracast.app${enMethodPath}`,
                );
                if (viewport.width === 390) {
                    await page.locator("header details summary").click();
                }
                const toTr = page.locator('header a[hreflang="tr"]:visible');
                await expect(toTr).toHaveText("Türkçe");
                await expect(toTr).toHaveAttribute(
                    "href",
                    `${enMethodPath}?language=tr`,
                );
                await toTr.click();
                await expect(page).toHaveURL(`${origin}${trMethodPath}`);
                await expect(page.locator("html")).toHaveAttribute(
                    "lang",
                    "tr",
                );

                // TR -> EN paired switch without script
                await expect(
                    page.locator('link[rel="canonical"]'),
                ).toHaveAttribute(
                    "href",
                    `https://pyracast.app${trMethodPath}`,
                );
                await expect(
                    page.locator('link[rel="alternate"][hreflang="en"]'),
                ).toHaveAttribute(
                    "href",
                    `https://pyracast.app${enMethodPath}`,
                );
                await expect(
                    page.locator('link[rel="alternate"][hreflang="tr"]'),
                ).toHaveAttribute(
                    "href",
                    `https://pyracast.app${trMethodPath}`,
                );
                if (viewport.width === 390) {
                    await page.locator("header details summary").click();
                }
                const toEn = page.locator('header a[hreflang="en"]:visible');
                await expect(toEn).toHaveText("English");
                await expect(toEn).toHaveAttribute(
                    "href",
                    `${enMethodPath}?language=en`,
                );
                await toEn.click();
                await expect(page).toHaveURL(`${origin}${enMethodPath}`);
                await expect(page.locator("html")).toHaveAttribute(
                    "lang",
                    "en",
                );
            } finally {
                await context.close();
            }
        }

        // Open a tab on EN methodology while v1 is still live, before withdrawing v2.
        const staleWithdrawCtx = await browser.newContext({
            javaScriptEnabled: false,
            viewport: { width: 1440, height: 900 },
        });
        const staleWithdrawPage = await staleWithdrawCtx.newPage();
        await staleWithdrawPage.goto(`${origin}${enMethodPath}`);
        const staleWithdrawLink = staleWithdrawPage.locator(
            'header a[hreflang="tr"]:visible',
        );
        await expect(staleWithdrawLink).toHaveAttribute(
            "href",
            `${enMethodPath}?language=tr`,
        );

        // 4. Withdraw the Turkish guide -> 410 Gone, nav/footer links vanish, EN falls back to /tr/.
        const v2 = path.join(root, "releases", "v2");
        cpSync(path.join(root, "releases", "v1"), v2, { recursive: true });
        unlinkSync(path.join(v2, "TR/tr/gecmis-gunleri-nasil-hesapliyoruz.md"));
        writeFileSync(
            path.join(v2, "withdrawn.json"),
            JSON.stringify({ slugs: ["gecmis-gunleri-nasil-hesapliyoruz"] }),
        );
        expect(writeContentBundle(v2, checkDay).issues).toEqual([]);
        const pointer = path.join(root, "current");
        unlinkSync(pointer);
        symlinkSync("releases/v2", pointer);

        // Stale already-open EN tab clicks its language link after withdrawal -> lands on /tr/ with cookie.
        try {
            await staleWithdrawLink.click();
            await expect(staleWithdrawPage).toHaveURL(`${origin}/tr/`);
            await expect(staleWithdrawPage.locator("html")).toHaveAttribute(
                "lang",
                "tr",
            );
            const cookies = await staleWithdrawCtx.cookies(origin);
            expect(
                cookies.find((c) => c.name === "pyracast_language")?.value,
            ).toBe("tr");
        } finally {
            await staleWithdrawCtx.close();
        }

        const gone = await fetch(`${origin}${trMethodPath}`);
        expect(gone.status).toBe(410);
        expect(gone.headers.get("x-robots-tag")).toBe("noindex, nofollow");

        // Spoofed internal version header cannot bypass proxy withdrawal check.
        const spoofedGone = await fetch(`${origin}${trMethodPath}`, {
            headers: { [contentVersionHeader]: "v1" },
        });
        expect(spoofedGone.status).toBe(410);

        const trHomeAfterWithdraw = await (await fetch(`${origin}/tr/`)).text();
        expect(trHomeAfterWithdraw).not.toContain("Nasıl ölçüyoruz");
        expect(trHomeAfterWithdraw).not.toContain(trMethodPath);

        const enMethodAfterWithdraw = await (
            await fetch(`${origin}${enMethodPath}`)
        ).text();
        expect(enMethodAfterWithdraw).not.toContain(
            `hrefLang="tr" href="https://pyracast.app${trMethodPath}"`,
        );
        expect(enMethodAfterWithdraw).not.toContain(trMethodPath);
        expect(enMethodAfterWithdraw).toContain("Türkçe ana sayfa");

        const fallbackRedirect = await fetch(
            `${origin}${enMethodPath}?language=tr`,
            { redirect: "manual" },
        );
        expect(fallbackRedirect.status).toBe(307);
        expect(fallbackRedirect.headers.get("location")).toBe("/tr/");

        // 4b. Drop the Turkish guide without withdrawal -> stale open tab still falls back to /tr/ with cookie,
        // direct request returns full SSR Turkish 404 (not empty __next_error__), even with spoofed version header.
        unlinkSync(pointer);
        symlinkSync("releases/v1", pointer);
        const staleDropCtx = await browser.newContext({
            javaScriptEnabled: false,
            viewport: { width: 1440, height: 900 },
        });
        const staleDropPage = await staleDropCtx.newPage();
        await staleDropPage.goto(`${origin}${enMethodPath}`);
        const staleDropLink = staleDropPage.locator(
            'header a[hreflang="tr"]:visible',
        );

        const v3 = path.join(root, "releases", "v3");
        cpSync(path.join(root, "releases", "v1"), v3, { recursive: true });
        unlinkSync(path.join(v3, "TR/tr/gecmis-gunleri-nasil-hesapliyoruz.md"));
        expect(writeContentBundle(v3, checkDay).issues).toEqual([]);
        unlinkSync(pointer);
        symlinkSync("releases/v3", pointer);

        try {
            await staleDropLink.click();
            await expect(staleDropPage).toHaveURL(`${origin}/tr/`);
            const cookies = await staleDropCtx.cookies(origin);
            expect(
                cookies.find((c) => c.name === "pyracast_language")?.value,
            ).toBe("tr");
        } finally {
            await staleDropCtx.close();
        }

        const droppedRes = await fetch(`${origin}${trMethodPath}`, {
            headers: { [contentVersionHeader]: "v1" },
        });
        expect(droppedRes.status).toBe(404);
        const droppedHtml = await droppedRes.text();
        expect(droppedHtml).toContain("Sayfa bulunamadı");
        expect(droppedHtml).not.toContain('id="__next_error__"');
    });

    // 5. Cold missing bundle -> 503 on guide routes, 200 on home & EN methodology with fallback.
    const coldRoot = mkdtempSync(path.join(os.tmpdir(), "pyracast-cold-"));
    await withLiveServer(coldRoot, async (origin) => {
        const guide503 = await fetch(`${origin}${trMethodPath}`);
        expect(guide503.status).toBe(503);
        expect(guide503.headers.get("retry-after")).toBe("60");
        expect(guide503.headers.get("x-robots-tag")).toBe("noindex, nofollow");

        const trHome = await fetch(`${origin}/tr/`);
        expect(trHome.status).toBe(200);
        expect(await trHome.text()).not.toContain("Nasıl ölçüyoruz");

        const enMethod = await fetch(`${origin}${enMethodPath}`);
        expect(enMethod.status).toBe(200);
        expect(await enMethod.text()).toContain("Türkçe ana sayfa");
    });
});

test("readBundleVersion keeps an in-flight release snapshot across a current symlink swap and rejects path traversal", () => {
    const trMethodPath = "/tr/rehber/gecmis-gunleri-nasil-hesapliyoruz/";
    const root = makeTempReleaseRoot({
        "kupst-nedir": readFileSync(
            path.join(repoContentDir, "TR/tr/kupst-nedir.md"),
            "utf8",
        ).replace(
            "[1 Ocak 2027'deki diğer değişiklikler](/tr/rehber/ges-2027-degisiklikleri/)",
            "",
        ),
        "gecmis-gunleri-nasil-hesapliyoruz": turkishMethodGuide,
    });
    const before = readBundle(root);
    expect(before.version).toBe("v1");
    expect(before.articles.some((a) => a.meta.path === trMethodPath)).toBe(
        true,
    );

    const v2 = path.join(root, "releases", "v2");
    cpSync(path.join(root, "releases", "v1"), v2, { recursive: true });
    unlinkSync(path.join(v2, "TR/tr/gecmis-gunleri-nasil-hesapliyoruz.md"));
    expect(writeContentBundle(v2, checkDay).issues).toEqual([]);
    const pointer = path.join(root, "current");
    unlinkSync(pointer);
    symlinkSync("releases/v2", pointer);

    const current = readBundle(root);
    expect(current.version).toBe("v2");
    expect(current.articles.some((a) => a.meta.path === trMethodPath)).toBe(
        false,
    );

    // Pinned v1 snapshot still resolves the guide across the symlink swap.
    const pinnedOnDisk = readBundleVersion("v1", root);
    expect(pinnedOnDisk.version).toBe("v1");
    expect(
        pinnedOnDisk.articles.some((a) => a.meta.path === trMethodPath),
    ).toBe(true);

    // Even if releases/v1 is pruned immediately, the in-memory recent cache keeps it alive.
    rmSync(path.join(root, "releases", "v1"), { recursive: true, force: true });
    const pinnedInMemory = readBundleVersion("v1", root);
    expect(pinnedInMemory.version).toBe("v1");
    expect(
        pinnedInMemory.articles.some((a) => a.meta.path === trMethodPath),
    ).toBe(true);

    // Invalid or traversal version values fall back safely to the live current bundle.
    for (const bad of ["../v1", "..", ".", "v1/../../etc", ""]) {
        expect(readBundleVersion(bad, root).version).toBe("v2");
    }
});

test("atomic current pointer swap keeps guide body and SiteShell navigation on the same release snapshot", async () => {
    const trMethodPath = "/tr/rehber/gecmis-gunleri-nasil-hesapliyoruz/";
    const root = makeTempReleaseRoot({
        "kupst-nedir": readFileSync(
            path.join(repoContentDir, "TR/tr/kupst-nedir.md"),
            "utf8",
        ).replace(
            "[1 Ocak 2027'deki diğer değişiklikler](/tr/rehber/ges-2027-degisiklikleri/)",
            "",
        ),
        "gecmis-gunleri-nasil-hesapliyoruz": turkishMethodGuide,
    });
    const v2 = path.join(root, "releases", "v2");
    cpSync(path.join(root, "releases", "v1"), v2, { recursive: true });
    unlinkSync(path.join(v2, "TR/tr/gecmis-gunleri-nasil-hesapliyoruz.md"));
    writeFileSync(
        path.join(v2, "withdrawn.json"),
        JSON.stringify({ slugs: ["gecmis-gunleri-nasil-hesapliyoruz"] }),
    );
    expect(writeContentBundle(v2, checkDay).issues).toEqual([]);

    const v3 = path.join(root, "releases", "v3");
    cpSync(path.join(root, "releases", "v1"), v3, { recursive: true });
    unlinkSync(path.join(v3, "TR/tr/gecmis-gunleri-nasil-hesapliyoruz.md"));
    expect(writeContentBundle(v3, checkDay).issues).toEqual([]);

    const pointer = path.join(root, "current");
    const atomicPoint = (target: string, seq: number) => {
        const staged = path.join(root, `.current.next.${seq}`);
        symlinkSync(target, staged);
        renameSync(staged, pointer);
    };

    const assertCoherent200 = (html: string) => {
        expect(html).not.toContain('id="__next_error__"');
        expect(html).toContain("Tahmin doğruluğunu");
        const headerMatch = /<header\b[\s\S]*?<\/header>/.exec(html);
        const footerMatch = /<footer\b[\s\S]*?<\/footer>/.exec(html);
        expect(headerMatch?.[0]).toContain("Nasıl ölçüyoruz");
        expect(headerMatch?.[0]).toContain(trMethodPath);
        expect(footerMatch?.[0]).toContain("Nasıl ölçüyoruz");
        expect(footerMatch?.[0]).toContain(trMethodPath);
    };

    await withLiveServer(root, async (origin) => {
        // Warm v1
        const warm = await fetch(`${origin}${trMethodPath}`);
        expect(warm.status).toBe(200);
        assertCoherent200(await warm.text());

        // Straddle atomic v1 -> v2 (withdrawn) swaps across live requests.
        let saw200 = 0;
        let saw410 = 0;
        for (let round = 0; round <= 5; round++) {
            atomicPoint("releases/v1", round * 2);
            const batch: Promise<{ status: number; body: string }>[] = [];
            for (let i = 0; i < 6; i++) {
                batch.push(
                    fetch(`${origin}${trMethodPath}`).then(async (res) => ({
                        status: res.status,
                        body: await res.text(),
                    })),
                );
            }
            // Keep every timed race and add one round with a confirmed response before the swap.
            if (round === 5) await Promise.race(batch);
            else await new Promise((r) => setTimeout(r, 2 + round * 2));
            atomicPoint("releases/v2", round * 2 + 1);
            for (let i = 0; i < 4; i++) {
                batch.push(
                    fetch(`${origin}${trMethodPath}`).then(async (res) => ({
                        status: res.status,
                        body: await res.text(),
                    })),
                );
            }
            const results = await Promise.all(batch);
            for (const res of results) {
                expect([200, 410]).toContain(res.status);
                if (res.status === 200) {
                    saw200 += 1;
                    assertCoherent200(res.body);
                } else {
                    saw410 += 1;
                }
            }
        }
        expect(saw200).toBeGreaterThan(0);
        expect(saw410).toBeGreaterThan(0);

        // Straddle atomic v1 -> v3 (dropped without withdrawal) swaps across live requests.
        let sawDrop200 = 0;
        let sawDrop404 = 0;
        for (let round = 0; round <= 3; round++) {
            atomicPoint("releases/v1", 100 + round * 2);
            const batch: Promise<{ status: number; body: string }>[] = [];
            for (let i = 0; i < 6; i++) {
                batch.push(
                    fetch(`${origin}${trMethodPath}`).then(async (res) => ({
                        status: res.status,
                        body: await res.text(),
                    })),
                );
            }
            if (round === 3) await Promise.race(batch);
            else await new Promise((r) => setTimeout(r, 2 + round * 2));
            atomicPoint("releases/v3", 100 + round * 2 + 1);
            for (let i = 0; i < 4; i++) {
                batch.push(
                    fetch(`${origin}${trMethodPath}`).then(async (res) => ({
                        status: res.status,
                        body: await res.text(),
                    })),
                );
            }
            const results = await Promise.all(batch);
            for (const res of results) {
                expect([200, 404]).toContain(res.status);
                if (res.status === 200) {
                    sawDrop200 += 1;
                    assertCoherent200(res.body);
                } else {
                    sawDrop404 += 1;
                    expect(res.body).toContain("Sayfa bulunamadı");
                    expect(res.body).not.toContain('id="__next_error__"');
                }
            }
        }
        expect(sawDrop200).toBeGreaterThan(0);
        expect(sawDrop404).toBeGreaterThan(0);
    });
});

test("market months stay readable across atomic updates but never borrow another check", async () => {
    const root = makeTempReleaseRoot();
    const rates = path.join(root, "rates");
    mkdirSync(rates);
    cpSync(
        path.join(process.env.PYRACAST_MARKET_RULES_DIR!, "TR.json"),
        path.join(rates, "TR.json"),
    );
    const month = "2026-11";
    const file = path.join(rates, "month-" + month + ".json");
    const check = path.join(rates, "month-" + month + ".check");
    const hash = (text: string) =>
        createHash("sha256").update(text).digest("hex");
    const write = (checked: string, price: string, length = 720) => {
        const payload = {
            version: 1,
            month,
            settled: false,
            rows: Array(length).fill([price, "1000", "balanced"]),
            checked,
        };
        const raw = JSON.stringify({
            ...payload,
            checksum: hash(JSON.stringify(payload)),
        });
        writeFileSync(file + ".next", raw);
        renameSync(file + ".next", file);
        return hash(raw);
    };
    await withLiveServer(root, async (origin) => {
        const url = origin + "/market-month/" + month + "/";
        const get = () => fetch(url);
        expect((await fetch(url + "?day=1")).status).toBe(404);
        expect((await fetch(origin + "/market-month/2024-12/")).status).toBe(
            404,
        );
        const missing = await get();
        expect(missing.status).toBe(503);
        const served = Date.parse(missing.headers.get("date")!);
        const now = new Date(served).toISOString();
        const stale = new Date(served - 16 * 60000).toISOString();
        const digest = write(stale, "0");
        expect((await get()).status).toBe(503);
        writeFileSync(check, JSON.stringify({ digest, checked: now }));
        const first = await get();
        expect(first.headers.get("cache-control")).toContain("no-store");
        expect((await first.json()).rows[0]).toEqual(["0", "1000", "balanced"]);
        write(stale, "1");
        expect((await get()).status).toBe(503);
        write(now, "1");
        expect((await (await get()).json()).rows[0]).toEqual([
            "1",
            "1000",
            "balanced",
        ]);
        unlinkSync(check);
        expect((await get()).status).toBe(200);
        write(now, "1", 719);
        expect((await get()).status).toBe(503);
        write(now, "1");
        writeFileSync(file, readFileSync(file, "utf8").replace('"1"', '"2"'));
        expect((await get()).status).toBe(503);

        // First-HTML SSR renders the labelled example and sliders within the HTML gzip budget
        write(now, "1000");
        for (const [route, heading, example] of [
            ["/tr/hesapla/sapma-maliyeti/", "Bir ayın sapması", "Örnek toplam"],
            ["/deviation-cost/", "A month of deviations", "Example total"],
        ] as const) {
            const page = await fetch(origin + route);
            expect(page.status).toBe(200);
            const html = await page.text();
            expect(html).toContain(heading);
            expect(html).toContain(example);
            expect(html).toContain('type="range"');
            expect(html).not.toContain("Dönem");
            expect(gzipBytes(Buffer.from(html))).toBeLessThanOrEqual(
                budget.instruments.htmlGzip,
            );
        }
    });
});

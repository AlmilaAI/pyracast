import { spawn } from "node:child_process";
import { once } from "node:events";
import {
    cpSync,
    mkdtempSync,
    readFileSync,
    rmSync,
    symlinkSync,
    writeFileSync,
} from "node:fs";
import os from "node:os";
import path from "node:path";
import { test, expect } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import {
    blindTrialPaths,
    blindTrialSamples,
    blindTrialUpdated,
} from "../src/lib/blind-trial-metadata";
import { proofRequestPath } from "../src/lib/proof-request-metadata";
import { writeContentBundle } from "../content-tools/package";
import { defaultContentRoot } from "../src/lib/content/store";
import { ingestServerSnapshot, runSnapshot } from "../testing/server-coverage";
import { coverageRun } from "./support/server";

const repoContentDir = defaultContentRoot();
const samplesRoot = path.resolve(process.cwd(), "public");
const checkDay = "2026-12-27";

const turkishMethodGuide = `---
title: "Geçmiş günleri nasıl hesaplıyoruz?"
heading: "Tahmin doğruluğunu"
headingAccent: "nasıl ölçüyoruz?"
description: "Kör deneme ve duruş ayrımı kuralları."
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

## Hesaba hangi saatler ve veriler girer? {% #saatler-ve-veriler %}

Gün ışığı saatleri sayılır.

## Duruşlar, şebeke kısıtı ve tahminin sınırları {% #duruslar-ve-sinirlar %}

Kısıtlı çeyrek tüm saati dışlar.

## Canlı kör deneme nasıl kurulur? {% #kor-deneme %}

30 takvim günü sınayın.

{% source doc="deviationDecision" article="madde 2" /%}
`;

function buildReleaseRoot(options?: {
    withTurkishGuide?: boolean;
    withdrawn?: string[];
    mutateRules?: (raw: Record<string, unknown>) => void;
    mutateBundle?: (bundle: Record<string, unknown>) => void;
    cold?: boolean;
}): string {
    const root = mkdtempSync(path.join(os.tmpdir(), "pyracast-trial-"));
    if (options?.cold) return root;
    const v1 = path.join(root, "releases", "v1");
    cpSync(repoContentDir, v1, { recursive: true });
    if (options?.withTurkishGuide) {
        writeFileSync(
            path.join(v1, "TR", "tr", "gecmis-gunleri-nasil-hesapliyoruz.md"),
            turkishMethodGuide,
        );
    }
    if (options?.withdrawn) {
        writeFileSync(
            path.join(v1, "withdrawn.json"),
            JSON.stringify({ slugs: options.withdrawn }),
        );
    }
    if (options?.mutateRules) {
        const rulesFile = path.join(v1, "rules", "TR", "rules.json");
        const raw = JSON.parse(readFileSync(rulesFile, "utf8")) as Record<
            string,
            unknown
        >;
        options.mutateRules(raw);
        writeFileSync(rulesFile, `${JSON.stringify(raw, null, 4)}\n`);
    }
    expect(writeContentBundle(v1, checkDay).bundle).not.toBeNull();
    if (options?.mutateBundle) {
        const bundleFile = path.join(v1, "bundle.json");
        const parsed = JSON.parse(readFileSync(bundleFile, "utf8")) as Record<
            string,
            unknown
        >;
        options.mutateBundle(parsed);
        writeFileSync(bundleFile, JSON.stringify(parsed));
    }
    symlinkSync("releases/v1", path.join(root, "current"));
    return root;
}

async function withProductionServer(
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
                        return (await fetch(`${origin}/identity/microsoft.svg`))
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
            if (snapshots && child.pid && origin) {
                await ingestServerSnapshot(
                    runSnapshot(snapshots, { pid: child.pid, threadId: 0 }),
                );
            }
        } finally {
            rmSync(root, { recursive: true, force: true });
        }
    }
}

test("blind trial pages serve 200 without JS at 390px and 1440px, pass a11y, switch languages, and download exact workbooks", async ({
    browser,
    page: a11yPage,
    baseURL,
}) => {
    for (const viewport of [
        { width: 390, height: 844 },
        { width: 1440, height: 900 },
    ]) {
        const context = await browser.newContext({
            baseURL,
            javaScriptEnabled: false,
            viewport,
        });
        try {
            const page = await context.newPage();
            const apiRequests: string[] = [];
            page.on("request", (req) => {
                const pathname = new URL(req.url()).pathname;
                if (pathname.startsWith("/api/")) apiRequests.push(pathname);
            });

            for (const language of ["en", "tr"] as const) {
                const routePath = blindTrialPaths[language];
                const samplePath = blindTrialSamples[language];
                const res = await page.goto(routePath);
                expect(res?.status()).toBe(200);
                expect(await page.locator("html").getAttribute("lang")).toBe(
                    language,
                );

                // Self-canonical and reciprocal hreflang alternates.
                expect(
                    await page
                        .locator('link[rel="canonical"]')
                        .getAttribute("href"),
                ).toBe(`https://pyracast.app${routePath}`);
                expect(
                    await page
                        .locator('link[rel="alternate"][hreflang="en"]')
                        .getAttribute("href"),
                ).toBe(`https://pyracast.app${blindTrialPaths.en}`);
                expect(
                    await page
                        .locator('link[rel="alternate"][hreflang="tr"]')
                        .getAttribute("href"),
                ).toBe(`https://pyracast.app${blindTrialPaths.tr}`);
                expect(
                    await page
                        .locator('link[rel="alternate"][hreflang="x-default"]')
                        .getAttribute("href"),
                ).toBe(`https://pyracast.app${blindTrialPaths.en}`);

                // Three sections present: setup, daily, result.
                await expect(page.locator("#setup")).toBeVisible();
                await expect(page.locator("#daily")).toBeVisible();
                await expect(page.locator("#result")).toBeVisible();

                // No horizontal overflow at 390px or 1440px.
                const overflow = await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth -
                        document.documentElement.clientWidth,
                );
                expect(overflow).toBeLessThanOrEqual(0);

                // Direct download link points to localized sample and serves exact bytes.
                const downloadAnchor = page.locator(
                    `a[download][href="${samplePath}"]`,
                );
                await expect(downloadAnchor).toBeVisible();
                const downloadRes = await context.request.get(samplePath);
                expect(downloadRes.status()).toBe(200);
                const bytes = await downloadRes.body();
                const diskBytes = readFileSync(
                    path.join(samplesRoot, samplePath.slice(1)),
                );
                expect(bytes.equals(diskBytes)).toBe(true);
                expect(bytes.subarray(0, 4).toString("binary")).toBe(
                    "PK\x03\x04",
                );

                // Reciprocal language switch works with JS off.
                const other = language === "en" ? "tr" : "en";
                if (viewport.width === 390) {
                    await page.locator("header details summary").click();
                    await page
                        .locator(
                            `header details a[href="${blindTrialPaths[other]}"]`,
                        )
                        .click();
                } else {
                    await page
                        .locator(
                            `header a[href="${blindTrialPaths[other]}"]:visible`,
                        )
                        .first()
                        .click();
                }
                expect(new URL(page.url()).pathname).toBe(
                    blindTrialPaths[other],
                );
                expect(await page.locator("html").getAttribute("lang")).toBe(
                    other,
                );

                // Existing signup CTA remains reachable from the shell.
                await expect(
                    page.locator(
                        `header a[href="/app/?signup=1&language=${other}"]:visible`,
                    ),
                ).toHaveCount(1);
            }
            expect(apiRequests).toEqual([]);
        } finally {
            await context.close();
        }
    }

    // Accessibility check with JS enabled on both routes using the clocked page fixture.
    await a11yPage.setViewportSize({ width: 1440, height: 900 });
    for (const language of ["en", "tr"] as const) {
        await a11yPage.goto(blindTrialPaths[language]);
        expect(await accessibilityViolations(a11yPage)).toEqual([]);
    }
});

test("blind trial pages reflect live served rules, different dated deadlines, and degrade cleanly on absent, withdrawn, or cold content", async ({
    browser,
}) => {
    // 1. Served Turkish guide + modified dated deadlines (13:30 offers, 16:30 plan).
    const liveRoot = buildReleaseRoot({
        withTurkishGuide: true,
        mutateRules: (raw) => {
            const rules = raw.rules as Record<
                string,
                Array<Record<string, unknown>>
            >;
            rules["market.dayAheadOfferClose"]![0]!.value = 810; // 13:30
            rules["plan.firstNotice"]![0]!.value = 990; // 16:30
        },
    });
    await withProductionServer(liveRoot, async (origin) => {
        const context = await browser.newContext({ javaScriptEnabled: false });
        try {
            const page = await context.newPage();
            await page.goto(`${origin}${blindTrialPaths.en}`);
            await expect(page.locator('[data-gate="offers"]')).toHaveText(
                "D−1 13:30",
            );
            await expect(page.locator('[data-gate="plan"]')).toHaveText(
                "D−1 16:30",
            );
            await expect(
                page.locator(
                    'a[href="/tr/rehber/gecmis-gunleri-nasil-hesapliyoruz/#kor-deneme"]',
                ),
            ).toContainText("in Turkish");

            await page.goto(`${origin}${blindTrialPaths.tr}`);
            await expect(page.locator('[data-gate="offers"]')).toHaveText(
                "D−1 13:30",
            );
            await expect(page.locator('[data-gate="plan"]')).toHaveText(
                "D−1 16:30",
            );
            await expect(
                page.locator(
                    'a[href="/tr/rehber/gecmis-gunleri-nasil-hesapliyoruz/#kor-deneme"]',
                ),
            ).toBeVisible();
        } finally {
            await context.close();
        }
    });

    // 2. Withdrawn Turkish guide + non-clockMinutes unit on offers -> labelled English fallback & source-only offers gate.
    const withdrawnRoot = buildReleaseRoot({
        withdrawn: ["gecmis-gunleri-nasil-hesapliyoruz"],
        mutateBundle: (bundle) => {
            const ruleData = bundle.ruleData as {
                rules: Record<string, Array<Record<string, unknown>>>;
            };
            ruleData.rules["market.dayAheadOfferClose"]![0]!.unit = "hours";
        },
    });
    await withProductionServer(withdrawnRoot, async (origin) => {
        const context = await browser.newContext({ javaScriptEnabled: false });
        try {
            const page = await context.newPage();
            for (const language of ["en", "tr"] as const) {
                const res = await page.goto(
                    `${origin}${blindTrialPaths[language]}`,
                );
                expect(res?.status()).toBe(200);
                await expect(
                    page.locator('[data-gate="offers-unavailable"]'),
                ).toBeVisible();
                await expect(page.locator('[data-gate="plan"]')).toBeVisible();
                await expect(
                    page.locator(
                        'a[href*="/tr/rehber/gecmis-gunleri-nasil-hesapliyoruz/"]',
                    ),
                ).toHaveCount(0);
                const fallback = page.locator(
                    'main a[href="/how-we-measure-forecasts/"]',
                );
                await expect(fallback).toBeVisible();
                if (language === "tr") {
                    await expect(fallback).toContainText("İngilizce");
                }
            }
        } finally {
            await context.close();
        }
    });

    // 3. Cold / missing bundle -> both routes stay 200, show rule names & EPİAŞ links without hardcoded times, downloads still work.
    const coldRoot = buildReleaseRoot({ cold: true });
    await withProductionServer(coldRoot, async (origin) => {
        for (const language of ["en", "tr"] as const) {
            const res = await fetch(`${origin}${blindTrialPaths[language]}`);
            expect(res.status).toBe(200);
            const html = await res.text();
            expect(html).toContain('data-gate="offers-unavailable"');
            expect(html).toContain('data-gate="plan-unavailable"');
            expect(html).toContain(
                "https://www.epias.com.tr/gun-oncesi-piyasasi/surecler/",
            );
            expect(html).toContain("https://www.epias.com.tr/dgp-sureci/");
            expect(html).not.toContain("D−1 12:30");
            expect(html).not.toContain("D−1 15:30");
            const dl = await fetch(`${origin}${blindTrialSamples[language]}`);
            expect(dl.status).toBe(200);
        }
    });
});

test("promoted blind trial routes are indexable, listed once in sitemap, and reachable from all four home and contact entry links without JS", async ({
    browser,
    request,
    baseURL,
}) => {
    // 1. Indexability, slash normalization, and reciprocal ?language= redirects on both routes.
    for (const language of ["en", "tr"] as const) {
        const routePath = blindTrialPaths[language];
        const other = language === "en" ? "tr" : "en";
        const res = await request.get(routePath);
        expect(res.status(), routePath).toBe(200);
        expect(res.headers()["x-robots-tag"], routePath).toBeUndefined();
        const html = await res.text();
        expect(html).not.toMatch(/name="robots"[^>]*noindex/i);

        const noSlash = await request.get(routePath.slice(0, -1), {
            maxRedirects: 0,
        });
        expect(noSlash.status(), routePath).toBe(308);
        expect(new URL(noSlash.headers().location!, "http://x").pathname).toBe(
            routePath,
        );

        const switched = await request.get(`${routePath}?language=${other}`, {
            maxRedirects: 0,
        });
        expect(switched.status(), `${routePath}?language=${other}`).toBe(307);
        expect(new URL(switched.headers().location!, "http://x").pathname).toBe(
            blindTrialPaths[other],
        );
    }

    // 2. Sitemap lists each canonical exactly once with reciprocal hreflang alternates.
    const sitemapRes = await request.get("/sitemap.xml");
    expect(sitemapRes.status()).toBe(200);
    const xml = await sitemapRes.text();
    for (const language of ["en", "tr"] as const) {
        const canonical = `https://pyracast.app${blindTrialPaths[language]}`;
        const matches = [...xml.matchAll(/<url>([\s\S]*?)<\/url>/g)].filter(
            ([, block]) => block!.includes(`<loc>${canonical}</loc>`),
        );
        expect(matches, canonical).toHaveLength(1);
        const block = matches[0]![1]!;
        expect(block).toContain(`<lastmod>${blindTrialUpdated}</lastmod>`);
        expect(block).toContain(
            `hreflang="en" href="https://pyracast.app${blindTrialPaths.en}"`,
        );
        expect(block).toContain(
            `hreflang="tr" href="https://pyracast.app${blindTrialPaths.tr}"`,
        );
        expect(block).toContain(
            `hreflang="x-default" href="https://pyracast.app${blindTrialPaths.en}"`,
        );
    }

    // 3. Follow all four entry links (home + contact in EN & TR) with JS off and download each locale.
    const entries = [
        { from: "/", language: "en" as const },
        { from: "/tr/", language: "tr" as const },
        { from: "/contact/", language: "en" as const },
        { from: "/tr/iletisim/", language: "tr" as const },
    ];
    for (const viewport of [
        { width: 390, height: 844 },
        { width: 1440, height: 900 },
    ]) {
        const context = await browser.newContext({
            baseURL,
            javaScriptEnabled: false,
            viewport,
        });
        try {
            const page = await context.newPage();
            for (const { from, language } of entries) {
                const target = blindTrialPaths[language];
                const sample = blindTrialSamples[language];
                await page.goto(from);
                await expect(
                    page.locator(
                        `main a[href="${proofRequestPath(language)}"]`,
                    ),
                    `${from} keeps proof link`,
                ).toBeVisible();
                if (from === "/" || from === "/tr/") {
                    await expect(
                        page.locator(
                            `header a[href="/app/?signup=1&language=${language}"]:visible`,
                        ),
                        `${from} keeps signup CTA`,
                    ).toHaveCount(1);
                }
                const entryLink = page.locator(`main a[href="${target}"]`);
                await expect(entryLink, `${from} -> ${target}`).toHaveCount(1);
                await entryLink.click();
                expect(new URL(page.url()).pathname).toBe(target);
                await expect(
                    page.locator(`a[download][href="${sample}"]`),
                ).toBeVisible();
                const dl = await context.request.get(sample);
                expect(dl.status()).toBe(200);
                const diskBytes = readFileSync(
                    path.join(samplesRoot, sample.slice(1)),
                );
                expect((await dl.body()).equals(diskBytes)).toBe(true);
            }
        } finally {
            await context.close();
        }
    }
});

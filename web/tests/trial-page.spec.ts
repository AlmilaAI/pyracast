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
    trialOtherLanguage,
    trialPaths,
    trialPreviews,
    trialSamples,
    trialUpdated,
} from "../src/lib/trial-metadata";
import {
    methodologyPath,
    turkishMethodologyPath,
} from "../src/lib/methodology-metadata";
import { proofRequestPath } from "../src/lib/proof-request-metadata";
import { publicPath } from "../src/lib/public-metadata";
import { signUpPath } from "../src/lib/sign-up-path";
import { writeContentBundle } from "../content-tools/package";
import { defaultContentRoot } from "../src/lib/content/store";
import { ingestServerSnapshot, runSnapshot } from "../testing/server-coverage";
import { coverageRun } from "./support/server";

const repoContentDir = defaultContentRoot();
const publicRoot = path.resolve(process.cwd(), "public");
const checkDay = "2026-12-27";

const turkishMethodGuide = `---
title: "Geçmiş günleri nasıl hesaplıyoruz?"
heading: "Tahmin doğruluğunu"
headingAccent: "nasıl ölçüyoruz?"
description: "Tahmin doğruluğu ölçüm rehberi."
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

{% source doc="deviationDecision" article="madde 2" /%}
`;

function buildReleaseRoot(options?: {
    withTurkishGuide?: boolean;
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
    expect(writeContentBundle(v1, checkDay).bundle).not.toBeNull();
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
            cwd: process.cwd(),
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
        child.kill("SIGTERM");
        await exited;
        if (snapshots && child.pid && origin) {
            await ingestServerSnapshot(
                runSnapshot(snapshots, { pid: child.pid, threadId: 0 }),
            );
        }
    }
}

function countWords(text: string): number {
    return text
        .trim()
        .split(/\s+/)
        .filter((token) => /\p{L}|\p{N}/u.test(token)).length;
}

test.describe("30-day trial comparison pages", () => {
    for (const language of ["tr", "en"] as const) {
        test(`${language} page works without JS at 390 and 1440 with indexable SEO, download and image`, async ({
            browser,
            page: a11yPage,
            baseURL,
        }) => {
            const routePath = trialPaths[language];
            const other = trialOtherLanguage(language);
            const samplePath = trialSamples[language];
            const preview = trialPreviews[language];

            for (const viewport of [
                { width: 390, height: 844 },
                { width: 1440, height: 900 },
            ]) {
                const context = await browser.newContext({
                    baseURL,
                    javaScriptEnabled: false,
                    viewport,
                });
                const page = await context.newPage();
                const response = await page.goto(routePath);
                expect(response?.status()).toBe(200);
                expect(response?.headers()["x-robots-tag"]).toBeUndefined();

                await expect(
                    page.locator('meta[name="robots"]'),
                ).toHaveAttribute("content", /index,\s*follow/);
                await expect(
                    page.locator('link[rel="canonical"]'),
                ).toHaveAttribute("href", `https://pyracast.app${routePath}`);
                await expect(
                    page.locator('link[rel="alternate"][hreflang="en"]'),
                ).toHaveAttribute(
                    "href",
                    `https://pyracast.app${trialPaths.en}`,
                );
                await expect(
                    page.locator('link[rel="alternate"][hreflang="tr"]'),
                ).toHaveAttribute(
                    "href",
                    `https://pyracast.app${trialPaths.tr}`,
                );
                await expect(
                    page.locator('link[rel="alternate"][hreflang="x-default"]'),
                ).toHaveAttribute(
                    "href",
                    `https://pyracast.app${trialPaths.en}`,
                );

                // Word ceiling: running content under 70 words, no old protocol/blind wording.
                const mainText = await page.locator("main").innerText();
                const backText = await page
                    .locator(`main a[href="${publicPath(language, "home")}"]`)
                    .innerText();
                const runningText = mainText
                    .replace(backText, "")
                    .replace(/\bPyracast\b/, "");
                expect(countWords(runningText)).toBeLessThanOrEqual(70);
                expect(mainText).not.toMatch(
                    /kör|blind|dondurma|09:00|12:30|15:30/i,
                );

                const downloadLink = page.locator(
                    `main a[href="${samplePath}"]`,
                );
                await expect(downloadLink).toBeVisible();
                await expect(downloadLink).toHaveAttribute("download", "");

                const signUpLink = page.locator(
                    `main ol a[href="${signUpPath(language)}"]`,
                );
                await expect(signUpLink).toBeVisible();

                const img = page.locator(
                    `main figure img[src="${preview.src}"]`,
                );
                await expect(img).toBeVisible();
                await expect(img).toHaveAttribute(
                    "width",
                    String(preview.width),
                );
                await expect(img).toHaveAttribute(
                    "height",
                    String(preview.height),
                );
                const loaded = await img.evaluate(
                    (
                        el: HTMLImageElement,
                        expected: { width: number; height: number },
                    ) =>
                        el.complete &&
                        el.naturalWidth === expected.width &&
                        el.naturalHeight === expected.height,
                    { width: preview.width, height: preview.height },
                );
                expect(loaded).toBe(true);

                const noOverflow = await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth <=
                        window.innerWidth,
                );
                expect(noOverflow).toBe(true);

                // Reciprocal language switch carries ?language=<other> to persist the cookie.
                const expectedLangHref = `${trialPaths[other]}?language=${other}`;
                const langHref =
                    viewport.width < 900
                        ? await page
                              .locator(
                                  `header details a[href="${expectedLangHref}"]`,
                              )
                              .getAttribute("href")
                        : await page
                              .locator(
                                  `header a[href="${expectedLangHref}"]:visible`,
                              )
                              .getAttribute("href");
                expect(langHref).toBe(expectedLangHref);

                await context.close();
            }

            // Accessibility check with JS enabled via the standard page fixture.
            await a11yPage.goto(routePath);
            expect(await accessibilityViolations(a11yPage)).toEqual([]);
        });
    }

    test("obsolete routes return 404 without redirects, downloads match files, sitemap and inbound links are wired", async ({
        request,
        page,
    }) => {
        test.slow();
        for (const obsolete of ["/blind-trial/", "/tr/kor-deneme/"]) {
            const res = await request.get(obsolete, { maxRedirects: 0 });
            expect(res.status()).toBe(404);
        }

        for (const language of ["en", "tr"] as const) {
            const res = await request.get(trialSamples[language]);
            expect(res.status()).toBe(200);
            const expectedBytes = readFileSync(
                path.join(publicRoot, trialSamples[language].slice(1)),
            );
            expect(Buffer.from(await res.body()).equals(expectedBytes)).toBe(
                true,
            );
        }

        const sitemapRes = await request.get("/sitemap.xml");
        expect(sitemapRes.status()).toBe(200);
        const xml = await sitemapRes.text();
        expect(xml).not.toContain("/blind-trial/");
        expect(xml).not.toContain("/tr/kor-deneme/");
        for (const language of ["en", "tr"] as const) {
            const loc = `<loc>https://pyracast.app${trialPaths[language]}</loc>`;
            expect(xml.split(loc).length - 1).toBe(1);
            const block = xml.slice(
                xml.indexOf(loc),
                xml.indexOf("</url>", xml.indexOf(loc)),
            );
            expect(block).toContain(`<lastmod>${trialUpdated}</lastmod>`);
        }

        // All four inbound links (home and contact in both languages) + preserved proof/signup links.
        for (const language of ["en", "tr"] as const) {
            for (const [entry, place] of [
                ["home", "footer"],
                ["contact", "main"],
            ] as const) {
                await page.goto(publicPath(language, entry));
                await expect(
                    page.locator(`${place} a[href="${trialPaths[language]}"]`),
                ).toBeVisible();
                await expect(
                    page.locator(
                        `main a[href="${proofRequestPath(language)}"]`,
                    ),
                ).toBeVisible();
            }
        }
    });

    test("switching language on trial pages persists the cookie across home navigation without JS", async ({
        browser,
        baseURL,
    }) => {
        // Turkish browser switches to English on /tr/30-gun-deneme/ and stays in English on /.
        const trCtx = await browser.newContext({
            baseURL,
            javaScriptEnabled: false,
            locale: "tr-TR",
            extraHTTPHeaders: { "Accept-Language": "tr-TR,tr;q=0.9" },
            viewport: { width: 1440, height: 900 },
        });
        const trPage = await trCtx.newPage();
        await trPage.goto(trialPaths.tr);
        await trPage
            .locator(`header a[href="${trialPaths.en}?language=en"]:visible`)
            .click();
        await expect(trPage).toHaveURL(new RegExp(`${trialPaths.en}$`));
        await trPage
            .locator(`main a[href="${publicPath("en", "home")}"]`)
            .click();
        await expect(trPage).toHaveURL(/\/$/);
        await expect(trPage.locator("html")).toHaveAttribute("lang", "en");
        await trCtx.close();

        // English browser switches to Turkish on /30-day-trial/ and stays in Turkish on /.
        const enCtx = await browser.newContext({
            baseURL,
            javaScriptEnabled: false,
            locale: "en-US",
            extraHTTPHeaders: { "Accept-Language": "en-US,en;q=0.9" },
            viewport: { width: 1440, height: 900 },
        });
        const enPage = await enCtx.newPage();
        await enPage.goto(trialPaths.en);
        await enPage
            .locator(`header a[href="${trialPaths.tr}?language=tr"]:visible`)
            .click();
        await expect(enPage).toHaveURL(new RegExp(`${trialPaths.tr}$`));
        await enPage.goto(publicPath("en", "home"));
        await expect(enPage).toHaveURL(/\/tr\/$/);
        await expect(enPage.locator("html")).toHaveAttribute("lang", "tr");
        await enCtx.close();
    });

    test("Turkish measurement link uses served Turkish guide when present and labelled English fallback when absent", async ({
        browser,
    }) => {
        const withGuide = buildReleaseRoot({ withTurkishGuide: true });
        try {
            await withProductionServer(withGuide, async (origin) => {
                const ctx = await browser.newContext({
                    javaScriptEnabled: false,
                });
                const page = await ctx.newPage();
                await page.goto(`${origin}${trialPaths.tr}`);
                const link = page.locator(
                    `main a[href="${turkishMethodologyPath}"]`,
                );
                await expect(link).toBeVisible();
                await expect(link).toHaveText("Nasıl ölçüyoruz?");
                await expect(
                    page.locator('a[href*="#kor-deneme"]'),
                ).toHaveCount(0);
                await ctx.close();
            });
        } finally {
            rmSync(withGuide, { recursive: true, force: true });
        }

        const coldRoot = buildReleaseRoot({ cold: true });
        try {
            await withProductionServer(coldRoot, async (origin) => {
                const ctx = await browser.newContext({
                    javaScriptEnabled: false,
                });
                const page = await ctx.newPage();
                await page.goto(`${origin}${trialPaths.tr}`);
                const link = page.locator(`main a[href="${methodologyPath}"]`);
                await expect(link).toBeVisible();
                await expect(link).toHaveText("Nasıl ölçüyoruz? (İngilizce)");
                await ctx.close();
            });
        } finally {
            rmSync(coldRoot, { recursive: true, force: true });
        }
    });
});

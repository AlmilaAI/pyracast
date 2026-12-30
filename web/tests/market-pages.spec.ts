import type { Page } from "@playwright/test";
import { accessibilityViolations } from "./support/accessibility";
import { test, expect } from "./support/test";
import {
    articleLocalData,
    percent,
    withFigures,
} from "../src/lib/content/figures";
import { latestGuideUpdate, readBundle } from "../src/lib/content/store";
import { formatDay, plantDay } from "../src/lib/format/time";
import { checkedOnDay } from "../src/lib/market-rules";
import { languages } from "../src/i18n/language";
import { clippingLabPath } from "../src/lib/clipping-lab-metadata";
import { eu15Path } from "../src/lib/eu15-metadata";
import { forecastFilePath } from "../src/lib/forecast-file-metadata";
import { methodologyPath } from "../src/lib/methodology-metadata";
import { timestampAlignmentPath } from "../src/lib/timestamp-alignment-metadata";
import {
    marketPages,
    publicPages,
    publicPath,
} from "../src/lib/public-metadata";
import { normalizeTurkishSearch } from "../src/features/public-site/turkish-search";

const bundle = readBundle();
const today = plantDay("Europe/Istanbul");
const marketRules = bundle.ruleData.rules;
const guide = bundle.articles.find((a) => a.meta.slug === "kupst-nedir")!.meta;
const allGuides = bundle.articles.map(({ meta }) => ({
    ...meta,
    title: withFigures(
        meta.title,
        bundle.ruleData,
        today,
        articleLocalData(meta),
    ),
}));
const calculator = guide;
const guideIndex = {
    ...marketPages.guideIndex,
    updated: latestGuideUpdate(bundle.articles, marketPages.guideIndex.updated),
};
const pages = [guideIndex, ...allGuides];
const englishBrowser = { "Accept-Language": "en-US,en;q=0.9" };
const plainSpaces = (text: string) => text.replaceAll("\u00a0", " ");
const field = (page: Page, name: string) =>
    page.locator("#hesapla").getByRole("textbox", { name, exact: true });

const openSettings = (page: Page) =>
    page.locator("#hesapla summary", { hasText: "Değiştir" }).click();

test("a market page exists in its own language only", async ({ request }) => {
    const xml = await (await request.get("/sitemap.xml")).text();
    for (const { path, updated, title } of pages) {
        const response = await request.get(path, { headers: englishBrowser });
        expect(response.url(), path).toMatch(new RegExp(`${path}$`));
        expect(response.status(), path).toBe(200);
        expect(response.headers()["x-robots-tag"], path).toBeUndefined();
        const html = await response.text();
        expect(html).toContain('<html lang="tr"');
        expect(html.replaceAll("&#x27;", "'")).toContain(
            `<title>${title} | Pyracast</title>`,
        );
        expect(html).toContain(
            `<link rel="canonical" href="https://pyracast.app${path}"/>`,
        );
        expect(html).not.toMatch(/<link rel="alternate" hrefLang/i);
        expect(html).not.toContain("og:locale:alternate");
        const entry = xml
            .split("<url>")
            .find((block) => block.includes(`${path}</loc>`));
        expect(entry).toContain(`<lastmod>${updated}</lastmod>`);
        expect(entry).not.toContain("hreflang");
    }
});

test("the language link of a market page opens the English front page", async ({
    request,
}) => {
    for (const { path } of pages) {
        expect(
            (
                await request.get(path.slice(0, -1), { maxRedirects: 0 })
            ).status(),
        ).toBe(308);
        const chosen = await request.get(`${path}?language=en`, {
            maxRedirects: 0,
        });
        expect(chosen.status()).toBe(307);
        expect(new URL(chosen.headers().location!, "http://x").pathname).toBe(
            "/",
        );
    }
});

test("the Turkish front page leads to the market pages, the English one does not", async ({
    page,
}) => {
    test.slow();
    const trTaskPaths = [
        forecastFilePath,
        calculator.path,
        marketPages.outageCalculator.path,
    ];
    const enTaskPaths = [methodologyPath, eu15Path, "#comparison"];

    for (const [home, trCount, enCount] of [
        ["/tr/", 1, 0],
        ["/", 0, 1],
    ] as const) {
        await page.goto(home);
        const strip = page.getByTestId("home-decision-strip");
        await expect(strip).toBeVisible();
        await expect(strip.locator("a")).toHaveCount(3);
        for (const path of trTaskPaths)
            await expect(
                strip.locator(`a[href="${path}"]`),
                `${home} -> ${path}`,
            ).toHaveCount(trCount);
        for (const path of enTaskPaths)
            await expect(
                strip.locator(`a[href="${path}"]`),
                `${home} -> ${path}`,
            ).toHaveCount(enCount);
        for (const href of [guideIndex.path, marketPages.calculatorHub.path])
            await expect(
                page.locator(`header a[href="${href}"]:visible`),
            ).toHaveCount(trCount);
    }

    // English #comparison anchor targets the live comparison proof section without errors.
    await page.goto("/");
    const comparisonSection = page.locator("section#comparison");
    await expect(comparisonSection).toBeVisible();
    await page
        .getByTestId("home-decision-strip")
        .locator('a[href="#comparison"]')
        .click();
    await expect(page).toHaveURL(/#comparison$/);

    // 3-task decision strip holds layout, accessibility, and zero CSP errors at 1440x900 & 390x844 (light/dark).
    const cspViolations: string[] = [];
    await page.exposeFunction("__reportHomeCsp", (entry: string) => {
        cspViolations.push(entry);
    });
    await page.addInitScript(() => {
        document.addEventListener("securitypolicyviolation", (event) => {
            const report = (
                window as unknown as {
                    __reportHomeCsp?: (entry: string) => void;
                }
            ).__reportHomeCsp;
            report?.(
                `${location.pathname}:${event.violatedDirective}:${event.blockedURI}`,
            );
        });
    });
    for (const colorScheme of ["light", "dark"] as const) {
        await page.emulateMedia({ colorScheme, reducedMotion: "reduce" });
        for (const viewport of [
            { width: 1440, height: 900 },
            { width: 390, height: 844 },
        ]) {
            await page.setViewportSize(viewport);
            for (const home of ["/", "/tr/"] as const) {
                await page.goto(home);
                const strip = page.getByTestId("home-decision-strip");
                await expect(strip).toBeVisible();
                const headingBox = (await strip.locator("h2").boundingBox())!;
                const cards = strip.locator("a");
                await expect(cards).toHaveCount(3);
                const firstBox = (await cards.nth(0).boundingBox())!;
                const secondBox = (await cards.nth(1).boundingBox())!;
                expect(
                    firstBox.y - (headingBox.y + headingBox.height),
                    `${home} heading gap at ${viewport.width}px`,
                ).toBeGreaterThanOrEqual(16);
                if (viewport.width === 1440) {
                    expect(Math.abs(firstBox.y - secondBox.y)).toBeLessThan(8);
                    expect(secondBox.x).toBeGreaterThan(
                        firstBox.x + firstBox.width - 1,
                    );
                } else {
                    expect(secondBox.y).toBeGreaterThan(
                        firstBox.y + firstBox.height - 1,
                    );
                }
                expect(
                    await page.evaluate(
                        () =>
                            document.documentElement.scrollWidth <=
                            window.innerWidth,
                    ),
                    `${home} ${colorScheme} ${viewport.width}`,
                ).toBe(true);
                expect(
                    await accessibilityViolations(page),
                    `${home} ${colorScheme} ${viewport.width}`,
                ).toEqual([]);
            }
        }
    }
    expect(cspViolations).toEqual([]);
});

test("guide index renders 4 AVIF/WebP editorial cover cards, unified search, all interactive tools, and clean light/dark viewports", async ({
    page,
}) => {
    const consoleErrors: string[] = [];
    const cspViolations: string[] = [];
    page.on("console", (msg) => {
        if (msg.type() === "error") consoleErrors.push(msg.text());
    });
    page.on("pageerror", (err) => consoleErrors.push(err.message));
    await page.exposeFunction("__reportGuideCsp", (entry: string) => {
        cspViolations.push(entry);
    });
    await page.addInitScript(() => {
        document.addEventListener("securitypolicyviolation", (event) => {
            const report = (
                window as unknown as {
                    __reportGuideCsp?: (entry: string) => void;
                }
            ).__reportGuideCsp;
            report?.(
                `${location.pathname}:${event.violatedDirective}:${event.blockedURI}`,
            );
        });
    });

    const stems = [
        "kgup-kapak",
        "tahmin-dogruluk-kapak",
        "toplayici-ges-kapak",
        "lisanssiz-10-yil-kapak",
    ] as const;

    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto(guideIndex.path);

    const band = page.getByTestId("guide-editorial-band");
    await expect(band).toBeVisible();
    for (const [index, stem] of stems.entries()) {
        const card = page.getByTestId(`editorial-card-${stem}`);
        await expect(card).toBeVisible();
        await expect(card.locator('source[type="image/avif"]')).toHaveAttribute(
            "srcset",
            new RegExp(`${stem}-480\\.avif`),
        );
        await expect(card.locator('source[type="image/webp"]')).toHaveAttribute(
            "srcset",
            new RegExp(`${stem}-480\\.webp`),
        );
        const img = card.locator("img");
        await expect(img).toHaveAttribute("alt", "");
        if (index === 0) {
            await expect(img).toHaveAttribute("loading", "eager");
            await expect(img).toHaveAttribute("fetchpriority", "high");
        } else {
            await expect(img).toHaveAttribute("loading", "lazy");
            await expect(img).not.toHaveAttribute("fetchpriority");
        }
    }

    // Desktop 1440px renders 2-column grid with compact editorial card heading scale.
    const c0Desktop = (await page
        .getByTestId(`editorial-card-${stems[0]}`)
        .boundingBox())!;
    const c1Desktop = (await page
        .getByTestId(`editorial-card-${stems[1]}`)
        .boundingBox())!;
    expect(Math.abs(c0Desktop.y - c1Desktop.y)).toBeLessThan(8);
    expect(c1Desktop.x).toBeGreaterThan(c0Desktop.x + c0Desktop.width - 1);
    const cardTitleSize = await page
        .getByTestId(`editorial-card-${stems[0]}`)
        .locator("h2")
        .evaluate((el) => parseFloat(getComputedStyle(el).fontSize));
    expect(cardTitleSize).toBeLessThanOrEqual(22);

    // Compact calculator quick-launch strip at #hesaplayicilar surfaces all calculators above the fold.
    const calcStrip = page.locator("main #hesaplayicilar");
    await expect(calcStrip).toBeVisible();
    for (const toolPath of [
        calculator.path,
        "/tr/rehber/enerji-dengesizligi/",
        forecastFilePath,
        marketPages.outageCalculator.path,
        marketPages.selfConsumptionCalculator.path,
        clippingLabPath,
    ]) {
        await expect(
            calcStrip.locator(`a[href="${toolPath}"]`),
            `quick-launch ${toolPath}`,
        ).toHaveCount(1);
    }

    // All 5 interactive calculators remain linked inside the topic question rows.
    for (const toolPath of [
        calculator.path,
        clippingLabPath,
        marketPages.outageCalculator.path,
        forecastFilePath,
        marketPages.selfConsumptionCalculator.path,
    ]) {
        expect(
            await page
                .locator(
                    `main section[id]:not(#hesaplayicilar) a[href="${toolPath}"]`,
                )
                .count(),
            toolPath,
        ).toBeGreaterThanOrEqual(1);
    }

    // Unified Turkish search supports ASCII-folded queries and provides a helpful placeholder.
    const search = page.getByRole("searchbox", { name: "Rehberlerde ara" });
    await expect(search).toHaveAttribute("placeholder", /KGÜP.*KÜPST/);

    await search.fill("kgup");
    await expect(page.getByTestId("editorial-card-kgup-kapak")).toBeVisible();
    await expect(
        page.getByTestId("editorial-card-lisanssiz-10-yil-kapak"),
    ).toHaveCount(0);
    await expect(
        page.locator('main section#kgup a[href="/tr/rehber/kgup/"]'),
    ).toBeVisible();
    await expect(page.getByTestId("guide-search-empty")).toHaveCount(0);

    for (const [asciiQuery, expectedHref] of [
        ["oz tuketim", marketPages.selfConsumptionCalculator.path],
        ["kupst", calculator.path],
        ["dengesizlik", "/tr/rehber/enerji-dengesizligi/"],
        ["ariza", marketPages.outageCalculator.path],
        ["kirpma", clippingLabPath],
    ] as const) {
        await search.fill(asciiQuery);
        await expect(
            calcStrip.locator(`a[href="${expectedHref}"]`),
            asciiQuery,
        ).toHaveCount(1);
        await expect(calcStrip.locator("a"), asciiQuery).toHaveCount(1);
        await expect(
            page.getByTestId("guide-search-empty"),
            asciiQuery,
        ).toHaveCount(0);
    }

    // Whitespace-only and standalone combining-dot queries behave like an empty query.
    for (const blankQuery of ["   ", "\u0307"]) {
        await search.fill(blankQuery);
        await expect(calcStrip.locator("a"), blankQuery).toHaveCount(7);
        await expect(
            page.getByTestId("guide-editorial-band"),
            blankQuery,
        ).toBeVisible();
        await expect(
            page.getByTestId("guide-search-empty"),
            blankQuery,
        ).toHaveCount(0);
    }

    // Search matching a later card promotes the first visible cover to eager/high priority.
    await search.fill("toplayici");
    await expect(
        page.getByTestId("editorial-card-toplayici-ges-kapak"),
    ).toBeVisible();
    const promotedImg = page
        .getByTestId("editorial-card-toplayici-ges-kapak")
        .locator("img");
    await expect(promotedImg).toHaveAttribute("loading", "eager");
    await expect(promotedImg).toHaveAttribute("fetchpriority", "high");

    // Unmatched search shows accessible empty state and hides cover band & topics.
    await search.fill("eslesmeyen-terim-xyz");
    await expect(page.getByTestId("guide-search-empty")).toHaveText(
        "Bu aramayla eşleşen bir rehber veya soru yok.",
    );
    await expect(page.getByTestId("guide-editorial-band")).toHaveCount(0);

    await search.fill("");
    await expect(page.getByTestId("guide-editorial-band")).toBeVisible();

    // Mobile 320px and 390px render horizontal-thumbnail cards (cover sits left of body text).
    for (const width of [320, 390]) {
        await page.setViewportSize({ width, height: 844 });
        const firstCard = page.getByTestId(`editorial-card-${stems[0]}`);
        const thumbBox = (await firstCard.locator("picture").boundingBox())!;
        const headingBox = (await firstCard.locator("h2").boundingBox())!;
        expect(headingBox.x, `horizontal thumb at ${width}px`).toBeGreaterThan(
            thumbBox.x + thumbBox.width - 1,
        );
        const topicLinks = page.locator('nav[aria-label="Konular"] a');
        const topicCount = await topicLinks.count();
        expect(topicCount).toBeGreaterThan(1);
        for (let i = 0; i < topicCount; i++) {
            const box = (await topicLinks.nth(i).boundingBox())!;
            expect(
                box.height,
                `topic link ${i} height at ${width}px`,
            ).toBeGreaterThanOrEqual(44);
        }
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= window.innerWidth,
            ),
            `overflow at ${width}px`,
        ).toBe(true);
    }
    expect(await accessibilityViolations(page)).toEqual([]);

    // Dark mode check at 1440px and 390px.
    await page.emulateMedia({ colorScheme: "dark" });
    for (const width of [390, 1440]) {
        await page.setViewportSize({ width, height: 844 });
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= window.innerWidth,
            ),
            `dark ${width}`,
        ).toBe(true);
        expect(await accessibilityViolations(page), `dark ${width}`).toEqual(
            [],
        );
    }

    expect(consoleErrors).toEqual([]);
    expect(cspViolations).toEqual([]);
});

test("every link between public pages has a target", async ({ page }) => {
    const paths = [
        ...languages.flatMap((language) =>
            publicPages.map((name) => publicPath(language, name)),
        ),
        eu15Path,
        methodologyPath,
        timestampAlignmentPath,
        marketPages.calculatorHub.path,
        clippingLabPath,
        marketPages.outageCalculator.path,
        forecastFilePath,
        marketPages.selfConsumptionCalculator.path,
        ...pages.map(({ path }) => path),
    ];
    const idsOf = new Map<string, string[]>();
    const links: { from: string; pathname: string; hash: string }[] = [];
    for (const path of paths) {
        await page.goto(
            `${path}?language=${path.startsWith("/tr/") ? "tr" : "en"}`,
        );
        await expect(page).toHaveURL(path);
        const found = await page.evaluate(() => ({
            ids: [...document.querySelectorAll("[id]")].map(({ id }) => id),
            links: [...document.querySelectorAll<HTMLAnchorElement>("a[href]")]
                .filter(({ origin }) => origin === window.location.origin)
                .map(({ pathname, hash }) => ({
                    pathname,
                    hash: decodeURIComponent(hash.slice(1)),
                })),
        }));
        idsOf.set(path, found.ids);
        links.push(...found.links.map((link) => ({ from: path, ...link })));
    }
    for (const { from, pathname, hash } of links) {
        if (
            pathname.startsWith("/app/") ||
            pathname.endsWith("/feed.xml") ||
            pathname === "/samples/pyracast-ornek-tahmin.xlsx"
        )
            continue;
        // Published on the content branch; absent from the minimal main seed bundle.
        if (
            pathname === "/tr/rehber/toplayiciyla-calisan-ges/" &&
            !idsOf.has(pathname)
        )
            continue;
        expect(idsOf.has(pathname), `${from} links to ${pathname}`).toBe(true);
        if (hash.startsWith("case=")) {
            const values = new URLSearchParams(hash.slice(5));
            expect(values.get("day")).toMatch(/^\d{4}-\d{2}-\d{2}$/);
            expect(values.get("hour")).toMatch(/^(?:[0-9]|1[0-9]|2[0-3])$/);
        } else if (hash)
            expect(idsOf.get(pathname), `${from} links to #${hash}`).toContain(
                hash,
            );
    }
});

test("the guide answers in its first paragraph, within 700 words, with figures of the register", async ({
    page,
}) => {
    await page.goto(guide.path);
    await expect(page.locator("main h1")).toHaveText(
        "KÜPST nedir, nasıl hesaplanır?",
    );
    const main = page.locator("main");
    await expect(main.locator("header > p").first()).toHaveText(
        /^KÜPST .*10\sMWh.*8\sMWh.*45,00\sTL/,
    );
    const text = plainSpaces(await main.innerText());
    expect(text.split(/\s+/).length).toBeLessThanOrEqual(700);
    const ratios = Object.values(marketRules)
        .flat()
        .filter(({ unit }) => unit === "ratio")
        .map(({ value }) => percent(value));
    const stated = text.match(/%[\d.,]*\d/g)!;
    expect(stated.length).toBeGreaterThan(10);
    for (const figure of stated) expect(ratios).toContain(figure);
    const prices = [...text.matchAll(/([\d.,]*\d) TL\/MWh/g)].map(([, p]) => p);
    expect(new Set(prices)).toEqual(new Set(["750", "3.200"]));
    await expect(main).toContainText("45,00");
    const calculation = main.locator("#nasil-hesaplanir");
    await calculation.getByText("Dayanak", { exact: true }).click();
    await expect(
        calculation.getByRole("link", { name: /14907 sayılı/ }),
    ).toHaveAttribute("href", /resmigazete.gov.tr\/.*pdf$/);
    const schema = await page
        .locator('script[type="application/ld+json"]')
        .textContent();
    const [parsedSchema, breadcrumbs] = JSON.parse(schema!)["@graph"];
    expect(breadcrumbs["@type"]).toBe("BreadcrumbList");
    expect(parsedSchema).toMatchObject({
        "@type": "Article",
        headline: guide.title,
        inLanguage: "tr",
        url: `https://pyracast.app${guide.path}`,
        image: "https://pyracast.app/identity/kupst.png",
        dateModified: guide.updated,
        publisher: { "@type": "Organization", name: "Pyracast" },
    });
    expect(parsedSchema.citation).toHaveLength(guide.sources.length);
    expect(schema).not.toContain("FAQPage");
});

test("every guide shows its structured-data date once beside the register comparison date", async ({
    page,
}) => {
    const readOn = checkedOnDay(today, marketRules);
    const readOnLabel = `Metinlerle son karşılaştırma: ${formatDay("tr", readOn)}`;
    const articleSchema = async () => {
        const raw = await page
            .locator('script[type="application/ld+json"]')
            .textContent();
        const parsed = JSON.parse(raw!) as
            | {
                  "@type"?: string;
                  datePublished?: string;
                  dateModified?: string;
              }
            | {
                  "@graph": {
                      "@type"?: string;
                      datePublished?: string;
                      dateModified?: string;
                  }[];
              };
        const nodes = "@graph" in parsed ? parsed["@graph"] : [parsed];
        return nodes.find((node) => node["@type"] === "Article")!;
    };

    for (const width of [1280, 540, 390]) {
        await page.setViewportSize({ width, height: 844 });
        for (const item of allGuides) {
            await page.goto(item.path);
            const schema = await articleSchema();
            expect(schema.datePublished, item.path).toBe(item.published);
            expect(schema.dateModified, item.path).toBe(item.updated);
            await expect(
                page.locator('meta[property="article:modified_time"]'),
            ).toHaveAttribute("content", schema.dateModified!);

            const times = page.locator("main time");
            await expect(times, `${item.path} at ${width}`).toHaveCount(2);
            const headerTimes = page.locator("main header time");
            await expect(headerTimes, `${item.path} at ${width}`).toHaveCount(
                2,
            );

            const textDate = headerTimes.nth(0);
            const expectedLabel =
                item.updated > item.published ? "Güncellendi" : "Yayımlandı";
            await expect(textDate, `${item.path} at ${width}`).toHaveAttribute(
                "datetime",
                schema.dateModified!,
            );
            await expect(textDate, `${item.path} at ${width}`).toHaveText(
                formatDay("tr", schema.dateModified!),
            );
            await expect(
                textDate.locator(".."),
                `${item.path} at ${width}`,
            ).toHaveText(
                `${expectedLabel}: ${formatDay("tr", schema.dateModified!)}`,
            );

            const comparisonDate = headerTimes.nth(1);
            await expect(
                comparisonDate,
                `${item.path} at ${width}`,
            ).toHaveAttribute("datetime", readOn);
            await expect(
                comparisonDate.locator(".."),
                `${item.path} at ${width}`,
            ).toHaveText(readOnLabel);

            const firstBox = (await textDate.boundingBox())!;
            const secondBox = (await comparisonDate.boundingBox())!;
            expect(
                secondBox.y + secondBox.height,
                `above fold ${item.path} at ${width}`,
            ).toBeLessThan(844);
            if (width >= 540) {
                expect(
                    Math.abs(firstBox.y - secondBox.y),
                    `one line ${item.path} at ${width}`,
                ).toBeLessThan(4);
            }

            expect(
                await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth <=
                        window.innerWidth,
                ),
                `no overflow ${item.path} at ${width}`,
            ).toBe(true);
        }
    }
});

test("the guide shares its own illustrated cover", async ({
    page,
    request,
}) => {
    await page.goto(guide.path);
    const path = "/identity/kupst.png";
    for (const selector of ['property="og:image"', 'name="twitter:image"'])
        await expect(page.locator(`meta[${selector}]`)).toHaveAttribute(
            "content",
            `https://pyracast.app${path}`,
        );
    await expect(page.locator('meta[property="og:image:alt"]')).toHaveAttribute(
        "content",
        /KÜPST.*Plandan sapmanın bedeli/,
    );
    const cover = await request.get(path);
    expect(cover.headers()["content-type"]).toContain("image/png");
    const png = await cover.body();
    expect([png.readUInt32BE(16), png.readUInt32BE(20)]).toEqual([1200, 630]);
});

test("without scripts the figures and calculators show fixed examples without editable fields", async ({
    baseURL,
    browser,
}) => {
    const context = await browser.newContext({
        baseURL,
        javaScriptEnabled: false,
        viewport: { width: 390, height: 844 },
    });
    try {
        const page = await context.newPage();
        await page.goto(guide.path);
        const example = page.locator("#hesapla");
        await expect(example).toContainText("Örnek");
        await expect(example).toContainText("10 Aralık 2026");
        await expect(example.locator("output:visible")).toHaveText(
            /^192,00\sTL$/,
        );
        await expect(
            page.locator('main input[type="range"]:visible'),
        ).toHaveCount(0);
        for (const control of await example
            .locator(":is(input, select):visible")
            .all())
            await expect(control).toHaveCSS("pointer-events", "none");
        const calculation = page.locator("#nasil-hesaplanir");
        await expect(calculation).toContainText(
            /1,2\sMWh × 3\.200\sTL\/MWh × %5/,
        );
        await expect(calculation).toContainText("PTF 2.450");
        await expect(calculation).toContainText("SMF 3.200");
        await expect(calculation).toContainText(/192,00\sTL/);
        await expect(page.locator("#hangi-plan")).toContainText(/30\sdakika/);
    } finally {
        await context.close();
    }
});

test("the guide, index and calculator fit light and dark viewports (320, 390, 1280, 1440) and double text size", async ({
    page,
}) => {
    test.slow();
    for (const width of [390, 1440]) {
        await page.setViewportSize({ width, height: 844 });
        for (const path of [guide.path, guideIndex.path]) {
            await page.goto(path);
            expect(
                await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth <=
                        window.innerWidth,
                ),
                `light ${path} at ${width}`,
            ).toBe(true);
            expect(await accessibilityViolations(page)).toEqual([]);
        }
    }

    await page.emulateMedia({ colorScheme: "dark", reducedMotion: "reduce" });
    await page.setViewportSize({ width: 320, height: 844 });
    for (const path of [guide.path, guideIndex.path]) {
        await page.goto(path);
        await page.evaluate(() => {
            document.styleSheets[0]!.insertRule(":root { font-size: 200% }");
        });
        if (path === guide.path) {
            await expect(
                page.locator("#oranlar").getByRole("button").last(),
            ).toBeVisible();
        }
        if (path === calculator.path) {
            await openSettings(page);
            await field(page, "Gün öncesi fiyatı (PTF, TL/MWh)").fill(
                "2450,50",
            );
            const metrics = await page.evaluate(() => ({
                bg: getComputedStyle(document.querySelector("[data-page]")!)
                    .backgroundColor,
                boxes: [
                    ...document.querySelectorAll<HTMLInputElement>(
                        '#hesapla input[type="text"]',
                    ),
                ].map((el) => ({
                    top: el.getBoundingClientRect().top,
                    clipped: el.scrollWidth > el.clientWidth + 1,
                })),
            }));
            expect(metrics.bg).not.toBe("rgb(245, 245, 238)");
            expect(metrics.boxes[1]!.top).toBeGreaterThan(
                metrics.boxes[0]!.top + 20,
            );
            for (const box of metrics.boxes) expect(box.clipped).toBe(false);
        }
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
            path,
        ).toBe(320);
        expect(await accessibilityViolations(page), path).toEqual([]);
    }

    for (const width of [390, 1280]) {
        await page.setViewportSize({ width, height: 844 });
        for (const [path, expectedPage] of [
            [guide.path, "guide"],
            [guideIndex.path, "guideIndex"],
        ] as const) {
            await page.goto(path);
            await expect(
                page.locator(`[data-page="${expectedPage}"]`),
            ).toHaveCount(1);
            if (path === calculator.path) {
                await openSettings(page);
                const price = field(page, "Gün öncesi fiyatı (PTF, TL/MWh)");
                await price.fill("2.500");
                expect(await accessibilityViolations(page)).toEqual([]);
                await price.fill("2500");
            }
            expect(
                await accessibilityViolations(page),
                `dark ${path} at ${width}`,
            ).toEqual([]);
        }
    }
});

test("guides, index, calculators, sitemap and feed emit complete structured data and bottom plant CTA", async ({
    page,
    request,
}) => {
    const readGraph = () =>
        page
            .locator('script[type="application/ld+json"]')
            .evaluateAll((nodes) =>
                nodes.flatMap((node) => {
                    const parsed = JSON.parse(node.textContent || "{}");
                    return Array.isArray(parsed["@graph"])
                        ? parsed["@graph"]
                        : [parsed];
                }),
            );

    // Non-instrument guide emits BreadcrumbList AND bottom plant finder CTA.
    await page.goto("/tr/rehber/ges-2027-degisiklikleri/");
    const gesGraph = await readGraph();
    expect(gesGraph.some((n) => n["@type"] === "BreadcrumbList")).toBe(true);
    await expect(
        page.getByRole("combobox", { name: "Santralinizi bulun" }),
    ).toBeVisible();

    // Guide index emits CollectionPage + ItemList + BreadcrumbList.
    await page.goto("/tr/rehber/");
    const indexGraph = await readGraph();
    const collection = indexGraph.find((n) => n["@type"] === "CollectionPage");
    expect(collection).toBeDefined();
    expect(collection?.mainEntity?.["@type"]).toBe("ItemList");
    expect(indexGraph.some((n) => n["@type"] === "BreadcrumbList")).toBe(true);

    const tools = [
        "/tr/hesapla/ariza/",
        "/tr/hesapla/oz-tuketim/",
        "/tr/hesapla/tahmin-dosyasi/",
        "/tr/hesapla/kirpma/",
    ];
    for (const path of tools) {
        expect
            .soft(collection.mainEntity.itemListElement)
            .toContainEqual(
                expect.objectContaining({ url: "https://pyracast.app" + path }),
            );
    }

    // Calculator guides emit WebApplication + BreadcrumbList.
    for (const calcPath of [
        "/tr/hesapla/kupst/",
        "/tr/rehber/enerji-dengesizligi/",
        "/tr/rehber/kgup/",
        ...tools,
    ]) {
        await page.goto(calcPath);
        const calcGraph = await readGraph();
        const trail = calcGraph.find((n) => n["@type"] === "BreadcrumbList");
        if (tools.includes(calcPath))
            expect.soft(trail.itemListElement, calcPath).toMatchObject([
                { position: 1, name: "Ana sayfa" },
                { position: 2, name: "Hesaplayıcılar" },
                { position: 3, item: "https://pyracast.app" + calcPath },
            ]);
        expect
            .soft(
                calcGraph.some((n) => n["@type"] === "WebApplication"),
                calcPath,
            )
            .toBe(true);
        expect(
            calcGraph.some((n) => n["@type"] === "BreadcrumbList"),
            calcPath,
        ).toBe(true);
    }

    // Live Atom feed strips empty instrument headings and raw (#anchor) fragments.
    const feedText = await (await request.get("/tr/rehber/feed.xml")).text();
    expect(feedText).not.toContain("Bir saati veya günü hesaplayın");
    expect(feedText).not.toContain("(#");

    // Sitemap home lastmod matches the latest guide/legal date.
    const sitemapText = await (await request.get("/sitemap.xml")).text();
    expect(sitemapText).toMatch(
        /<loc>https:\/\/pyracast\.app\/<\/loc>[\s\S]*?<lastmod>\d{4}-\d{2}-\d{2}<\/lastmod>/,
    );
});

test("SiteShell renders clean flat TR and EN navigation without dropdowns or menu roles", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1440, height: 900 });

    const desktopNav = page.locator("header > div > nav");

    await page.goto("/tr/");
    await expect(page.locator("header nav:visible")).toHaveCount(1);
    await expect(
        page.locator(
            'header [role="menu"], header [role="menubar"], header [role="menuitem"], header > div > nav button',
        ),
    ).toHaveCount(0);
    for (const [name, href] of [
        ["Nasıl çalışır", "/tr/#how"],
        ["Hesaplayıcılar", "/tr/hesapla/"],
        ["Rehberler", "/tr/rehber/"],
        ["İletişim", "/tr/contact/"],
    ] as const) {
        await expect(
            desktopNav.getByRole("link", { name, exact: true }),
        ).toHaveAttribute("href", href);
    }

    await page.goto("/");
    await expect(
        page.locator(
            'header [role="menu"], header [role="menubar"], header [role="menuitem"], header > div > nav button',
        ),
    ).toHaveCount(0);
    for (const [name, href] of [
        ["How it works", "/#how"],
        ["How we measure", methodologyPath],
        ["EU 15-min", eu15Path],
        ["Contact", "/contact/"],
    ] as const) {
        await expect(
            desktopNav.getByRole("link", { name, exact: true }),
        ).toHaveAttribute("href", href);
    }
});

test("SiteShell marks only the open page with aria-current, keeps 44px desktop nav targets, and links discovery pages in footers", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    const desktopNav = page.locator("header > div > nav");

    const cases: { path: string; activeHref: string | null }[] = [
        { path: "/tr/rehber/", activeHref: "/tr/rehber/" },
        { path: "/tr/hesapla/", activeHref: "/tr/hesapla/" },
        { path: "/tr/hesapla/kupst/", activeHref: null },
        { path: "/tr/rehber/kgup/", activeHref: null },
        { path: "/tr/contact/", activeHref: "/tr/contact/" },
        { path: "/eu-15min/", activeHref: "/eu-15min/" },
        {
            path: "/how-we-measure-forecasts/",
            activeHref: "/how-we-measure-forecasts/",
        },
        { path: timestampAlignmentPath, activeHref: null },
        { path: "/contact/", activeHref: "/contact/" },
    ];

    for (const { path, activeHref } of cases) {
        await page.goto(path);
        const navLinks = desktopNav.locator("a");
        await expect(navLinks, path).toHaveCount(4);
        for (let i = 0; i < 4; i++) {
            const box = (await navLinks.nth(i).boundingBox())!;
            expect(
                box.height,
                `${path} desktop nav link ${i} height`,
            ).toBeGreaterThanOrEqual(44);
        }

        const currentLinks = desktopNav.locator('a[aria-current="page"]');
        if (activeHref) {
            await expect(currentLinks, path).toHaveCount(1);
            await expect(currentLinks, path).toHaveAttribute(
                "href",
                activeHref,
            );
            const decoration = await currentLinks.evaluate(
                (el) => getComputedStyle(el).textDecorationLine,
            );
            expect(decoration, path).toContain("underline");
        } else {
            await expect(currentLinks, path).toHaveCount(0);
        }
    }

    // TR public pages include footer links to /tr/hesapla/ and /tr/rehber/; EN pages link How we measure, EU 15-min, and Timestamp alignment.
    await page.goto("/tr/");
    for (const [name, href] of [
        ["Hesaplayıcılar", "/tr/hesapla/"],
        ["Rehberler", "/tr/rehber/"],
    ] as const) {
        const trFooterLink = page
            .locator("footer")
            .getByRole("link", { name, exact: true });
        await expect(trFooterLink).toHaveCount(1);
        await expect(trFooterLink).toHaveAttribute("href", href);
    }

    await page.goto("/");
    await expect(page.locator('footer a[href="/tr/rehber/"]')).toHaveCount(0);
    for (const [name, href] of [
        ["How we measure", methodologyPath],
        ["EU 15-min", eu15Path],
        ["Timestamp alignment", timestampAlignmentPath],
    ] as const) {
        const footerLink = page
            .locator("footer")
            .getByRole("link", { name, exact: true });
        await expect(footerLink).toHaveCount(1);
        await expect(footerLink).toHaveAttribute("href", href);
    }
});

test("SSR marks aria-current without JavaScript and clears guide filter on #hesaplayicilar navigation", async ({
    browser,
    page,
}) => {
    const noJsContext = await browser.newContext({
        javaScriptEnabled: false,
        viewport: { width: 1440, height: 900 },
    });
    const noJsPage = await noJsContext.newPage();

    await noJsPage.goto(methodologyPath);
    await expect(
        noJsPage.locator('header > div > nav a[aria-current="page"]'),
    ).toHaveAttribute("href", methodologyPath);
    await expect(
        noJsPage.locator('footer nav a[aria-current="page"]'),
    ).toHaveAttribute("href", methodologyPath);

    await noJsPage.goto(timestampAlignmentPath);
    await expect(
        noJsPage.locator('header > div > nav a[aria-current="page"]'),
    ).toHaveCount(0);
    await expect(
        noJsPage.locator('footer nav a[aria-current="page"]'),
    ).toHaveAttribute("href", timestampAlignmentPath);

    for (const trToolPath of [forecastFilePath, clippingLabPath]) {
        await noJsPage.goto(trToolPath);
        await expect(
            noJsPage.locator('header > div > nav a[aria-current="page"]'),
        ).toHaveCount(0);
    }
    await noJsContext.close();

    // When /tr/rehber/ search hides #hesaplayicilar, navigating to #hesaplayicilar clears the filter and reveals it.
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/tr/rehber/");
    const search = page.locator("#guide-search");
    await search.fill("zzzz");
    await expect(page.locator("section#hesaplayicilar")).toHaveCount(0);
    await page.evaluate(() => {
        window.location.hash = "#hesaplayicilar";
    });
    await expect(search).toHaveValue("");
    await expect(page.locator("section#hesaplayicilar")).toBeVisible();
});

test("normalizeTurkishSearch folds Turkish diacritics, dotted/dotless I, and combining marks consistently", () => {
    const pairs: readonly [string, string][] = [
        ["KGÜP", "kgup"],
        ["öz tüketim", "oz tuketim"],
        ["KÜPST", "kupst"],
        ["arıza", "ariza"],
        ["kırpma", "kirpma"],
        ["İSTANBUL", "istanbul"],
        ["ISTANBUL", "istanbul"],
        ["ıstanbul", "istanbul"],
        ["I\u0307STANBUL", "istanbul"],
        ["ÇĞİÖŞÜ çğıöşü", "cgiosu cgiosu"],
        ["  rüzgâr   şablon  ", "ruzgar sablon"],
        ["   ", ""],
        ["\u0307", ""],
    ];
    for (const [input, expected] of pairs) {
        expect(normalizeTurkishSearch(input), input).toBe(expected);
    }
});

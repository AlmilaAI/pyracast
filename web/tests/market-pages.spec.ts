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
import {
    marketPages,
    publicPages,
    publicPath,
} from "../src/lib/public-metadata";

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
    page.getByText("Fiyatı, santrali ve tarihi değiştir").click();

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
    for (const [home, count] of [
        ["/tr/", 1],
        ["/", 0],
    ] as const) {
        await page.goto(home);
        for (const { path, title } of allGuides.slice(0, 3))
            await expect(
                page.locator(`main a[href="${path}"]`, { hasText: title }),
            ).toHaveCount(count);
        for (const { path } of [guideIndex, calculator])
            await expect(
                page.locator(`header a[href="${path}"]:visible`),
            ).toHaveCount(count);
    }
});

test("every link between public pages has a target", async ({ page }) => {
    const paths = [
        ...languages.flatMap((language) =>
            publicPages.map((name) => publicPath(language, name)),
        ),
        eu15Path,
        methodologyPath,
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
    expect(new Set(prices)).toEqual(new Set(["750"]));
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
        await expect(example).toContainText("örnek santral");
        await expect(example.locator("output:visible")).toHaveText(
            /^45,00\sTL$/,
        );
        await expect(
            page.locator('main input[type="range"]:visible'),
        ).toHaveCount(0);
        for (const control of await example
            .locator(":is(input, select):visible")
            .all())
            await expect(control).toHaveCSS("pointer-events", "none");
        const calculation = page.locator("#nasil-hesaplanir");
        await expect(calculation).toContainText(/1,2\sMWh × 750 TL × %5/);
        await expect(calculation).toContainText("PTF 610,11");
        await expect(calculation).toContainText("SMF 1,28");
        await expect(calculation).toContainText(/36,61\sTL/);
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
            await field(page, "PTF (TL/MWh)").fill("2450,50");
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
                const price = field(page, "PTF (TL/MWh)");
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

    // Calculator guides emit WebApplication + BreadcrumbList.
    for (const calcPath of [
        "/tr/hesapla/kupst/",
        "/tr/rehber/enerji-dengesizligi/",
    ]) {
        await page.goto(calcPath);
        const calcGraph = await readGraph();
        expect(
            calcGraph.some((n) => n["@type"] === "WebApplication"),
            calcPath,
        ).toBe(true);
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

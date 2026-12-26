import type { Page } from "@playwright/test";
import { accessibilityViolations } from "./support/accessibility";
import { test, expect } from "./support/test";
import {
    articleLocalData,
    percent,
    withFigures,
} from "../src/lib/content/figures";
import { latestGuideUpdate, readBundle } from "../src/lib/content/store";
import { plantDay } from "../src/lib/format/time";
import { languages } from "../src/i18n/language";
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
const { kupstCalculator: calculator } = marketPages;
const guideIndex = {
    ...marketPages.guideIndex,
    updated: latestGuideUpdate(bundle.articles, marketPages.guideIndex.updated),
};
const pages = [guideIndex, ...allGuides, calculator];
const englishBrowser = { "Accept-Language": "en-US,en;q=0.9" };
const plainSpaces = (text: string) => text.replaceAll("\u00a0", " ");
const field = (page: Page, name: string) =>
    page.getByRole("textbox", { name, exact: true });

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
        if (pathname.startsWith("/app/") || pathname.endsWith("/feed.xml"))
            continue;
        expect(idsOf.has(pathname), `${from} links to ${pathname}`).toBe(true);
        if (hash)
            expect(idsOf.get(pathname), `${from} links to #${hash}`).toContain(
                hash,
            );
    }
});

test("the guide answers in its first paragraph, within 700 words, with figures of the register", async ({
    page,
}) => {
    await page.goto(guide.path);
    await expect(page.locator("h1")).toHaveText(guide.title);
    const main = page.locator("main");
    await expect(main.locator("header > p").first()).toHaveText(
        /^Diyelim ki .*10\sMWh.*8\sMWh.*45\sTL/,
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
    expect(new Set(prices)).toEqual(new Set(["750", "600", "400"]));
    await expect(main).toContainText("45,00");
    const calculation = main.locator("#nasil-hesaplanir");
    await calculation.getByText("Dayanak", { exact: true }).click();
    await expect(
        calculation.getByRole("link", { name: /14907 sayılı/ }),
    ).toHaveAttribute("href", /resmigazete.gov.tr\/.*pdf$/);
    await expect(main.locator(`a[href="${calculator.path}"]`)).toBeVisible();
    const schema = await page
        .locator('script[type="application/ld+json"]')
        .textContent();
    const parsedSchema = JSON.parse(schema!);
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
        await expect(example).toContainText("Örnek hesap");
        await expect(example.locator("output")).toHaveText(/^45,00\sTL$/);
        await expect(
            page.locator("main :is(input, select, textarea)"),
        ).toHaveCount(0);
        await example.getByText("Hesap adımları").click();
        await expect(example.getByRole("list")).toBeVisible();
        await expect(
            page.getByRole("img", {
                name: /Beklenen üretim 10\sMWh.*%8.*9,2–10,8\sMWh.*2\sMWh.*1,2\sMWh/,
            }),
        ).toContainText(/1,2\sMWh/);
        await expect(
            page.getByRole("img", {
                name: /Taban fiyatı.*36,00\sTL.*45,00\sTL.*9,00\sTL/,
            }),
        ).toContainText(/\+9,00\sTL/);
        await expect(
            page.getByRole("img", {
                name: /Saat 14:00.*13:00.*Talimat veya kısıt yoksa.*13:30.*30 dakika.*KGÜP güncellenmez/,
            }),
        ).toContainText("13:30");

        await page.goto(calculator.path);
        await expect(page.locator("main")).toContainText("Örnek hesap");
        await expect(page.locator("main output")).toHaveText(/^45,00\sTL$/);
        await expect(
            page.locator("main :is(input, select, textarea)"),
        ).toHaveCount(0);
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
        for (const path of [guide.path, guideIndex.path, calculator.path]) {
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
    for (const path of [guide.path, guideIndex.path, calculator.path]) {
        await page.goto(path);
        await page.evaluate(() => {
            document.styleSheets[0]!.insertRule(":root { font-size: 200% }");
        });
        if (path === guide.path) {
            await expect(
                page.getByText(/Beklenen üretim 10\sMWh.*%8.*9,2–10,8/),
            ).toBeVisible();
            await expect(page.getByRole("table")).toBeVisible();
        }
        if (path === calculator.path) {
            await field(page, "PTF (TL/MWh)").fill("2450,50");
            const metrics = await page.evaluate(() => ({
                bg: getComputedStyle(document.querySelector("[data-page]")!)
                    .backgroundColor,
                boxes: [
                    ...document.querySelectorAll<HTMLInputElement>(
                        'form input[type="text"]',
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
            [calculator.path, "kupstCalculator"],
        ] as const) {
            await page.goto(path);
            await expect(
                page.locator(`[data-page="${expectedPage}"]`),
            ).toHaveCount(1);
            if (path === guide.path) {
                const input = page
                    .getByRole("form", { name: "Kendi saatinizi hesaplayın" })
                    .getByLabel("Net üretim (MWh)");
                await input.fill("x");
                expect(await accessibilityViolations(page)).toEqual([]);
                await input.fill("8");
            }
            if (path === calculator.path) {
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

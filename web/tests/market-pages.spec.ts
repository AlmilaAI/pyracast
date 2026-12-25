import type { Page } from "@playwright/test";
import { accessibilityViolations } from "./support/accessibility";
import { test, expect } from "./support/test";
import { percent } from "../src/features/public-site/figures";
import { languages } from "../src/i18n/language";
import { marketRules } from "../src/lib/market-rules";
import {
    marketPages,
    publicPages,
    publicPath,
    publicRoute,
} from "../src/lib/public-metadata";

const { kupstGuide: guide, kupstCalculator: calculator } = marketPages;
const pages = Object.values(marketPages);
const englishBrowser = { "Accept-Language": "en-US,en;q=0.9" };

const plainSpaces = (text: string) => text.replaceAll("\u00a0", " ");
const total = (page: Page) => page.locator("form output");
const field = (page: Page, name: string) =>
    page.getByRole("textbox", { name, exact: true });

test("a market page exists in its own language only", async ({ request }) => {
    for (const { path, updated, title } of pages) {
        const response = await request.get(path, { headers: englishBrowser });
        expect(response.url(), path).toMatch(new RegExp(`${path}$`));
        expect(response.status(), path).toBe(200);
        expect(response.headers()["x-robots-tag"], path).toBeUndefined();
        const html = await response.text();
        expect(html).toContain('<html lang="tr"');
        expect(html).toContain(`<title>${title} | Pyracast</title>`);
        expect(html).toContain(
            `<link rel="canonical" href="https://pyracast.app${path}"/>`,
        );
        expect(html).not.toMatch(/<link rel="alternate" hrefLang/i);
        expect(html).not.toContain("og:locale:alternate");
        const xml = await (await request.get("/sitemap.xml")).text();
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
        expect(publicRoute(path.slice(0, -1))).toEqual(publicRoute(path));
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
        for (const { path, title } of pages)
            await expect(
                page.locator(`footer a[href="${path}"]`, { hasText: title }),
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
        if (pathname.startsWith("/app/")) continue;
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
    const registered = Object.values(marketRules).flat();
    const ratios = registered
        .filter(({ unit }) => unit === "ratio")
        .map(({ value }) => percent(value));
    const stated = text.match(/%[\d.,]*\d/g)!;
    expect(stated.length).toBeGreaterThan(10);
    for (const figure of stated) expect(ratios).toContain(figure);
    const prices = [...text.matchAll(/([\d.,]*\d) TL\/MWh/g)].map(
        ([, price]) => price,
    );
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
    expect(JSON.parse(schema!)).toMatchObject({
        "@type": "Article",
        headline: guide.title,
        inLanguage: "tr",
        url: `https://pyracast.app${guide.path}`,
        image: "https://pyracast.app/identity/kupst.png",
        dateModified: guide.updated,
    });
});

test("the guide shares its own illustrated cover", async ({
    page,
    request,
}) => {
    await page.goto(guide.path);
    const path = "/identity/kupst.png";
    for (const selector of ['property="og:image"', 'name="twitter:image"']) {
        await expect(page.locator(`meta[${selector}]`)).toHaveAttribute(
            "content",
            `https://pyracast.app${path}`,
        );
    }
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
        const energy = page.getByRole("img", {
            name: /Beklenen üretim 10\sMWh.*%8.*9,2–10,8\sMWh.*2\sMWh.*1,2\sMWh/,
        });
        await expect(energy).toContainText(/1,2\sMWh/);
        const floor = page.getByRole("img", {
            name: /Taban fiyatı.*36,00\sTL.*45,00\sTL.*9,00\sTL/,
        });
        await expect(floor).toContainText(/\+9,00\sTL/);
        const window = page.getByRole("img", {
            name: /Saat 14:00.*13:00.*Talimat veya kısıt yoksa.*13:30.*30 dakika.*KGÜP güncellenmez/,
        });
        await expect(window).toContainText("13:30");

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

test("the guide keeps the two hourly calculations independent and distinct", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(guide.path);
    const licensed = page.getByRole("form", {
        name: "Kendi saatinizi hesaplayın",
    });
    const storage = page.getByRole("form", {
        name: "Depolamalı GES ile karşılaştırın",
    });
    await expect(
        licensed.getByRole("status", { name: "Lisanslı GES KÜPST" }),
    ).toHaveText(/^45,00\sTL$/);
    const actual = licensed.getByLabel("Net üretim (MWh)");
    await expect(actual).toBeEditable();
    await actual.fill("9,2");
    await expect(licensed.locator("output")).toHaveText(/^0,00\sTL$/);
    await page
        .locator("#oranlar summary", {
            hasText: "Depolamalı GES ile karşılaştırın",
        })
        .click();
    await expect(storage).toContainText("İlk örneği kullanır");
    await expect(
        storage.getByRole("status", { name: "Depolamalı GES KÜPST" }),
    ).toHaveText(/^112,50\sTL$/);
    await expect(
        licensed.locator("summary", { hasText: "Hesap adımları" }),
    ).toHaveAccessibleName("Lisanslı GES hesap adımları");
    await expect(
        storage.locator("summary", { hasText: "Hesap adımları" }),
    ).toHaveAccessibleName("Depolamalı GES hesap adımları");
    await storage.getByLabel("Net üretim (MWh)").fill("9");
    await expect(storage.locator("output")).toHaveText(/^37,50\sTL$/);
    await expect(licensed.locator("output")).toHaveText(/^0,00\sTL$/);
    await storage.getByText("Hesap adımları").click();
    await expect(storage.getByRole("list")).toContainText("37,50");
    await expect(licensed.getByRole("list")).toHaveCount(0);
});

test("the contents menu closes when keyboard focus leaves it", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(guide.path);
    const menu = page.getByRole("navigation", { name: "Rehber menüsü" });
    const details = menu.locator("details");
    const summary = details.locator("summary");
    await summary.focus();
    await summary.press("Enter");
    await expect(details).toHaveAttribute("open", "");
    const count = await details.locator("a").count();
    for (let step = 0; step <= count; step++) await page.keyboard.press("Tab");
    await expect(details).not.toHaveAttribute("open", "");
});

test("the calculator box does not jump when scripts take over", async ({
    browser,
    page,
}) => {
    const plain = await browser.newContext({
        viewport: { width: 390, height: 844 },
        javaScriptEnabled: false,
    });
    const plainPage = await plain.newPage();
    await plainPage.goto(guide.path);
    const before = await plainPage.evaluate(() => ({
        output: document
            .querySelector("#hesapla output")!
            .getBoundingClientRect().top,
        section: document
            .querySelector("#nasil-hesaplanir")!
            .getBoundingClientRect().top,
    }));
    await plain.close();

    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(guide.path);
    await expect(
        page.locator("#hesapla").getByLabel("Net üretim (MWh)"),
    ).toBeEditable();
    const after = await page.evaluate(() => ({
        output: document
            .querySelector("#hesapla output")!
            .getBoundingClientRect().top,
        section: document
            .querySelector("#nasil-hesaplanir")!
            .getBoundingClientRect().top,
    }));

    expect(Math.abs(after.output - before.output)).toBeLessThanOrEqual(4);
    expect(Math.abs(after.section - before.section)).toBeLessThanOrEqual(4);
});

test("the question list and the contents reach a section by keyboard", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(marketPages.guideIndex.path);
    await page
        .getByRole("link", { name: /Planımı ne zamana kadar/ })
        .press("Enter");
    await expect(page).toHaveURL(guide.path + "#hangi-plan");
    await expect(page.locator("#hangi-plan h2")).toBeInViewport();
    const menu = page.getByRole("navigation", { name: "Rehber menüsü" });
    await menu.getByText("İçindekiler").press("Enter");
    await menu
        .getByRole("link", { name: "Santral türüne göre tolerans ve katsayı" })
        .press("Enter");
    await expect(page.locator("#oranlar > h2")).toBeInViewport();
    await expect(menu.locator("details")).not.toHaveAttribute("open", "");
});

test("the guide, index and calculator reflow in dark mode at 320 px and double text size", async ({
    page,
}) => {
    await page.setViewportSize({ width: 320, height: 844 });
    await page.emulateMedia({ colorScheme: "dark", reducedMotion: "reduce" });
    for (const path of [
        guide.path,
        marketPages.guideIndex.path,
        calculator.path,
    ]) {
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
            const ptf = field(page, "PTF (TL/MWh)");
            await ptf.fill("2450,50");
            const metrics = await page.evaluate(() => {
                const bg = getComputedStyle(
                    document.querySelector("[data-page]")!,
                ).backgroundColor;
                const pairInputs = [
                    ...document.querySelectorAll<HTMLInputElement>(
                        'form input[type="text"]',
                    ),
                ];
                const boxes = pairInputs.map((el) => ({
                    top: el.getBoundingClientRect().top,
                    clipped: el.scrollWidth > el.clientWidth + 1,
                }));
                return { bg, boxes };
            });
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
});

test("the market pages fit a phone and meet the accessibility checks", async ({
    page,
}) => {
    for (const width of [320, 390, 1440]) {
        await page.setViewportSize({ width, height: 844 });
        for (const { path } of pages) {
            await page.goto(path);
            expect(
                await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth <=
                        window.innerWidth,
                ),
                `${path} at ${width}`,
            ).toBe(true);
            expect(await accessibilityViolations(page)).toEqual([]);
        }
    }
});

test("the calculator shows every step of an hour and sends nothing", async ({
    page,
}) => {
    await page.goto(calculator.path);
    await page.waitForLoadState("networkidle");
    const requests: string[] = [];
    page.on("request", (request) => requests.push(request.url()));
    await page.getByLabel("Tarih", { exact: true }).fill("2027-01-01");
    await expect(total(page)).toHaveText(/^45,00\sTL$/);
    await field(page, "PTF (TL/MWh)").fill("2.500,00");
    await expect(total(page)).toHaveText(/^150,00\sTL$/);
    const steps = page.locator("form ol > li");
    await expect(steps).toHaveCount(5);
    await expect(steps.nth(3)).toContainText("750; 2.500; 400");
    await expect(steps.nth(3).getByRole("link")).toHaveAttribute(
        "href",
        /20250121-3\.htm$/,
    );
    await page.getByLabel(/en az 30 arıza/).check();
    await expect(total(page)).toHaveText(/^240,00\sTL$/);
    await page
        .getByLabel("Santral türü")
        .selectOption("Lisanssız GES, iletimden bağlı");
    await expect(page.getByLabel(/arıza kaydı/)).toHaveCount(0);
    await field(page, "Üretim (MWh)").fill("9");
    await expect(steps.nth(2)).toContainText("tolerans içinde");
    await expect(total(page)).toHaveText(/^0,00\sTL$/);
    await field(page, "Üretim (MWh)").press("Enter");
    await expect(page).toHaveURL(calculator.path);
    expect(requests).toEqual([]);
});

test("the calculator says what is wrong instead of guessing", async ({
    page,
}) => {
    await page.goto(calculator.path);
    const price = field(page, "PTF (TL/MWh)");
    await price.fill("2.500");
    await expect(price).toHaveAccessibleDescription(/Nokta binlik mi/);
    await expect(total(page)).toHaveCount(0);
    await price.fill("2500");
    await expect(total(page)).toHaveText(/^150,00\sTL$/);
    const day = page.getByLabel("Tarih", { exact: true });
    await day.fill("2026-10-31");
    await expect(day).toHaveAccessibleDescription(
        /1 Kasım 2026 – 31 Aralık 2027 arasındaki günleri kapsar/,
    );
    await expect(total(page)).toHaveCount(0);
});

test("a pasted day gives the total and the steps of each hour", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(calculator.path);
    await page.getByLabel("Tüm gün").check();
    const sheet = page.getByLabel("Saatlik veriler");
    await sheet.fill("10\t8\t600");
    await expect(sheet).toHaveAccessibleDescription(
        /^1\. satır: Her satırda dört sütun/,
    );
    const night = "0\t0\t2.100,00\t2.000,00";
    const rows = Array.from({ length: 24 }, (_, hour) =>
        hour === 9 || hour === 10 ? "10\t8\t600\t400" : night,
    );
    await sheet.fill(rows.slice(0, 23).join("\n"));
    await expect(page.locator("form")).toContainText("Ara toplam (23 saat)");
    await expect(page.locator("form")).not.toContainText("Günlük toplam KÜPST");
    await sheet.fill(rows.join("\n"));
    await expect(page.locator("form")).toContainText("Günlük toplam KÜPST");
    await expect(total(page)).toHaveText(/^90,00\sTL$/);
    const hours = page.locator("form details");
    await expect(hours).toHaveCount(24);
    await hours.nth(9).locator("summary").click();
    await expect(hours.nth(9)).toContainText("09:00–10:00");
    await expect(hours.nth(9).locator("ol > li")).toHaveCount(5);
    await page.getByLabel("Tarih", { exact: true }).fill("2028-01-01");
    await expect(hours).toHaveCount(0);
});

import type { Page } from "@playwright/test";
import { accessibilityViolations } from "./support/accessibility";
import { test, expect } from "./support/test";
import { readBundle } from "../src/lib/content/store";

const bundle = readBundle();
const imbalanceGuide = bundle.articles.find(
    (a) => a.meta.slug === "enerji-dengesizligi",
)!.meta;
const changesGuide = bundle.articles.find(
    (a) => a.meta.slug === "ges-2027-degisiklikleri",
)!.meta;

test("the imbalance calculator shows the worked example, updates live and keeps the result in view at 390 px", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(imbalanceGuide.path);

    await expect(
        page.getByRole("img", {
            name: /10\sMWh sattınız, 8\sMWh ürettiniz.*6\.784,00\sTL.*1\.884,00\sTL/,
        }),
    ).toBeVisible();

    const form = page.getByRole("form", {
        name: "Kendi saatinizin dengesizlik tutarını hesaplayın",
    });
    await form.scrollIntoViewIfNeeded();
    const output = form.getByRole("status", { name: "Net dengesizlik kaybı" });
    await expect(output).toHaveText(/^1\.884,00\sTL$/);
    await expect(form).toContainText("EPİAŞ keser");
    await expect(form).toContainText(/6\.784,00\sTL/);
    await expect(form).toContainText(/4\.900,00\sTL/);

    // Switch to worked example 2: positive imbalance in surplus system
    await form.getByLabel("Net üretim (MWh)").fill("11");
    await form.getByLabel("PTF (TL/MWh)").fill("2750");
    await form.getByLabel("SMF (TL/MWh)").fill("900");
    await form.getByLabel("Sistem yönü").selectOption("surplus");
    await expect(output).toHaveText(/^1\.904,00\sTL$/);
    await expect(form).toContainText("EPİAŞ öder");
    await expect(form).toContainText(/846,00\sTL/);
    await expect(output).toBeInViewport();
    const box = await form.boundingBox();
    const outBox = await output.boundingBox();
    expect(box && outBox ? outBox.y + outBox.height - box.y : 999).toBeLessThan(
        760,
    );

    // Switch to zero prices in December: positive imbalance reverses into EPİAŞ charge
    await form.getByLabel("PTF (TL/MWh)").fill("0");
    await form.getByLabel("SMF (TL/MWh)").fill("0");
    await expect(form).toContainText("EPİAŞ keser");
    await expect(output).toHaveText(/^106,00\sTL$/);

    // Switch to negative imbalance at 4,500 TL/MWh ceiling in December: 5% ceiling step applies
    await form.getByLabel("Net üretim (MWh)").fill("8");
    await form.getByLabel("PTF (TL/MWh)").fill("4500");
    await form.getByLabel("SMF (TL/MWh)").fill("4500");
    await form.getByLabel("Sistem yönü").selectOption("deficit");
    await expect(output).toHaveText(/^1\.017,00\sTL$/);
    await form.getByText("Hesap adımları").click();
    await expect(form.getByRole("list")).toContainText("4.725");

    // Switch date to 2 January 2027: ceiling step drops and steps explain why in one line
    await form.getByLabel("Tarih").fill("2027-01-02");
    await expect(output).toHaveText(/^540,00\sTL$/);
    await expect(form.getByRole("list")).toContainText(
        "Bu tarihte yürürlükte taban eşiği ve tavan artışı kuralı yok.",
    );

    // Zero-price surplus in January 2027 drops debt and explains why in one line
    await form.getByLabel("Satış (MWh)").fill("15");
    await form.getByLabel("Net üretim (MWh)").fill("17");
    await form.getByLabel("PTF (TL/MWh)").fill("0");
    await form.getByLabel("SMF (TL/MWh)").fill("0");
    await form.getByLabel("Sistem yönü").selectOption("surplus");
    await expect(form).toContainText("EPİAŞ öder");
    await expect(output).toHaveText(/^0,00\sTL$/);
    await expect(form.getByRole("list")).toContainText(
        "Bu tarihte yürürlükte ucuz saat borç kuralı yok.",
    );
});

test("the imbalance calculator applies the chosen day's DSG limit and dated rule sources", async ({
    page,
}) => {
    await page.goto(imbalanceGuide.path);
    await page.waitForLoadState("networkidle");
    const requests: string[] = [];
    page.on("request", (req) => requests.push(req.url()));

    const form = page.getByRole("form", {
        name: "Kendi saatinizin dengesizlik tutarını hesaplayın",
    });
    await form.getByLabel("Satış (MWh)").fill("50");
    await form.getByLabel("Net üretim (MWh)").fill("46");
    await form.getByLabel("PTF (TL/MWh)").fill("2700");
    await form.getByLabel("SMF (TL/MWh)").fill("3800");
    await form.getByLabel("Dengeden sorumlu grupta (DSG)").check();

    await form.getByLabel("Tarih").fill("2026-12-26");
    const output = form.getByRole("status", { name: "Grup dışı net kayıp" });
    await expect(output).toHaveText(/^1\.992,00\sTL$/);
    await form.getByText("Hesap adımları").click();
    await expect(
        form.getByRole("link", { name: /13869 sayılı/ }),
    ).toHaveAttribute("href", /20251018-19\.pdf$/);

    await form.getByLabel("Tarih").fill("2027-01-01");
    await expect(output).toHaveText(/^2\.058,40\sTL$/);
    await expect(
        form.getByRole("link", { name: /15046 sayılı/ }),
    ).toHaveAttribute("href", /20261205-12\.pdf$/);

    expect(requests).toEqual([]);
});

test("the imbalance calculator refuses out-of-range prices, unclear dots and unsupported dates", async ({
    page,
}) => {
    await page.goto(imbalanceGuide.path);
    const form = page.getByRole("form", {
        name: "Kendi saatinizin dengesizlik tutarını hesaplayın",
    });
    const ptf = form.getByLabel("PTF (TL/MWh)");
    await ptf.fill("2.500");
    await expect(ptf).toHaveAccessibleDescription(/Nokta binlik mi/);
    await expect(form.locator("output")).toHaveCount(0);

    await ptf.fill("5000");
    await expect(ptf).toHaveAccessibleDescription(
        /0\sTL\/MWh ile 4\.500\sTL\/MWh/,
    );
    await expect(form.locator("output")).toHaveCount(0);
    await ptf.fill("2450");

    const day = form.getByLabel("Tarih");
    await day.fill("2028-01-01");
    await expect(day).toHaveAccessibleDescription(
        /4 Nisan 2026 – 31 Aralık 2027/,
    );
    await expect(form.locator("output")).toHaveCount(0);
});

test("without scripts the imbalance guide renders fixed output and hydrates without layout jump", async ({
    baseURL,
    browser,
    page,
}) => {
    const plain = await browser.newContext({
        baseURL,
        viewport: { width: 390, height: 844 },
        javaScriptEnabled: false,
    });
    const plainPage = await plain.newPage();
    await plainPage.goto(imbalanceGuide.path);
    await expect(plainPage.locator("#hesapla")).toContainText("Örnek hesap");
    await expect(plainPage.locator("#hesapla output")).toHaveText(
        /^1\.884,00\sTL$/,
    );
    await expect(
        plainPage.locator("main :is(input, select, textarea)"),
    ).toHaveCount(0);
    const measure = (p: Page) =>
        p.evaluate(() => ({
            output: document
                .querySelector("#hesapla output")!
                .getBoundingClientRect().top,
            section: document
                .querySelector("#nasil-hesaplanir")!
                .getBoundingClientRect().top,
        }));
    const before = await measure(plainPage);
    await plain.close();

    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(imbalanceGuide.path);
    await expect(
        page.locator("#hesapla").getByLabel("Satış (MWh)"),
    ).toBeEditable();
    const after = await measure(page);
    expect(Math.abs(after.output - before.output)).toBeLessThanOrEqual(8);
    expect(Math.abs(after.section - before.section)).toBeLessThanOrEqual(8);
});

test("both new guides fit 390 and 1280 in light and dark modes, serve their covers and pass accessibility", async ({
    page,
    request,
}) => {
    test.slow();
    for (const guide of [imbalanceGuide, changesGuide]) {
        const cover = await request.get(guide.cover!.url);
        expect(cover.status(), guide.cover!.url).toBe(200);
        expect(cover.headers()["content-type"]).toContain("image/png");
        const png = await cover.body();
        expect([png.readUInt32BE(16), png.readUInt32BE(20)]).toEqual([
            1200, 630,
        ]);
    }

    for (const scheme of ["light", "dark"] as const) {
        await page.emulateMedia({ colorScheme: scheme });
        for (const width of [390, 1280]) {
            await page.setViewportSize({ width, height: 844 });
            for (const path of [imbalanceGuide.path, changesGuide.path]) {
                await page.goto(path);
                expect(
                    await page.evaluate(
                        () =>
                            document.documentElement.scrollWidth <=
                            window.innerWidth,
                    ),
                    `${scheme} ${path} at ${width}`,
                ).toBe(true);
                expect(
                    await accessibilityViolations(page),
                    `${scheme} ${path} at ${width}`,
                ).toEqual([]);
            }
        }
    }

    // Cross-guide section link lands on the target heading
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(changesGuide.path);
    await page.getByRole("link", { name: "KÜPST oranları" }).click();
    await expect(page).toHaveURL("/tr/rehber/kupst-nedir/#oranlar");
    await expect(page.locator("#oranlar h2")).toBeInViewport();

    // Public IndexNow key is served at /indexnow-key.txt
    const keyRes = await request.get("/indexnow-key.txt");
    expect(keyRes.status()).toBe(200);
    expect((await keyRes.text()).trim()).toMatch(/^[0-9a-f]{32}$/);
});

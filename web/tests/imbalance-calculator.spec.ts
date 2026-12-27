import { yearView } from "../src/features/public-site/instruments/imbalance/model";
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

const openSettings = (page: import("@playwright/test").Page) =>
    page.getByText("Diğer ayarlar").click();
const stale = (page: import("@playwright/test").Page) =>
    page.locator('#hesapla form[data-stale="true"]');

test("the imbalance calculator shows the worked example, updates live and keeps the result in view at 390 px", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(imbalanceGuide.path);

    await expect(page).toHaveTitle(
        "Enerji dengesizliği maliyeti hesaplama | Pyracast",
    );
    const answer = page.locator("main header p").first();
    await expect(answer).toContainText(/1\.884\sTL.*192\sTL/);
    const fixed = await answer.innerText();

    const form = page.getByRole("form", {
        name: "Kendi saatinizin dengesizlik tutarını hesaplayın",
    });
    await form
        .getByRole("button", { name: "Sistem açığı · 10 Aralık" })
        .click();
    await form.getByText("Hesap adımları").click();
    const output = form.getByRole("status", { name: "Net dengesizlik kaybı" });
    await expect(output).toHaveText(/^1\.884\sTL$/);
    await expect(form).toContainText("EPİAŞ keser");
    await expect(form).toContainText(/6\.784,00\sTL/);
    await expect(form).toContainText(/4\.900,00\sTL/);

    // Switch to worked example 2: positive imbalance in surplus system
    await form.getByLabel("Net üretim (MWh)").fill("11");
    await form.getByLabel("PTF (TL/MWh)").fill("2750");
    await form.getByLabel("SMF (TL/MWh)").fill("900");
    await form.getByLabel("Sistem yönü").selectOption("surplus");
    await expect(output).toHaveText(/^1\.904\sTL$/);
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
    await expect(output).toHaveText(/^106\sTL$/);

    // Switch to negative imbalance at 4,500 TL/MWh ceiling in December: 5% ceiling step applies
    await form.getByLabel("Net üretim (MWh)").fill("8");
    await form.getByLabel("PTF (TL/MWh)").fill("4500");
    await form.getByLabel("SMF (TL/MWh)").fill("4500");
    await form.getByLabel("Sistem yönü").selectOption("deficit");
    await expect(output).toHaveText(/^1\.017\sTL$/);
    await expect(
        form.getByRole("table", { name: "Dengesizlik hesabı" }),
    ).toContainText("4.725");

    await openSettings(page);
    // Switch date to 2 January 2027: ceiling step drops and steps explain why in one line
    await form.getByLabel("Tarih").fill("2027-01-02");
    await expect(output).toHaveText(/^540\sTL$/);
    await expect(form).toContainText(
        "taban, ucuz saat borcu ve tavan artışı yok",
    );

    // Zero-price surplus in January 2027 drops debt and explains why in one line
    await form.getByLabel("Satış (MWh)").fill("15");
    await form.getByLabel("Net üretim (MWh)").fill("17");
    await form.getByLabel("PTF (TL/MWh)").fill("0");
    await form.getByLabel("SMF (TL/MWh)").fill("0");
    await form.getByLabel("Sistem yönü").selectOption("surplus");
    await expect(form).toContainText("EPİAŞ öder");
    await expect(output).toHaveText(/^0\sTL$/);
    await expect(form).toContainText("Uç fiyatlarda uygulama kesinleşmedi.");
    await expect(answer).toHaveText(fixed);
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
    await form
        .getByRole("button", { name: "Sistem açığı · 10 Aralık" })
        .click();
    await form.getByLabel("Satış (MWh)").fill("50");
    await form.getByLabel("Net üretim (MWh)").fill("46");
    await form.getByLabel("PTF (TL/MWh)").fill("2700");
    await form.getByLabel("SMF (TL/MWh)").fill("3800");
    await openSettings(page);
    await form.getByLabel("Dengeden sorumlu grupta (DSG)").check();

    await form.getByLabel("Tarih").fill("2026-12-26");
    const output = form.getByRole("status", { name: "Grup dışı net kayıp" });
    await expect(output).toHaveText(/^1\.992\sTL$/);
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
    const loss = form.getByRole("status", { name: "Net dengesizlik kaybı" });
    const height = () =>
        page.evaluate(() => document.documentElement.scrollHeight);
    const before = await height();
    await ptf.fill("2.500");
    await expect(ptf).toHaveAccessibleDescription(/Nokta binlik mi/);
    await expect(stale(page)).toBeVisible();
    await expect(loss).toHaveText("1.884 TL");
    expect(Math.abs((await height()) - before)).toBeLessThan(60);

    await ptf.fill("5000");
    await expect(ptf).toHaveAccessibleDescription(
        /0\sTL\/MWh ile 4\.500\sTL\/MWh/,
    );
    await expect(stale(page)).toBeVisible();
    await ptf.fill("2450");
    await expect(stale(page)).toHaveCount(0);

    await openSettings(page);
    const day = form.getByLabel("Tarih");
    await day.fill("2028-01-01");
    await expect(day).toHaveAccessibleDescription(
        /4 Nisan 2026 – 31 Aralık 2027/,
    );
    await expect(stale(page)).toBeVisible();
    await expect(loss).toHaveText("1.884 TL");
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
    await expect(plainPage.locator("#hesapla")).toContainText("Örnek hesap", {
        useInnerText: true,
    });
    const loss = (p: typeof page) =>
        p.getByRole("status", { name: "Net dengesizlik kaybı" });
    await expect(loss(plainPage)).toHaveText(/^1\.884\sTL$/);
    await expect(
        plainPage.locator(
            "#hesapla :is(input, select, textarea,button):visible",
        ),
    ).toHaveCount(0);
    const before = (await loss(plainPage).boundingBox())!.y;
    await plainPage.getByText("Hesap adımları").click();
    await expect(
        plainPage.getByRole("table", { name: "KÜPST hesabı" }),
    ).toContainText(/192,00\sTL/);
    await plain.close();
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(imbalanceGuide.path);
    await expect(page.getByLabel("Satış (MWh)")).toBeEditable();
    expect(
        Math.abs((await loss(page).boundingBox())!.y - before),
    ).toBeLessThanOrEqual(8);
});

test("the contents menu still reaches the original imbalance anchors", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(imbalanceGuide.path);
    const menu = page.getByRole("navigation", { name: "Rehber menüsü" });
    for (const id of [
        "ne-degisiyor",
        "dsg-kim-tasir",
        "kupst-farki",
        "nasil-hesaplanir",
        "hesapla",
    ]) {
        await menu.getByText("İçindekiler").click();
        await menu.locator('a[href="#' + id + '"]').click();
        await expect(page.locator("#" + id + " h2")).toBeInViewport();
    }
});

test("matching production cancels both bills and a group can cover a small difference", async ({
    page,
}) => {
    await page.goto(imbalanceGuide.path);
    await page
        .getByRole("button", { name: "Sistem açığı · 10 Aralık" })
        .click();
    const produced = page.getByLabel("Net üretim (MWh)");
    await produced.fill("10");
    await expect(page.getByText(/Satışla üretim eşit/)).toBeVisible();
    const form = page.getByRole("form", { name: /Kendi saatinizin/ });
    await form.evaluate((element) =>
        (element as HTMLFormElement).requestSubmit(),
    );
    await expect(produced).toHaveValue("10");
    await expect(
        page.getByRole("status", { name: "KÜPST", exact: true }),
    ).toHaveText("0 TL");
    await produced.fill("9,7");
    await openSettings(page);
    await page.getByLabel("Dengeden sorumlu grupta (DSG)").check();
    await expect(
        page.getByRole("status", { name: "Grup dışı net kayıp" }),
    ).toHaveText("0 TL");
    await page.getByText("Hesap adımları").click();
    await expect(page.getByRole("row", { name: /DSG içinde/ })).toContainText(
        "0,3 MWh",
    );
    await produced.fill("-1");
    await expect(
        page.getByRole("status", { name: "Grup dışı net kayıp" }),
    ).toHaveText("9.843,90 TL");
});

const readerCase = (change: Record<string, string>) =>
    "#case=" +
    new URLSearchParams({
        day: "2026-12-10",
        hour: "12",
        plant: "licensed",
        faults: "0",
        direction: "deficit",
        group: "0",
        linked: "1",
        plan: "10",
        soldMwh: "10",
        producedMwh: "8",
        dayAheadPrice: "2450",
        systemMarginalPrice: "3200",
        ...change,
    }).toString();

test("the two prices decide the system direction, also against a shared link", async ({
    page,
}) => {
    await page.goto(
        imbalanceGuide.path + readerCase({ direction: "balanced" }),
        { waitUntil: "networkidle" },
    );
    await expect(
        page.getByRole("status", { name: "Net dengesizlik kaybı" }),
    ).toHaveText(/^1\.884\sTL$/);
    await expect(page.getByLabel("Sistem yönü")).toHaveValue("deficit");
    await page.getByLabel("SMF (TL/MWh)").fill("900");
    await expect(page.getByLabel("Sistem yönü")).toHaveValue("surplus");
});

test("an unlicensed plant is asked for its production alone", async ({
    page,
}) => {
    await page.goto(
        imbalanceGuide.path + readerCase({ plant: "unlicensedTransmission" }),
    );
    const produced = page.getByLabel("Üretim (MWh)", { exact: true });
    await expect(produced).toHaveValue("8");
    await expect(page.getByLabel("Net üretim (MWh)")).toHaveCount(0);
    await expect(
        page.getByRole("status", { name: "KÜPST", exact: true }),
    ).toHaveText("0 TL");
    await produced.fill("-1");
    await expect(produced).toHaveAccessibleDescription(/sıfırdan küçük/);
});

test("the result says which hours it does not cover", async ({ page }) => {
    await page.goto(imbalanceGuide.path + readerCase({ producedMwh: "20" }));
    const scope = page.getByText(
        /Dengeleme talimatı ve frekans hizmeti olmayan saatler içindir/,
    );
    await expect(scope).toBeVisible();
    await expect(scope).not.toContainText("çekişi");
    await page.goto("about:blank");
    await page.goto(
        imbalanceGuide.path + readerCase({ producedMwh: "9", group: "1" }),
    );
    await expect(scope).toContainText(
        "Grup hesabı, şebekeden çekişi olmayan santral içindir.",
    );
});

test("the comparison follows the delivery day at the new year", () => {
    expect(yearView("2026-12-31").initialDay).toBe("2026-12-10");
    expect(yearView("2027-01-01").initialDay).toBe("2027-01-01");
    expect(yearView("2028-01-01").initialDay).toBe("2028-01-01");
});

test("the sun and plan controls recalculate both bills independently", async ({
    page,
}) => {
    await page.goto(imbalanceGuide.path);
    await page
        .getByRole("button", { name: "Sistem açığı · 10 Aralık" })
        .click();
    const loss = page.getByRole("status", { name: "Net dengesizlik kaybı" });
    const cost = page.getByRole("status", { name: "KÜPST", exact: true });
    await openSettings(page);
    const plan = page.getByLabel("KGÜP (MWh)");
    await plan.fill("8");
    await expect(cost).toHaveText("0 TL");
    await expect(loss).toHaveText("1.884 TL");
    await page.getByLabel("KGÜP satışla aynı").check();
    await expect(cost).toHaveText("192 TL");
    await page.getByLabel(/Bu ay birimde/).check();
    await expect(cost).toHaveText("307,20 TL");
    const kind = page.getByLabel("KÜPST için santral türü");
    await kind.selectOption("storage");
    await expect(cost).toHaveText("480 TL");
    await kind.selectOption("unlicensedTransmission");
    await expect(cost).toHaveText("0 TL");
    await kind.selectOption("unlicensedDistribution");
    await expect(page.getByText(/Tek santral için/)).toBeVisible();
    // A plant that cannot sell is told neither a loss nor a correction.
    await expect(loss).toHaveCount(0);
    await expect(
        page.getByText(/satışı yapan tedarik şirketine/),
    ).toBeVisible();
    await expect(
        page.getByRole("slider", { name: "Düzeltme saati" }),
    ).toHaveCount(0);
    await expect(
        page.locator("#hesapla form").getByText(/1 MWh eksik/),
    ).toHaveCount(0);
    await expect(page.getByLabel("Satış (MWh)")).toHaveCount(0);
    await page.getByLabel("Plan (MWh)").fill("20");
    await expect(cost).not.toHaveText("0 TL");
    await page.getByLabel("Plan (MWh)").fill("10");
    await kind.selectOption("licensed");
    await page.getByRole("button", { name: /Tavan fiyat/ }).click();
    await expect(loss).toHaveText("1.017 TL");
    // The other year stands beside the figure; the hour keeps its own day.
    const compare = page.getByRole("button", { name: "2027'ye bak" });
    await compare.click();
    await expect(
        page.getByRole("status").filter({ hasText: "formülüyle" }),
    ).toContainText("2027 formülüyle: dengesizlik 540 TL");
    await expect(loss).toHaveText("1.017 TL");
    await expect(page.getByLabel("Tarih")).toHaveValue("2026-12-10");
    await compare.click();
    await page.getByLabel("Tarih").fill("2027-01-02");
    await page.getByRole("button", { name: "2026'yla karşılaştır" }).click();
    await expect(
        page.getByRole("status").filter({ hasText: "formülüyle" }),
    ).toContainText("2026 formülüyle: dengesizlik 1.017 TL");
    await page.getByRole("button", { name: /20 Aralık/ }).click();
    await page
        .getByRole("button", { name: /Enerji fazlası, 1 MWh fazla/ })
        .click();
    await expect(loss).toHaveText("106 TL");
    // An hour the market cannot have is never built.
    await page.getByRole("button", { name: /13 Aralık/ }).click();
    await page.getByLabel("Sistem yönü").selectOption("deficit");
    await expect(page.getByLabel("SMF (TL/MWh)")).toHaveValue(
        await page.getByLabel("PTF (TL/MWh)").inputValue(),
    );
    await page.getByRole("button", { name: /20 Aralık/ }).click();
    await page
        .getByRole("button", { name: /Enerji fazlası, 1 MWh fazla/ })
        .click();
    await page.getByRole("button", { name: /Dengede, 1 MWh eksik/ }).click();
    await expect(loss).toHaveText("103 TL");
    await page.getByLabel("Tarih").fill("2026-10-31");
    await expect(cost).toHaveText("—");
    await page.getByText("Hesap adımları").click();
    await expect(
        page.getByText(/1 Kasım 2026 ve sonrasındaki KÜPST/),
    ).toBeVisible();
    await plan.fill("-1");
    await expect(plan).toHaveAccessibleDescription(/pozitif/);
});

test("the correction clock closes trades and plans separately and loads a historical hour", async ({
    page,
}) => {
    await page.goto(imbalanceGuide.path);
    await page
        .getByRole("button", { name: "Sistem açığı · 10 Aralık" })
        .click();
    const clock = page.getByRole("slider", { name: "Düzeltme saati" });
    await clock.scrollIntoViewIfNeeded();
    await page.getByRole("checkbox", { name: "KGÜP kilitli" }).check();
    await expect(
        page.getByText(/GİP için 20 dk kalırdı. KGÜP kilitli/),
    ).toBeVisible();
    await page.getByRole("checkbox", { name: "KGÜP kilitli" }).uncheck();
    await clock.press("Home");
    for (let i = 0; i < 5; i++) await clock.press("PageUp");
    await expect(
        page.getByText(/GİP kapanmış olurdu. KGÜP için 30 dk kalırdı/),
    ).toBeVisible();
    await clock.press("End");
    await expect(
        page.getByText(/GİP kapanmış olurdu. KGÜP kapanmış olurdu/),
    ).toBeVisible();
    await page.getByText("Eksik mi pahalı, fazla mı?").scrollIntoViewIfNeeded();
    await expect(
        page.getByText(/28 gün eksik.*22 gün fazla.*1 gün/),
    ).toBeVisible();
    await page.getByLabel("Aynı hata, başka saat").selectOption("8");
    await page
        .getByRole("slider", { name: "Karşılaştırma günü" })
        .press("Home");
    await page.getByText("51 günün tablosu").click();
    await expect(
        page
            .locator("#hesapla")
            .getByRole("table", { name: "Günlere göre kayıp" })
            .getByRole("row"),
    ).toHaveCount(52);
    await page.getByRole("button", { name: /Bu saatle hesapla/ }).click();
    await openSettings(page);
    await expect(page.getByLabel("Tarih")).toHaveValue("2026-11-01");
    await expect(page.getByLabel("PTF (TL/MWh)")).toHaveValue("2999,99");
    await page
        .getByRole("combobox", { name: "Saat", exact: true })
        .selectOption("0");
    await expect(clock).toHaveAttribute("aria-valuetext", "00:00");
    await clock.press("Home");
    await expect(clock).toHaveAttribute("aria-valuetext", "22:00");
});

test("a copied case restores valid values only and the summary includes both amounts", async ({
    page,
    context,
}) => {
    await context.grantPermissions(["clipboard-read", "clipboard-write"]);
    await page.goto(imbalanceGuide.path);
    await page.getByRole("button", { name: /13 Aralık/ }).click();
    await page.getByLabel("Net üretim (MWh)").fill("11,5");
    const read = () => page.evaluate(() => navigator.clipboard.readText());
    await page.getByText("Özeti kopyala").click();
    await expect.poll(read).toMatch(/2\.856,00\sTL.*96,25\sTL/s);
    await page.getByText("Bağlantıyı kopyala").click();
    await expect.poll(read).toContain("#case=");
    const url = await read();
    await page.goto(url);
    await page.reload();
    const input = page.getByLabel("Net üretim (MWh)");
    await expect(input).toHaveValue("11,5");
    for (const invalid of [
        url.replace("hour=12", "hour=25"),
        url.replace("hour=12", "hour=-1"),
        url.split("&")[0]!,
    ]) {
        await page.goto(invalid);
        await expect(input).toHaveValue("8");
    }
});

test.describe("sun on a narrow screen", () => {
    test.use({ hasTouch: true, reducedMotion: "reduce" });
    test("touch and keyboard move production without touching flag labels", async ({
        page,
    }) => {
        await page.goto(imbalanceGuide.path);
        await page
            .getByRole("button", { name: "Sistem açığı · 10 Aralık" })
            .click();
        const range = page.getByRole("slider", { name: "Üretimi değiştir" });
        await range.press("ArrowRight");
        await expect(page.getByLabel("Net üretim (MWh)")).toHaveValue("8,1");
        await expect(range).toHaveCSS("touch-action", "pan-y");
        const box = (await range.boundingBox())!;
        await range.tap({ position: { x: Math.round(box.width / 4), y: 50 } });
        expect(Number(await range.inputValue())).toBeCloseTo(4, 0);
        for (const width of [390, 320]) {
            await page.setViewportSize({ width, height: 844 });
            for (const value of ["9,7", "11,5", "12,1"]) {
                await page.getByLabel("Net üretim (MWh)").fill(value);
                const sun = page
                    .locator("#hesapla svg text")
                    .filter({ hasText: "Üretim" });
                const box = (await sun.boundingBox())!;
                expect(box.x).toBeGreaterThanOrEqual(0);
                expect(box.x + box.width).toBeLessThanOrEqual(width);
                for (const name of ["KGÜP", "Satış"]) {
                    const flag = page
                        .locator("#hesapla svg text")
                        .filter({ hasText: name });
                    expect(box.y + box.height).toBeLessThan(
                        (await flag.boundingBox())!.y,
                    );
                }
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBe(width);
            }
        }
        await range.press("Home");
        await range.press("End");
        await expect(range).toHaveValue("16");
    });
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
    await expect(page).toHaveURL("/tr/hesapla/kupst/#oranlar");
    await expect(page.locator("#oranlar h2")).toBeInViewport();

    // Public IndexNow key is served at /indexnow-key.txt
    const keyRes = await request.get("/indexnow-key.txt");
    expect(keyRes.status()).toBe(200);
    expect((await keyRes.text()).trim()).toMatch(/^[0-9a-f]{32}$/);
});

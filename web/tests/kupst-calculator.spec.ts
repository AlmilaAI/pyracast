import type { Locator, Page } from "@playwright/test";
import { test, expect } from "./support/test";
import { readBundle } from "../src/lib/content/store";
import { marketPages } from "../src/lib/public-metadata";
import {
    priceHandle,
    scaleTop,
    share,
} from "../src/features/public-site/instruments/money-scale";

const bundle = readBundle();
const guide = bundle.articles.find((a) => a.meta.slug === "kupst-nedir")!.meta;
const { guideIndex } = marketPages;
const instrument = (page: Page) =>
    page.getByRole("form", { name: "KÜPST hesaplama bilgileri" });
const field = (page: Page, name: string) =>
    instrument(page).getByRole("textbox", { name, exact: true });
const result = (page: Page) => page.locator("#tutar output");
const caption = (page: Page) => page.locator("#tutar p");
const hours = (page: Page) =>
    instrument(page).getByRole("combobox", { name: "Saat", exact: true });
const column = (page: Page, hour: string) =>
    instrument(page).getByRole("button", {
        name: new RegExp(`^(?:Saat|Satır) ${hour}(?:\\D|$)`),
    });
const cloud = (page: Page) =>
    instrument(page).getByRole("slider", { name: "Bulutu sürükleyin" });
const press = (page: Page, name: string) =>
    page.getByRole("button", { name, exact: true }).click();
const fold = (page: Page, name: string) =>
    instrument(page).locator("summary", { hasText: name }).click();
const settings = "Değiştir";
const assumptions = (page: Page) =>
    instrument(page).locator("summary", { hasText: settings });
const paste = "24 saatinizi yapıştırın";
const sum = (page: Page) => page.locator('[data-part="sum"]');

// The visible part of a column's money bar, in pixels.
const barHeight = (bar: Locator) =>
    bar
        .locator('[aria-hidden="true"] > span')
        .last()
        .evaluate((clip) => {
            const paid = clip.querySelector("i")!.getBoundingClientRect();
            return paid.bottom - clip.getBoundingClientRect().top;
        });

const samplePrices =
    /Örnek fiyatlar \(10 Aralık 2026\): PTF\s2\.450 · SMF\s3\.200\sTL\/MWh/;
const december = "PTF için 0 ile 4.500 TL/MWh arasında";
const january = "PTF için 0 ile 7.500 TL/MWh arasında";
for (const [instant, day, limit] of [
    ["2026-12-31T23:55:00+03:00", "2026-12-10", december],
    ["2027-01-01T00:05:00+03:00", "2027-01-01", january],
    ["2027-01-01T12:35:00+03:00", "2027-01-01", january],
    ["2027-01-02T10:00:00+03:00", "2027-01-02", january],
    ["2027-01-03T10:00:00+03:00", "2027-01-03", january],
    ["2028-02-29T12:00:00+03:00", "2027-12-31", january],
] as const)
    test(`opened at ${instant} the calculator shows ${day} and its rules, and a chosen day brings its own`, async ({
        page,
    }) => {
        await page.clock.setFixedTime(new Date(instant));
        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto(guide.path);
        const form = instrument(page);
        const date = form.getByLabel("Tarih");
        const ptf = field(page, "Gün öncesi fiyatı (PTF, TL/MWh)");
        await expect(result(page)).toHaveText(/^192,00\sTL$/);
        await expect(form.getByText("Örnek", { exact: true })).toBeVisible();
        const { height } = (await assumptions(page).boundingBox())!;
        await fold(page, settings);
        await expect(date).toHaveValue(day);
        const own = day === "2026-12-10";
        await expect(assumptions(page)).toContainText(
            own
                ? /10 Aralık 2026 · Gün öncesi fiyatı \(PTF\)\s2\.450/
                : samplePrices,
        );
        expect(height).toBeLessThan(70);
        await expect(form.getByText("Bu günün fiyatı burada yok")).toHaveCount(
            own ? 0 : 1,
        );
        await ptf.fill("9000");
        await expect(ptf).toHaveAccessibleDescription(new RegExp(limit));

        for (const [chosen, price, allowed] of [
            ["2026-12-15", "2555,05", december],
            ["2026-12-31", "2450", december],
            ["2027-01-05", "2450", january],
        ] as const) {
            await press(page, "Planda yoktu");
            await date.fill(chosen);
            await expect(ptf).toHaveValue(price);
            await expect(assumptions(page)).toContainText(
                price === "2450" ? samplePrices : /15 Aralık 2026 · Gün öncesi/,
            );
            await ptf.fill("9000");
            await expect(ptf).toHaveAccessibleDescription(new RegExp(allowed));
        }
    });

test("a shared December hour keeps its day, prices and rules in January", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2027-01-02T10:00:00+03:00"));
    await page.goto(
        guide.path +
            "#case=day=2026-12-15&hour=12&kind=licensed&faults=0&plan=10&actual=8&ptf=2555,05&smf=3494",
    );
    await expect(result(page)).toHaveText(/^209,64\sTL$/);
    await fold(page, settings);
    await expect(instrument(page).getByLabel("Tarih")).toHaveValue(
        "2026-12-15",
    );
    const ptf = field(page, "Gün öncesi fiyatı (PTF, TL/MWh)");
    await ptf.fill("9000");
    await expect(ptf).toHaveAccessibleDescription(new RegExp(december));
});

test("a shared or chosen day stays when the year changes, only the page's own day moves", async ({
    page,
    context,
}) => {
    await context.grantPermissions(["clipboard-read", "clipboard-write"]);
    const form = instrument(page);
    const date = form.getByLabel("Tarih");
    const at = (instant: string) => page.clock.setFixedTime(new Date(instant));
    const copyLink = async () => {
        await fold(page, "Paylaş");
        await form.getByRole("button", { name: "Bağlantıyı kopyala" }).click();
        await expect(form).toContainText("Kopyalandı");
        return page.evaluate(() => navigator.clipboard.readText());
    };
    await at("2026-12-31T23:50:00+03:00");
    await page.goto(guide.path);
    const december = await copyLink();
    expect(december).toContain("day=2026-12-10");
    // Opened before midnight and used after it.
    await page.goto("about:blank");
    await page.goto(december);
    await expect(date).toBeEnabled();
    await expect(date).toHaveValue("2026-12-10");
    await at("2027-01-01T00:10:00+03:00");
    await press(page, "Gelmedi");
    await expect(caption(page)).toContainText(/304,02\sTL/);
    await expect(date).toHaveValue("2026-12-10");
    // Opened days later.
    await at("2027-01-05T10:00:00+03:00");
    await page.goto("about:blank");
    await page.goto(december);
    await expect(date).toHaveValue("2026-12-10");
    await expect(form.getByText("Örnek", { exact: true })).toBeVisible();

    await page.goto("about:blank");
    await at("2027-01-01T10:00:00+03:00");
    await page.goto(guide.path);
    await expect(date).toHaveValue("2027-01-01");
    const january = await copyLink();
    await at("2027-01-05T10:00:00+03:00");
    await press(page, "Gelmedi");
    await expect(date).toHaveValue("2027-01-05");
    await page.goto("about:blank");
    await page.goto(january);
    await expect(date).toHaveValue("2027-01-01");
    await expect(form.getByText("Örnek", { exact: true })).toBeVisible();
    await expect(assumptions(page)).toContainText(samplePrices);
    await expect(result(page)).toHaveText(/^192,00\sTL$/);

    await page.goto("about:blank");
    await at("2026-12-31T23:50:00+03:00");
    await page.goto(guide.path);
    await fold(page, settings);
    await date.fill("2026-12-15");
    await expect(assumptions(page)).toContainText("15 Aralık 2026");
    await date.fill("2026-12-10");
    await expect(assumptions(page)).toContainText("10 Aralık 2026");
    await at("2027-01-01T00:10:00+03:00");
    await form.getByLabel("Santral türü").selectOption("storage");
    await expect(assumptions(page)).toContainText(
        /10 Aralık 2026 · Gün öncesi fiyatı \(PTF\)\s2\.450.*Depolamalı GES/,
    );
    await expect(date).toHaveValue("2026-12-10");
});

test("a pasted day drops the prices of the day it leaves", async ({ page }) => {
    await page.goto(guide.path);
    await fold(page, settings);
    await fold(page, paste);
    const form = instrument(page);
    const date = form.getByLabel("Tarih");
    const ptf = field(page, "Gün öncesi fiyatı (PTF, TL/MWh)");
    const plan = field(page, "Planladığınız üretim (MWh)");
    const sheet = form.getByLabel(/Plan ve üretim/);
    await date.fill("2026-12-15");
    await expect(ptf).toHaveValue("2555,05");
    await sheet.fill(
        Array.from({ length: 24 }, (_, hour) =>
            hour === 12 ? "10;8" : "0;0",
        ).join("\n"),
    );
    await expect(result(page)).toHaveText(/^209,64\sTL$/);

    await date.fill("2027-01-03");
    await expect(assumptions(page)).toContainText("3 Ocak 2027 · fiyat eksik");
    await expect(ptf).toHaveValue("");
    await expect(sheet).toHaveAccessibleDescription(
        /^Bu gün için kayıtlı fiyat yok/,
    );
    await date.fill("2026-12-15");
    await expect(result(page)).toHaveText(/^209,64\sTL$/);
    await expect(sheet).not.toHaveAccessibleDescription(/kayıtlı fiyat yok/);
    // The night has no recorded price, and none is not zero.
    await hours(page).selectOption("8");
    await date.fill("2027-01-03");
    await expect(ptf).toHaveValue("");
    await plan.fill("11");
    await expect(result(page)).toHaveText("—");
    await expect(caption(page)).toContainText("PTF ve SMF'yi girin.");
});

test("a pasted text is read again under the limits of another day or plant", async ({
    page,
}) => {
    await page.goto(guide.path);
    await fold(page, settings);
    await fold(page, paste);
    const form = instrument(page);
    const date = form.getByLabel("Tarih");
    const sheet = form.getByLabel(/Plan ve üretim/);
    await sheet.fill("10;8;6200;5000");
    await expect(sheet).toHaveAccessibleDescription(
        /1\. satır: PTF için 0 ile 4\.500/,
    );
    await expect(result(page)).toHaveText("—");
    await date.fill("2027-01-05");
    await expect(result(page)).toHaveText(/^372,00\sTL$/);
    await expect(sheet).not.toHaveAccessibleDescription(/PTF için/);
    await date.fill("2026-12-20");
    await expect(result(page)).toHaveText("—");
    await expect(sheet).toHaveAccessibleDescription(
        /1\. satır: PTF için 0 ile 4\.500/,
    );

    const kind = form.getByLabel("Santral türü");
    await kind.selectOption("unlicensedTransmission");
    await sheet.fill("10;-1;2000;1000");
    await expect(sheet).toHaveAccessibleDescription(/sıfırdan küçük olamaz/);
    await expect(result(page)).toHaveText("—");
    await kind.selectOption("licensed");
    await expect(sheet).not.toHaveAccessibleDescription(/sıfırdan küçük/);
    await expect(result(page)).not.toHaveText("—");
    // The reader's own hour stays in front when only its day changes.
    await field(page, "Planladığınız üretim (MWh)").fill("11");
    await date.fill("2027-01-05");
    await expect(assumptions(page)).toContainText("5 Ocak 2027");
    await expect(page.locator("#tutar")).toContainText("00:00–01:00");
    await expect(caption(page)).toContainText("Fiyat eksik");
});

test("borrowed example prices are named in the pasted day and in the copied summary", async ({
    page,
    context,
}) => {
    await context.grantPermissions(["clipboard-read", "clipboard-write"]);
    await page.clock.setFixedTime(new Date("2027-01-02T10:00:00+03:00"));
    await page.goto(guide.path);
    const form = instrument(page);
    await fold(page, "Paylaş");
    await form.getByRole("button", { name: "Özeti kopyala" }).click();
    await expect
        .poll(() => page.evaluate(() => navigator.clipboard.readText()))
        .toMatch(/2 Ocak 2027[^]*\(örnek fiyat, 10 Aralık 2026\)/);
    await fold(page, paste);
    await field(page, "Plan ve üretim (isteğe bağlı: PTF, SMF)").fill(
        Array.from({ length: 24 }, (_, hour) =>
            hour === 12 ? "10;8" : "0;0",
        ).join("\n"),
    );
    await expect(form).toContainText(
        "PTF ve SMF, örnek olarak 10 Aralık 2026 gününün 08:00–17:00 kayıtlarından alındı.",
    );
    await expect(assumptions(page)).toContainText(
        "2 Ocak 2027 · Örnek fiyatlar (10 Aralık 2026) · ",
    );
    await expect(result(page)).toHaveText(/^192,00\sTL$/);
});

test("example prices above a day's own limit are asked for instead", async ({
    page,
}) => {
    await page.goto(guide.path);
    await fold(page, settings);
    await instrument(page).getByLabel("Tarih").fill("2025-06-01");
    await expect(assumptions(page)).toContainText("fiyat eksik");
    await expect(caption(page)).toContainText("PTF ve SMF'yi girin.");
});

test("money scales share their step until a larger amount needs the next one", () => {
    expect([0, 45, 200].map((top) => scaleTop(top, 200))).toEqual([
        200, 200, 200,
    ]);
    expect(
        [201, 301, 601, 1000, 1001, 62001].map((top) => scaleTop(top, 200)),
    ).toEqual([300, 600, 1000, 1000, 2000, 100000]);
    expect([-5, 45, 90, 500].map((amount) => share(amount, 200))).toEqual([
        0, 0.225, 0.45, 1,
    ]);
});

test("the cloud decides which hours cost and nothing is charged when it keeps to the plan", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(guide.path);
    const form = instrument(page);
    await expect(result(page)).toHaveText(/^192,00\sTL$/);
    await expect(caption(page)).toHaveText(/^Günün toplamı 253,94\sTL$/);
    await expect(assumptions(page)).toContainText(
        /10 Aralık 2026 · Gün öncesi fiyatı \(PTF\)\s2\.450 · Sistem fiyatı \(SMF\)\s3\.200\sTL\/MWh · Lisanslı GES/,
    );
    await expect(assumptions(page)).not.toContainText("satış = plan");
    await expect(column(page, "12")).toHaveAttribute("aria-pressed", "true");
    await expect(form).toContainText("bulut geldi");

    await press(page, "Geç geldi");
    await expect(caption(page)).toContainText(/532,46\sTL/);
    await expect(form).toContainText("bulut öğleden sonra geldi");
    await expect(column(page, "11")).toHaveAccessibleName(/154,76/);
    // The amount follows the cloud to the hour it now costs most.
    await expect(column(page, "14")).toHaveAttribute("aria-pressed", "true");
    await expect(result(page)).toHaveText(/^213,17\sTL$/);
    await expect(field(page, "Gerçekleşen net üretim (MWh)")).toHaveValue(
        "7,4",
    );
    for (let i = 0; i < 25; i++) await cloud(page).press("ArrowLeft");
    await expect(cloud(page)).toHaveValue("11.5");
    await expect(form).toContainText("Fazla da eksik de ücretli");
    for (let i = 0; i < 10; i++) await cloud(page).press("ArrowLeft");
    await expect(caption(page)).toContainText(/Günün toplamı 0,00\sTL/);
    await expect(form).toContainText("Fark tolerans içinde kaldı");

    await press(page, "Gelmedi");
    await expect(caption(page)).toContainText(/304,02\sTL/);
    await expect(field(page, "Planladığınız üretim (MWh)")).toHaveValue("8");
    await expect(field(page, "Gerçekleşen net üretim (MWh)")).toHaveValue("10");
    await expect(form).toContainText("Fazla üretim de ücretli");
});

test("twice the money hangs twice as far and an example cannot erase the reader's hour", async ({
    page,
}) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto(guide.path);
    await field(page, "Gerçekleşen net üretim (MWh)").fill("8,6");
    await expect(result(page)).toHaveText(/^96,00\sTL$/);
    const single = await barHeight(column(page, "12"));
    await field(page, "Gerçekleşen net üretim (MWh)").fill("8");
    await expect(result(page)).toHaveText(/^192,00\sTL$/);
    await expect(instrument(page)).toContainText(
        /Üretim planın 2\sMWh altında\. 0,8\sMWh tolerans içinde, kalan 1,2\sMWh ücretli/,
    );
    expect(single).toBeGreaterThan(5);
    expect(await barHeight(column(page, "12"))).toBeCloseTo(2 * single, 0);

    await press(page, "Gelmedi");
    await expect(result(page)).not.toHaveText(/^192,00\sTL$/);
    await press(page, "Sizin saatiniz");
    await expect(result(page)).toHaveText(/^192,00\sTL$/);
    await expect(caption(page)).toHaveCount(0);
    await expect(assumptions(page)).toContainText(
        /10 Aralık 2026 · Gün öncesi fiyatı \(PTF\)\s2\.450 · Sistem fiyatı \(SMF\)\s3\.200\sTL\/MWh/,
    );
    await field(page, "Gerçekleşen net üretim (MWh)").fill("10,5");
    await expect(instrument(page)).toContainText(
        /0,5\sMWh üstünde\. Fark tolerans içinde/,
    );
    await field(page, "Gerçekleşen net üretim (MWh)").fill("10");
    await expect(instrument(page)).toContainText("Üretim planla aynı");
    // The next hour of the same day brings its own price.
    await column(page, "10").click();
    await fold(page, settings);
    await expect(field(page, "Gün öncesi fiyatı (PTF, TL/MWh)")).toHaveValue(
        "3250",
    );
});

test("the rulers of the sum lead the same hour and the page sends nothing", async ({
    page,
}) => {
    await page.goto(guide.path);
    await fold(page, settings);
    await field(page, "Gün öncesi fiyatı (PTF, TL/MWh)").fill("610,11");
    await field(page, "Sistem fiyatı (SMF, TL/MWh)").fill("1,28");
    await field(page, "Sistem fiyatı (SMF, TL/MWh)").blur();
    await page.waitForLoadState("networkidle");
    const requests: string[] = [];
    page.on("request", (request) => requests.push(request.url()));
    const formula = sum(page).locator("output");
    await expect(formula).toHaveText(
        /1,2\sMWh × 750\sTL\/MWh × %5 = 45,00\sTL/,
    );
    await expect(sum(page)).toContainText(/olmasaydı 36,61\sTL/);
    await expect(
        sum(page).getByRole("link", { name: "madde 23" }),
    ).toHaveAttribute("href", /20241217-22\.htm$/);
    const made = sum(page).getByRole("slider", { name: /Net üretim/ });
    await made.press("ArrowLeft");
    await expect(field(page, "Gerçekleşen net üretim (MWh)")).toHaveValue(
        "7,9",
    );
    await expect(formula).toHaveText(/1,3\sMWh .* = 48,75\sTL/);
    await expect(result(page)).toHaveText(/^48,75\sTL$/);
    await made.press("End");
    await expect(formula).toHaveText(/3,2\sMWh × 750/);
    const price = sum(page).getByRole("slider", { name: /PTF/ });
    await price.press("End");
    await expect(sum(page)).toContainText("En yüksek fiyat: PTF");
    await expect(sum(page)).not.toContainText("olmasaydı");
    await expect(assumptions(page)).toContainText(
        /10 Aralık 2026 · .*fiyat varsayımı/,
    );
    await field(page, "Gün öncesi fiyatı (PTF, TL/MWh)").fill("2000");
    await field(page, "Sistem fiyatı (SMF, TL/MWh)").fill("2.500,00");
    await expect(sum(page)).toContainText("En yüksek fiyat: SMF");
    await expect(formula).toHaveText(
        /3,2\sMWh × 2\.500\sTL\/MWh × %5 = 400,00/,
    );
    await field(page, "Sistem fiyatı (SMF, TL/MWh)").press("Enter");
    await expect(page).toHaveURL(guide.path);
    expect(requests).toEqual([]);
});

test("the five plants pay their own amount for the same miss", async ({
    page,
}) => {
    await page.goto(guide.path);
    const plants = page.locator("#oranlar").getByRole("button");
    await expect(plants).toHaveCount(5);
    for (const [index, amount] of [
        "192,00",
        "307,20",
        "480,00",
        "0,00",
        "0,00",
    ].entries())
        await expect(plants.nth(index)).toContainText(
            new RegExp(amount + "\\sTL"),
        );
    await expect(plants.first()).toHaveAttribute("aria-pressed", "true");
    await plants.nth(2).click();
    await expect(result(page)).toHaveText(/^480,00\sTL$/);
    await fold(page, settings);
    const kind = instrument(page).getByLabel("Santral türü");
    await expect(kind).toHaveValue("storage");
    await kind.selectOption("licensed");
    await instrument(page)
        .getByLabel(/Bu ay bu üretim biriminde en az 30 arıza kaydı var/)
        .check();
    await expect(plants.nth(1)).toHaveAttribute("aria-pressed", "true");
    await expect(result(page)).toHaveText(/^307,20\sTL$/);
    await kind.selectOption("unlicensedDistribution");
    await expect(instrument(page).getByLabel(/arıza/)).toHaveCount(0);
    await expect(field(page, "Gerçekleşen üretim (MWh)")).toBeVisible();
    await expect(
        instrument(page).getByText(/Tek santral için hesaplanmaz/),
    ).toBeVisible();
});

test("the imbalance of the example and of the reader's own hour open on their page", async ({
    page,
}) => {
    await page.goto(guide.path);
    const part = page.locator("#iki-kalem");
    await expect(part).toContainText(
        /1\.884,00\sTL.*192,00\sTL.*2\.076,00\sTL/,
    );
    await expect(part.getByRole("link", { name: /Bu saatin/ })).toHaveAttribute(
        "href",
        /day=2026-12-10&hour=12.*direction=deficit.*soldMwh=10&producedMwh=8/,
    );
    const own = part.getByRole("link", { name: /Sizin saatinizin/ });
    await expect(own).toHaveCount(0);
    await field(page, "Planladığınız üretim (MWh)").fill("12");
    await expect(own).toHaveAttribute(
        "href",
        /day=2026-12-10&hour=12.*direction=deficit.*soldMwh=12&producedMwh=8/,
    );
    await page.locator("#oranlar").getByRole("button").last().click();
    await expect(own).toHaveCount(0);
});

test("the contents menu closes on blur and reaches sections by keyboard", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(guideIndex.path);
    await page
        .getByRole("link", { name: /Planımı ne zamana kadar/ })
        .press("Enter");
    await expect(page).toHaveURL(guide.path + "#hangi-plan");
    await expect(page.locator("#hangi-plan h2")).toBeInViewport();
    await expect(field(page, "Gerçekleşen net üretim (MWh)")).toBeEditable();
    const menu = page.getByRole("navigation", { name: "Rehber menüsü" });
    const details = menu.locator("details");
    const summary = details.locator("summary");
    await summary.focus();
    await summary.press("Enter");
    await expect(details).toHaveAttribute("open", "");
    const target = details.getByRole("link", {
        name: "Aynı fark, beş santral: tolerans ve katsayı",
    });
    await target.press("Escape");
    await expect(details).not.toHaveAttribute("open", "");
    await expect(summary).toBeFocused();
    await summary.press("Enter");
    const count = await details.locator("a").count();
    for (let step = 0; step <= count; step++) await page.keyboard.press("Tab");
    await expect(details).not.toHaveAttribute("open", "");
    await summary.focus();
    await summary.press("Enter");
    await menu
        .getByRole("link", {
            name: "Aynı fark, beş santral: tolerans ve katsayı",
        })
        .press("Enter");
    await expect(page.locator("#oranlar > h2")).toBeInViewport();
    await expect(details).not.toHaveAttribute("open", "");

    await page.setViewportSize({ width: 1280, height: 900 });
    const desktop = page.getByRole("navigation", { name: "İçindekiler" });
    const section = desktop.getByRole("link", {
        name: "Planı ne zamana kadar düzeltebilirsiniz?",
    });
    await section.press("Escape");
    await expect(section).toBeFocused();
    await section.press("Enter");
    await expect(page).toHaveURL(guide.path + "#hangi-plan");
});

test("a shared hour opens as it was sent and a broken link opens the example", async ({
    page,
}) => {
    const link =
        "#case=day=2027-01-01&hour=22&plan=10&actual=8&ptf=2500&smf=400&kind=licensed&faults=1&direction=surplus";
    for (const broken of [
        "#case=kind=licensed",
        link.replace("hour=22", "hour=24"),
        link.replace("actual=8", "actual=x"),
    ]) {
        await page.goto("about:blank");
        await page.goto(guide.path + broken);
        await expect(result(page)).toHaveText(/^192,00\sTL$/);
    }
    await page.goto("about:blank");
    await page.goto(guide.path + link);
    await expect(result(page)).toHaveText(/^240,00\sTL$/);
    await expect(hours(page)).toHaveValue("22");
    await expect(column(page, "22")).toHaveAttribute("aria-pressed", "true");
    const own = page.getByRole("link", { name: /Sizin saatinizin/ });
    await expect(own).toHaveAttribute(
        "href",
        /day=2027-01-01&hour=22.*direction=surplus/,
    );
    await page.goto(
        guide.path +
            link
                .replace("ptf=2500&smf=400", "ptf=400&smf=2500")
                .replace("surplus", "deficit"),
    );
    await expect(own).toHaveAttribute("href", /direction=deficit/);
    await page.goto(
        guide.path +
            link
                .replace("ptf=2500&smf=400", "ptf=900&smf=900")
                .replace("surplus", "balanced"),
    );
    await expect(own).toHaveAttribute("href", /direction=balanced/);
    await page.goto(guide.path + link.replace("licensed", "storage"));
    await expect(result(page)).toHaveText(/^375,00\sTL$/);
    await expect(own).toHaveAttribute("href", /faults=0/);
    // A link that cannot be read leaves the page as it is.
    await page.goto(guide.path + link.replace("actual=8", "actual=x"));
    await page.goto(guide.path + "#case=kind=licensed");
    await page.goto(guide.path + link.replace("hour=22", "hour=24"));
    await expect(result(page)).toHaveText(/^375,00\sTL$/);
});

test("unclear numbers are explained without a stale total", async ({
    page,
}) => {
    await page.goto(guide.path);
    await fold(page, settings);
    const price = field(page, "Gün öncesi fiyatı (PTF, TL/MWh)");
    await price.fill("2.500");
    await expect(price).toHaveAccessibleDescription(/Nokta binlik mi/);
    await expect(page.locator("#tutar")).toHaveAttribute("data-stale", "true");
    await expect(result(page)).toHaveText("—");
    await price.fill("9007199254740992");
    await expect(price).toHaveAccessibleDescription("Sayı girin.");
    await price.fill("1.250.000");
    await expect(price).toHaveAccessibleDescription(/0 ile 4\.500/);
    await expect(result(page)).toHaveText("—");
    await price.fill("4500");
    await expect(page.locator("#tutar")).toHaveAttribute("data-stale", "false");
    const plan = field(page, "Planladığınız üretim (MWh)");
    await plan.fill("-1");
    await expect(plan).toHaveAccessibleDescription(/Net çekiş planlanan/);
    await plan.fill("0");
    await expect(result(page)).toHaveText(/^1\.800,00\sTL$/);

    const made = field(page, "Gerçekleşen net üretim (MWh)");
    await made.fill("-1");
    await expect(result(page)).toHaveText(/^225,00\sTL$/);
    const kind = instrument(page).getByLabel("Santral türü");
    await kind.selectOption("unlicensedTransmission");
    await expect(
        field(page, "Gerçekleşen üretim (MWh)"),
    ).toHaveAccessibleDescription("Üretim sıfırdan küçük olamaz.");
    await expect(result(page)).toHaveText("—");
    await expect(caption(page)).toHaveText("Üretim sıfırdan küçük olamaz.");
    await field(page, "Gerçekleşen üretim (MWh)").fill("0");
    await expect(result(page)).toHaveText(/^0,00\sTL$/);
});

test("a day brings its prices and an unknown day or hour asks for them", async ({
    page,
}) => {
    await page.goto(guide.path);
    await fold(page, settings);
    const form = instrument(page);
    const day = form.getByLabel("Tarih");
    await day.fill("2026-11-15");
    await expect(assumptions(page)).toContainText(
        /15 Kasım 2026 · Gün öncesi fiyatı \(PTF\)\s299,99/,
    );
    await expect(field(page, "Gün öncesi fiyatı (PTF, TL/MWh)")).toHaveValue(
        "299,99",
    );
    await day.fill("2024-12-31");
    await expect(day).toHaveAccessibleDescription(
        /1 Ocak 2025 – 31 Aralık 2027 arasında bir gün seçin/,
    );
    await expect(result(page)).toHaveText("—");

    // The reader's own hour never borrows the example's prices.
    await field(page, "Gerçekleşen net üretim (MWh)").fill("8,5");
    await day.fill("2027-06-21");
    await expect(result(page)).toHaveText("—");
    await expect(caption(page)).toContainText("PTF ve SMF'yi girin.");
    await expect(caption(page)).toContainText("“Değiştir”");
    await expect(assumptions(page)).toContainText("fiyat eksik");
    await expect(sum(page)).not.toContainText("En yüksek fiyat");
    await expect(form).toContainText("Bu günün fiyatı burada yok");
    await field(page, "Gerçekleşen net üretim (MWh)").fill("7");
    await expect(form).toContainText(/3\sMWh altında/);
    await field(page, "Gerçekleşen net üretim (MWh)").fill("x");
    await field(page, "Gerçekleşen net üretim (MWh)").fill("8");
    await field(page, "Gün öncesi fiyatı (PTF, TL/MWh)").fill("2500");
    await expect(result(page)).toHaveText("—");
    await field(page, "Sistem fiyatı (SMF, TL/MWh)").fill("2000");
    await expect(result(page)).toHaveText(/^150,00\sTL$/);
    // Prices the reader typed stay with the next hour.
    await hours(page).selectOption("19");
    await expect(result(page)).toHaveText(/^150,00\sTL$/);

    await press(page, "Planda yoktu");
    await hours(page).selectOption("6");
    await expect(result(page)).toHaveText("—");
    await expect(column(page, "06")).toHaveAttribute("aria-pressed", "true");
});

test("the later of two quick days wins", async ({ page }) => {
    await page.goto(guide.path);
    await page.waitForLoadState("networkidle");
    let release = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    await page.route("**/*.js*", async (route) => {
        await held;
        await route.continue();
    });
    await fold(page, settings);
    const day = instrument(page).getByLabel("Tarih");
    await day.fill("2026-11-15");
    await day.fill("2026-12-11");
    // A price typed now would be replaced by the day's own.
    const ptf = field(page, "Gün öncesi fiyatı (PTF, TL/MWh)");
    await ptf.evaluate((input) => (input as HTMLInputElement).focus());
    await expect(ptf).not.toBeFocused();
    release();
    await expect(assumptions(page)).toContainText("11 Aralık 2026");
    await expect(day).toHaveValue("2026-12-11");
    await ptf.focus();
    await expect(ptf).toBeFocused();
});

test("prices that cannot be loaded are asked for", async ({ page }) => {
    await page.goto(guide.path);
    await page.waitForLoadState("networkidle");
    await page.route("**/*.js*", (route) => route.abort());
    await fold(page, settings);
    await instrument(page).getByLabel("Tarih").fill("2026-11-15");
    await expect(assumptions(page)).toContainText("15 Kasım 2026");
    await expect(assumptions(page)).toContainText(samplePrices);
    await expect(instrument(page)).toContainText("PTF ve SMF'yi girin.");
});

test("a pasted day is drawn, added up and taken along as a table", async ({
    page,
}) => {
    await page.goto(guide.path);
    await fold(page, paste);
    const form = instrument(page);
    const sheet = field(page, "Plan ve üretim (isteğe bağlı: PTF, SMF)");
    await sheet.fill("10\t8\t600");
    await expect(sheet).toHaveAccessibleDescription(
        /^1\. satır: Her satırda 2 sütun/,
    );
    const heading = "Plan;Üretim;PTF;SMF";
    await sheet.fill(heading);
    await expect(sheet).toHaveAccessibleDescription(/^Değer girin\./);
    await sheet.fill(Array(25).fill("10;8;600;400").join("\n"));
    await expect(sheet).toHaveAccessibleDescription(
        /en fazla yirmi dört satır/,
    );
    await expect(result(page)).toHaveText("—");

    const rows = Array.from({ length: 24 }, (_, hour) =>
        hour === 9
            ? "10\t8\t600\t400"
            : hour === 6
              ? "10\t14\t600\t400"
              : "0\t0\t2.100,00\t2.000,00",
    );
    await sheet.fill([heading, ...rows.slice(0, 23)].join("\n"));
    await expect(page.locator("#tutar")).toContainText("23/24 saat");
    await expect(column(page, "7")).toHaveAttribute("aria-pressed", "true");
    await sheet.fill(rows.join("\n"));
    await expect(page.locator("#tutar")).toContainText("gününüzün toplamı");
    await expect(result(page)).toHaveText(/^165,00\sTL$/);
    await expect(caption(page)).toHaveText(/06:00–07:00: 120,00\sTL/);
    await expect(column(page, "06")).toHaveAttribute("aria-pressed", "true");
    await expect(column(page, "05")).toHaveCount(0);
    const charged = form.getByRole("listitem").getByRole("button");
    await expect(charged).toHaveCount(2);
    await expect(charged.first()).toContainText("4 MWh fazla");
    await charged.last().click();
    await expect(charged.last()).toContainText("2 MWh eksik");
    await expect(column(page, "09")).toHaveAttribute("aria-pressed", "true");
    const csv = await page
        .getByRole("link", { name: "CSV indir" })
        .getAttribute("href");
    const lines = decodeURIComponent(csv!).split("\r\n");
    expect(lines).toHaveLength(25);
    expect(lines[10]).toBe("9;10;8;600;400;1,2;750;45");

    await fold(page, settings);
    await form.getByLabel("Tarih").fill("2027-01-01");
    await expect(result(page)).toHaveText(/^165,00\sTL$/);
    await field(page, "Gerçekleşen net üretim (MWh)").fill("9,2");
    await expect(result(page)).toHaveText(/^0,00\sTL$/);
    await press(page, "Yapıştırdığınız gün");
    await expect(result(page)).toHaveText(/^165,00\sTL$/);

    await sheet.fill(rows.join("\n").replace("10\t8", "10\t-1"));
    await form
        .getByLabel("Santral türü")
        .selectOption("unlicensedDistribution");
    await expect(result(page)).toHaveText("—");
    await expect(caption(page)).toHaveText("Üretim sıfırdan küçük olamaz.");
});

test("the result follows the reader as a strip as long as something changes it", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(guide.path);
    const strip = instrument(page).locator('> [aria-hidden="true"]');
    const at = (id: string) =>
        page
            .locator(id)
            .evaluate((part) =>
                part.scrollIntoView({ block: "start", behavior: "instant" }),
            );
    await expect(strip).toHaveCount(0);
    await at("#oranlar");
    await expect(strip).toHaveText(/12:00–13:00\s*192,00\sTL/);
    await page.locator("#oranlar").getByRole("button").nth(2).click();
    await expect(strip).toHaveText(/480,00\sTL/);
    await at("#hangi-plan");
    await expect(strip).toHaveCount(0);
});

test("sharing unfolds its three ways on a computer", async ({ page }) => {
    await page.goto(guide.path);
    await fold(page, "Paylaş");
    await expect(
        instrument(page).getByRole("button", { name: "Özeti kopyala" }),
    ).toBeVisible();
});

test.describe("a phone", () => {
    test.use({
        hasTouch: true,
        isMobile: true,
        viewport: { width: 390, height: 844 },
    });

    async function touch(page: Page, range: Locator) {
        await range.evaluate((element) =>
            element.scrollIntoView({ block: "center", behavior: "instant" }),
        );
        const box = (await range.boundingBox())!;
        const cdp = await page.context().newCDPSession(page);
        const start = {
            x: box.x + box.width * 0.6,
            y: box.y + box.height / 2,
        };
        const send = (
            type: "touchStart" | "touchMove" | "touchEnd",
            dx = 0,
            dy = 0,
        ) =>
            cdp.send("Input.dispatchTouchEvent", {
                type,
                touchPoints:
                    type === "touchEnd"
                        ? []
                        : [{ x: start.x + dx, y: start.y + dy }],
            });
        return send;
    }

    test("a swipe down the page changes nothing", async ({ page }) => {
        await page.goto(guide.path);
        await page.waitForLoadState("networkidle");
        const before = await page.evaluate(() => scrollY);
        for (const range of [
            cloud(page),
            sum(page).getByRole("slider", { name: /Net üretim/ }),
            sum(page).getByRole("slider", { name: /PTF/ }),
        ]) {
            await expect(range).toHaveCSS("touch-action", "pan-y pinch-zoom");
            const send = await touch(page, range);
            await send("touchStart");
            for (let step = 1; step <= 8; step++)
                await send("touchMove", step / 4, -25 * step);
            // Chromium flings on lift unless the finger has rested for 80 ms, and scrollIntoView does not stop a fling.
            await page.waitForTimeout(100);
            await send("touchEnd");
        }
        await expect
            .poll(() => page.evaluate(() => scrollY))
            .toBeGreaterThan(before);
        await expect(result(page)).toHaveText(/^192,00\sTL$/);
        await expect(caption(page)).toHaveText(/253,94\sTL/);
        await expect(cloud(page)).toHaveValue("12");
    });

    test("the drawing follows the finger at once and walks after a tap", async ({
        page,
    }) => {
        await page.goto(guide.path);
        await page.waitForLoadState("networkidle");
        const main = page.locator("main");
        const send = await touch(page, cloud(page));
        await send("touchStart");
        for (let step = 1; step <= 6; step++)
            await send("touchMove", -12 * step);
        await expect(main).toHaveAttribute("data-dragging", "");
        await expect(cloud(page)).not.toHaveValue("12");
        const layer = column(page, "12").locator("i").first();
        await expect(layer).toHaveCSS("transition-duration", "0s");
        await send("touchEnd");
        await expect(main).not.toHaveAttribute("data-dragging", "");
        await expect(layer).toHaveCSS("transition-duration", "0.4s, 0.2s");
        await page.emulateMedia({ reducedMotion: "reduce" });
        await expect(layer).toHaveCSS("transition-duration", "0s");
    });

    test("sharing opens the phone's own sheet with the case", async ({
        page,
    }) => {
        await page.addInitScript(() => {
            Object.defineProperty(navigator, "share", {
                value: (data: ShareData) => {
                    document.title = JSON.stringify(data);
                    return Promise.reject(new Error("closed"));
                },
            });
        });
        await page.goto(guide.path);
        await page.waitForLoadState("networkidle");
        await expect(field(page, "Planladığınız üretim (MWh)")).toBeEditable();
        await instrument(page).locator("summary", { hasText: "Paylaş" }).tap();
        await expect
            .poll(() => page.title())
            .toMatch(/#case=.*plan=10&actual=8/);
        expect(await page.title()).toContain("192,00");
        await expect(
            instrument(page).getByRole("button", { name: "Özeti kopyala" }),
        ).toBeHidden();
    });
});

test("a pasted day keeps the system direction on its way to the imbalance page", async ({
    page,
}) => {
    await page.goto(guide.path);
    await fold(page, paste);
    const rows = Array.from({ length: 24 }, (_, hour) =>
        hour === 12 ? "10;8;2450;3200" : "0;0;750;750",
    );
    await instrument(page)
        .getByLabel(/Plan ve üretim/)
        .fill(rows.join("\n"));
    await fold(page, settings);
    await instrument(page).getByLabel("Sistem yönü").selectOption("deficit");
    await page.getByRole("link", { name: /Sizin saatinizin/ }).click();
    await expect(page.locator("#tutar output").first()).toHaveText(
        /^1\.884\sTL$/,
    );
});

test("2-column paste, sample 24h fill, night price guard, hero imbalance link and stable input names work", async ({
    page,
}) => {
    await page.goto(guide.path);

    // Every calculator input carries explicit id and name attributes.
    const missingIdsOrNames = await instrument(page)
        .locator("input, select, textarea")
        .evaluateAll((els) =>
            els
                .filter((e) => !e.id || !e.getAttribute("name"))
                .map((e) => e.outerHTML),
        );
    expect(missingIdsOrNames).toEqual([]);

    // Hero imbalance link tracks live Plan/Üretim edits and carries them to the imbalance page.
    const heroLink = page.getByRole("link", {
        name: "Bu saatin dengesizliğini hesapla →",
    });
    await expect(heroLink).toBeVisible();
    await expect(heroLink).toHaveAttribute(
        "href",
        /plan=10&soldMwh=10&producedMwh=8/,
    );
    await instrument(page).locator('input[name="producedMwh"]').fill("7");
    await expect(heroLink).toHaveAttribute(
        "href",
        /plan=10&soldMwh=10&producedMwh=7/,
    );

    // Sample 24h fill populates 2-col rows with day's 08:00-17:00 prices.
    await fold(page, paste);
    await page.getByRole("button", { name: "Örnek 24 saat doldur" }).click();
    const note = instrument(page).locator("p[role='status']");
    await expect(note).toContainText("08:00–17:00");
    await expect(page.locator("#tutar")).toContainText("gününüzün toplamı");

    const uniform = instrument(page).getByRole("button", { name: /Tek fiyat/ });
    const sheet = field(page, "Plan ve üretim (isteğe bağlı: PTF, SMF)");
    await expect(sheet).toHaveValue(/^(?:.*\n){12}10\t8\n/);
    await sheet.fill("10\t8");
    await uniform.click();
    await expect(note).toContainText("PTF ve SMF değerleri kullanıldı");
    await expect(page.locator("#tutar")).toContainText("1/24 saat");

    // Trailing blank CRLF lines are dropped while trailing tab empty cells remain significant.
    await sheet.fill("10\t8\r\n10\t6\r\n\r\n");
    await uniform.click();
    await expect(sheet).toHaveAttribute("aria-invalid", "false");
    await expect(page.locator("#tutar")).toContainText("2/24 saat");

    await sheet.fill("10\t8\t\r\n");
    await expect(sheet).toHaveAttribute("aria-invalid", "true");
    await expect(sheet).toHaveAccessibleDescription(
        /^1\. satır: Her satırda 2 sütun/,
    );

    await sheet.fill("10\t8\t600\t\r\n");
    await expect(sheet).toHaveAttribute("aria-invalid", "true");
    await expect(sheet).toHaveAccessibleDescription(
        /^1\. satır: Değer girin\./,
    );

    await sheet.fill(`${"\r\n".repeat(500)}10\t6\t600\t400\r\n\r\n`);
    await expect(sheet).toHaveAttribute("aria-invalid", "false");
    await expect(page.locator("#tutar")).toContainText("1/24 saat");
    await expect(result(page)).toHaveText(/^120,00\sTL$/);

    // 24-row 2-column paste with non-zero night hour rejects instead of fabricating night prices.
    const nightNonZero = Array.from({ length: 24 }, (_, h) =>
        h === 0 ? "5\t4" : "0\t0",
    ).join("\n");
    await sheet.fill(nightNonZero);
    await expect(sheet).toHaveAccessibleDescription(/08:00–17:00/);

    // 4-column paste WITH header + 24 rows succeeds (no false tooManyRows).
    const fourWithHeader = [
        "Plan;Üretim;PTF;SMF",
        ...Array.from({ length: 24 }, (_, h) =>
            h === 13 ? "10;8;600;400" : "0;0;750;750",
        ),
    ].join("\n");
    await sheet.fill(fourWithHeader);
    await expect(sheet).toHaveAttribute("aria-invalid", "false");
    await expect(page.locator("#tutar")).toContainText("gününüzün toplamı");
    await expect(result(page)).toHaveText(/^45,00\sTL$/);

    // 2-column Turkish uppercase header succeeds; reversed/unrelated 2-col headers are rejected.
    await sheet.fill("PLAN;ÜRETİM\n10;8");
    await uniform.click();
    await expect(sheet).toHaveAttribute("aria-invalid", "false");
    for (const bad of [
        "Saat;Üretim\n13;8",
        "Üretim;Plan\n8;10",
        "PTF;SMF\n3455;3455",
    ]) {
        await sheet.fill(bad);
        await expect(sheet, bad).toHaveAttribute("aria-invalid", "true");
    }

    // Zero-KÜPST day (10;10 at hour 13 and unlicensed plant sample fill) never crashes.
    const zeroDay = Array.from({ length: 24 }, (_, h) =>
        h === 13 ? "10;10" : "0;0",
    ).join("\n");
    await sheet.fill(zeroDay);
    await expect(result(page)).toHaveText(/^0,00\sTL$/);

    // Date change re-prices 2-column sheet (10 Dec 221,28 TL -> 1 Nov 207,32 TL) and preserves deficit direction at equal PTF=SMF.
    const hour14Only = Array.from({ length: 24 }, (_, h) =>
        h === 14 ? "10;8" : "0;0",
    ).join("\n");
    await sheet.fill(hour14Only);
    await expect(result(page)).toHaveText(/^221,28\sTL$/);
    await fold(page, settings);
    await instrument(page).getByLabel("Tarih").fill("2026-11-01");
    await expect(result(page)).toHaveText(/^207,32\sTL$/);
    await expect(heroLink).toHaveAttribute("href", /direction=deficit/);

    // Out-of-range PTF (4501) hides hero imbalance link instead of emitting a broken link.
    await field(page, "Gün öncesi fiyatı (PTF, TL/MWh)").fill("4501");
    await expect(heroLink).toHaveCount(0);

    // Unlicensed plant + sample 24h fill does not crash.
    await instrument(page)
        .locator('select[name="plantKind"]')
        .selectOption("unlicensedDistribution");
    await page.getByRole("button", { name: "Örnek 24 saat doldur" }).click();
    await expect(result(page)).toHaveText(/^0,00\sTL$/);
});

test("reduced motion keeps the late-arrival cloud static", async ({ page }) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto(guide.path);
    await page.getByRole("button", { name: "Geç geldi" }).click();
    const running = await page.evaluate(() =>
        document
            .getAnimations()
            .filter((anim) => anim.playState === "running")
            .map((anim) =>
                anim instanceof CSSAnimation
                    ? anim.animationName
                    : "transition",
            ),
    );
    expect(running).toEqual([]);
});

test("both calculators price the same 25/20 default hour", async ({ page }) => {
    await page.goto(guide.path);
    await field(page, "Planladığınız üretim (MWh)").fill("25");
    await field(page, "Gerçekleşen net üretim (MWh)").fill("20");
    await expect(result(page)).toHaveText(/^480,00\sTL$/);
    await expect(hours(page)).toHaveValue("12");
    await expect(assumptions(page)).toContainText(
        /10 Aralık 2026 · Gün öncesi fiyatı \(PTF\)\s2\.450 · Sistem fiyatı \(SMF\)\s3\.200\sTL\/MWh/,
    );
    await page.goto("/tr/rehber/enerji-dengesizligi/");
    const form = page.getByRole("form", {
        name: "Bir saatin dengesizlik hesabı",
    });
    await expect(form.getByText("Örnek", { exact: true })).toBeVisible();
    await form.getByLabel("Sattığınız elektrik (MWh)").fill("25");
    await form.getByLabel("Gerçekleşen net üretim (MWh)").fill("20");
    await expect(
        form.getByText("Sizin hesabınız", { exact: true }),
    ).toBeVisible();
    await expect(form.getByRole("status", { name: "KÜPST" })).toHaveText(
        /^480\sTL$/,
    );
});

test("a KÜPST handoff states its assumption and keeps sale and plan independent", async ({
    page,
}) => {
    await page.goto(guide.path);
    const form = instrument(page);
    await expect(form.getByText("Örnek", { exact: true })).toBeVisible();
    await field(page, "Planladığınız üretim (MWh)").fill("25");
    await expect(
        form.getByText("Sizin hesabınız", { exact: true }),
    ).toBeVisible();
    await expect(form).not.toContainText("satış = plan");
    await form.getByRole("link", { name: /Bu saatin dengesizliğini/ }).click();
    const next = page.getByRole("form", {
        name: "Bir saatin dengesizlik hesabı",
    });
    await expect(next.getByLabel("Sattığınız elektrik (MWh)")).toHaveValue(
        "25",
    );
    await expect(next).toContainText("satış = plan");
    await next.locator("summary", { hasText: "Değiştir" }).click();
    const plan = next.getByLabel("Üretim planı (KGÜP, MWh)");
    await next.getByLabel("Sattığınız elektrik (MWh)").fill("20");
    await expect(plan).toHaveValue("25");
    await expect(next).not.toContainText("satış = plan");
    await plan.fill("20");
    await next.getByLabel("Sattığınız elektrik (MWh)").fill("18");
    await expect(plan).toHaveValue("20");
});

test("licensed dates open in 2025 without borrowing rates for other plants", async ({
    page,
}) => {
    await page.goto(guide.path);
    await fold(page, settings);
    const date = instrument(page).getByLabel("Tarih");
    await expect(date).toHaveAttribute("min", "2025-01-01");
    await date.fill("2025-01-01");
    // The day has loaded once the example's price is gone.
    await expect(field(page, "Gün öncesi fiyatı (PTF, TL/MWh)")).toHaveValue(
        "",
    );
    await expect(result(page)).toHaveText("—");
    await field(page, "Gün öncesi fiyatı (PTF, TL/MWh)").fill("2000");
    await field(page, "Sistem fiyatı (SMF, TL/MWh)").fill("2500");
    await expect(result(page)).toHaveText(/^75,00\sTL$/);
    const distribution = page
        .locator("#oranlar")
        .getByRole("button", { name: /Dağıtım/i });
    await expect(distribution).toBeDisabled();
    await expect(distribution).toContainText("Oran yok");
    await date.fill("2026-11-01");
    await expect(distribution).toBeEnabled();
    await distribution.click();
    await expect(date).toHaveAttribute("min", "2026-11-01");
    await date.fill("2025-01-01");
    await expect(date).toHaveAccessibleDescription(/1 Kasım 2026/);
    await hours(page).selectOption("14");
    await expect(result(page)).toHaveText("—");
});

test("23 hours require a deliberate single-price choice for each paste", async ({
    page,
}) => {
    await page.goto(guide.path);
    await fold(page, paste);
    const sheet = instrument(page).getByLabel(/Plan ve üretim/);
    await sheet.fill(["PLAN;ÜRETİM", ...Array(23).fill("10;8")].join("\n"));
    await expect(sheet).toHaveAccessibleDescription(/23\/24 saat/);
    await expect.soft(cloud(page)).not.toHaveAttribute("aria-valuetext", /TL/);
    await expect(
        sum(page).getByRole("slider", { name: /Net üretim/ }),
    ).not.toHaveAttribute("aria-valuetext", /TL/);
    await expect(result(page)).toHaveText("—");
    await instrument(page)
        .getByRole("button", { name: /Tek fiyat/ })
        .click();
    await expect(result(page)).toHaveText(/^4\.416,00\sTL$/);
    await expect(page.locator("#tutar")).toContainText("23/24 saat");
    await sheet.fill("10;8\n10;6");
    await expect(sheet).toHaveAccessibleDescription(/2\/24 saat/);
    await expect(
        instrument(page).getByRole("link", { name: "CSV indir" }),
    ).toHaveCount(0);
});

test("equal manual prices require a direction before an imbalance handoff", async ({
    page,
}) => {
    await page.goto(
        guide.path +
            "#case=day=2026-11-01&hour=14&plan=10&actual=9&ptf=3455,26&smf=3455,26&kind=licensed&faults=0",
    );
    await expect(hours(page)).toHaveValue("14");
    const link = instrument(page).getByRole("link", {
        name: /Bu saatin dengesizliğini/,
    });
    await expect(link).toHaveCount(0);
    await fold(page, settings);
    await instrument(page).getByLabel("Sistem yönü").selectOption("deficit");
    await expect(link).toHaveAttribute("href", /direction=deficit/);
    await link.click();
    await expect(
        page.getByRole("status", { name: "Dengesizlik", exact: true }),
    ).toHaveText(/^207,32\sTL$/);
});

test("a licensed plant reopens the refused date immediately", async ({
    page,
}) => {
    await page.goto(guide.path);
    await fold(page, settings);
    const plant = instrument(page).getByLabel("Santral türü");
    await plant.selectOption("unlicensedDistribution");
    const date = instrument(page).getByLabel("Tarih");
    await date.fill("2026-06-15");
    await expect(caption(page)).toContainText("oran yok");
    await plant.selectOption("licensed");
    await expect(assumptions(page)).toContainText(samplePrices);
    await expect(date).toHaveValue("2026-06-15");
    await field(page, "Gün öncesi fiyatı (PTF, TL/MWh)").fill("2000");
    await field(page, "Sistem fiyatı (SMF, TL/MWh)").fill("2500");
    await expect(result(page)).toHaveText(/^150,00\sTL$/);
    await expect(assumptions(page)).toContainText(
        /15 Haziran 2026 · .*fiyat varsayımı/,
    );
});

test("a uniform paste price needs fresh consent on another day", async ({
    page,
}) => {
    await page.goto(guide.path);
    await fold(page, paste);
    const form = instrument(page);
    const uniform = form.getByRole("button", { name: /Tek fiyat/ });
    await form
        .getByLabel(/Plan ve üretim/)
        .fill(Array(23).fill("10;8").join("\n"));
    await uniform.click();
    await expect(result(page)).toHaveText(/^4\.416,00\sTL$/);
    await fold(page, settings);
    await form.getByLabel("Tarih").fill("2026-11-15");
    await expect(result(page)).toHaveText("—");
    await expect(form.getByRole("link", { name: "CSV indir" })).toHaveCount(0);
    await expect(uniform).toContainText("PTF 299,99");
    await uniform.click();
    await expect(result(page)).toHaveText(/^1\.035,00\sTL$/);
    await form.getByLabel("Tarih").fill("2025-03-01");
    await expect(field(page, "Gün öncesi fiyatı (PTF, TL/MWh)")).toHaveValue(
        "",
    );
    await expect(uniform).toHaveCount(0);
    await expect(caption(page)).not.toContainText("tek fiyat");
});

for (const replacement of ["invalid", "empty"]) {
    test(`an ${replacement} replacement discards the last pasted total`, async ({
        page,
    }) => {
        await page.goto(guide.path);
        await fold(page, paste);
        const sheet = instrument(page).getByLabel(/Plan ve üretim/);
        const rows = Array(24).fill("10;8;2000;1000").join("\n");
        await sheet.fill(rows);
        await expect(result(page)).toHaveText(/^2\.880,00\sTL$/);
        await sheet.fill(
            replacement === "invalid" ? rows + "\n10;8;2000;1000" : "",
        );
        await expect(result(page)).not.toHaveText(/^2\.880,00\sTL$/);
        await expect(
            instrument(page).getByRole("link", { name: "CSV indir" }),
        ).toHaveCount(0);
        await expect(
            instrument(page).getByRole("button", {
                name: "Yapıştırdığınız gün",
            }),
        ).toHaveCount(0);
    });
}

test("an unfinished paste yields to examples, fields, rulers and saved hours", async ({
    page,
}) => {
    await page.goto(guide.path);
    await field(page, "Planladığınız üretim (MWh)").fill("12");
    await fold(page, paste);
    const sheet = instrument(page).getByLabel(/Plan ve üretim/);
    const pending = async (rows: number) => {
        await sheet.fill(Array(rows).fill("10;8").join("\n"));
        await expect(result(page)).toHaveText("—");
    };
    await pending(23);
    await press(page, "Gelmedi");
    await expect(result(page)).not.toHaveText("—");
    await pending(22);
    await press(page, "Sizin saatiniz");
    await expect(result(page)).toHaveText(/^486,40\sTL$/);
    await pending(21);
    await field(page, "Planladığınız üretim (MWh)").fill("10");
    await expect(result(page)).toHaveText(/^192,00\sTL$/);
    await pending(20);
    await sum(page)
        .getByRole("slider", { name: /Net üretim/ })
        .press("ArrowLeft");
    await expect(result(page)).toHaveText(/^208,00\sTL$/);
});

test("a cloud example and the linked 10/8 example keep their example labels", async ({
    page,
}) => {
    await page.goto(guide.path);
    await field(page, "Planladığınız üretim (MWh)").fill("12");
    await press(page, "Gelmedi");
    await expect(
        instrument(page).getByText("Örnek", { exact: true }),
    ).toBeVisible();
    await page
        .locator("#iki-kalem")
        .getByRole("link", { name: /Bu saatin/ })
        .click();
    const next = page.getByRole("form", {
        name: "Bir saatin dengesizlik hesabı",
    });
    await expect(next).toContainText("satış = plan");
    await expect(next.getByText("Örnek", { exact: true })).toBeVisible();
});

test("the default shared example and the sample day are labelled as examples", async ({
    page,
}) => {
    await page.goto(
        guide.path +
            "#case=day=2026-12-10&hour=12&plan=10&actual=8&ptf=2450&smf=3200&kind=licensed&faults=0&direction=deficit",
    );
    const form = instrument(page);
    await fold(page, settings);
    await expect(form.getByText("Örnek", { exact: true })).toBeVisible();
    await field(page, "Planladığınız üretim (MWh)").fill("11");
    await expect(
        form.getByText("Sizin hesabınız", { exact: true }),
    ).toBeVisible();
    await fold(page, paste);
    await press(page, "Örnek 24 saat doldur");
    await expect(form.getByText("Örnek", { exact: true })).toBeVisible();
    await form.getByLabel(/Plan ve üretim/).fill("10;7;2000;2400");
    await expect(
        form.getByText("Sizin hesabınız", { exact: true }),
    ).toBeVisible();
});

test("clearing a one-row paste restores the reader's own hour", async ({
    page,
}) => {
    await page.goto(guide.path);
    await field(page, "Planladığınız üretim (MWh)").fill("12");
    await fold(page, paste);
    const sheet = instrument(page).getByLabel(/Plan ve üretim/);
    await sheet.fill("10;8;2000;1000");
    await expect(result(page)).toHaveText(/^120,00\sTL$/);
    await sheet.clear();
    await expect(result(page)).toHaveText(/^486,40\sTL$/);
    await expect(hours(page)).toHaveValue("12");
});

test("a pasted direction stays with the sheet when restoring a shared hour", async ({
    page,
}) => {
    await page.goto(
        guide.path +
            "#case=day=2026-11-01&hour=14&plan=10&actual=9&ptf=3455,26&smf=3455,26&kind=licensed&faults=0&direction=deficit",
    );
    const form = instrument(page);
    const link = form.getByRole("link", { name: /Bu saatin dengesizliğini/ });
    await expect(hours(page)).toHaveValue("14");
    await expect(link).toHaveAttribute("href", /direction=deficit/);
    await fold(page, settings);
    await fold(page, paste);
    const sheet = form.getByLabel(/Plan ve üretim/);
    await sheet.fill(Array(24).fill("10;8;2000;2000").join("\n"));
    await form.getByLabel("Sistem yönü").selectOption("balanced");
    await expect(link).toHaveAttribute("href", /direction=balanced/);
    await sheet.clear();
    await expect(link).toHaveAttribute("href", /direction=deficit/);
    await field(page, "Gün öncesi fiyatı (PTF, TL/MWh)").fill("3000");
    await expect(link).toHaveCount(0);
    await expect(form).toContainText(
        "“Değiştir” bölümünde sistem yönünü seçin.",
    );
});

test("assumptions bar wraps within two lines at 390 and Kim öder follows plant kind and excess production", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(guide.path);
    const form = instrument(page);
    const bar = assumptions(page);
    await expect(bar).toBeVisible();
    await expect(bar).toContainText(
        /10 Aralık 2026 · Gün öncesi fiyatı \(PTF\)\s2\.450 · Sistem fiyatı \(SMF\)\s3\.200\sTL\/MWh · Lisanslı GES/,
    );
    await expect(bar).not.toContainText("satış = plan");
    const lineCount = await bar.evaluate((el) => {
        const lh = parseFloat(getComputedStyle(el).lineHeight);
        const pb =
            parseFloat(getComputedStyle(el).paddingTop) +
            parseFloat(getComputedStyle(el).paddingBottom);
        return Math.round((el.getBoundingClientRect().height - pb) / lh);
    });
    expect.soft(lineCount).toBeLessThanOrEqual(2);
    await expect(page.locator("#tutar")).toBeInViewport({ ratio: 1 });
    await expect(
        page.locator("form p").filter({ hasText: "Kim öder?" }),
    ).toBeInViewport({ ratio: 1 });
    await expect(
        form.getByRole("link", { name: /Bu saatin dengesizliğini hesapla/ }),
    ).toBeInViewport({ ratio: 1 });
    await expect(form).toContainText(
        "Kim öder? Kendiniz satıyorsanız siz. Toplayıcıyla çalışıyorsanız payınızı sözleşmeniz belirler.",
    );
    await expect(form).not.toContainText("YEKDEM");

    await field(page, "Gerçekleşen net üretim (MWh)").fill("12");
    await expect(form).toContainText(
        "Yenilenebilir enerji desteği (YEKDEM) kapsamındaysanız planı aşan üretimin desteği bazı saatlerde kesilebilir; bu tutara dahil değil.",
    );

    await fold(page, settings);
    await expect(
        form.getByRole("link", { name: "EPİAŞ Şeffaflık Platformu" }),
    ).toBeVisible();
    await form.getByLabel(/en az 30 arıza/).check();
    await expect(bar).toContainText("30+ arıza");

    const kind = form.getByLabel("Santral türü");
    await kind.selectOption("storage");
    await expect(bar).toContainText("Depolamalı GES");
    await expect(bar).not.toContainText("30+ arıza");
    await expect(form).toContainText(
        "Kim öder? Kendiniz satıyorsanız siz. Toplayıcıyla çalışıyorsanız payınızı sözleşmeniz belirler.",
    );
    await expect(form).not.toContainText("YEKDEM");

    await kind.selectOption("unlicensedDistribution");
    await expect(bar).not.toContainText("satış = plan");
    await expect(form).toContainText(
        "Bu tutar tek santrale çıkmaz. Satışı yapan tedarik şirketinin veya toplayıcının portföyüne hesaplanır; size kesinti olarak yansıyabilir.",
    );
    const selfLink = form.getByRole("link", {
        name: "Ek yükü kaçta çalıştırmalı? →",
    });
    await expect(selfLink).toHaveAttribute("href", "/tr/hesapla/oz-tuketim/");
    expect((await selfLink.boundingBox())!.height).toBeGreaterThanOrEqual(44);

    await kind.selectOption("unlicensedTransmission");
    await expect(form).toContainText("Kim öder? KÜPST'yi santral sahibi öder.");
    await expect(selfLink).toHaveCount(0);
});

test("another plant is the reader's own case and a pasted day names no single price", async ({
    page,
}) => {
    await page.goto(guide.path);
    await fold(page, settings);
    await expect(
        instrument(page).getByText("Örnek", { exact: true }),
    ).toBeVisible();
    await instrument(page)
        .getByLabel("Santral türü")
        .selectOption({ label: "Depolamalı GES" });
    await expect(result(page)).toHaveText(/^480,00\sTL$/);
    await expect(
        instrument(page).getByText("Sizin hesabınız", { exact: true }),
    ).toBeVisible();

    await fold(page, paste);
    await field(page, "Plan ve üretim (isteğe bağlı: PTF, SMF)").fill(
        Array.from({ length: 24 }, (_, hour) =>
            hour === 13 ? "10\t8\t600\t400" : "0\t0\t750\t750",
        ).join("\n"),
    );
    await expect(assumptions(page)).toContainText("saatlik fiyatlarınız");
    await expect(assumptions(page)).not.toContainText("PTF");
});

test("KÜPST assumption line omits saleEqualsPlan while keeping lower comparison and 192 TL figure", async ({
    page,
}) => {
    await page.goto(guide.path);
    await expect(result(page)).toHaveText(/^192,00\sTL$/);
    await expect(assumptions(page)).not.toContainText("satış = plan");
});

test("a plan that cannot be read shows no price or share under another day", async ({
    page,
}) => {
    await page.goto(guide.path);
    await fold(page, settings);
    const share = instrument(page).getByText("Paylaş", { exact: true });
    await expect(share).toBeVisible();
    await field(page, "Planladığınız üretim (MWh)").fill("x");
    await instrument(page).getByLabel("Tarih").fill("2026-12-20");
    await expect(field(page, "Gün öncesi fiyatı (PTF, TL/MWh)")).toHaveValue(
        "0",
    );
    await expect(assumptions(page)).toContainText("20 Aralık 2026");
    await expect(assumptions(page)).not.toContainText("2.450");
    await expect(share).toHaveCount(0);
});

test("a January price on a December day is refused with the day the limit ends", async ({
    page,
}) => {
    await page.goto(guide.path);
    await fold(page, settings);
    const form = instrument(page);
    const ptf = field(page, "Gün öncesi fiyatı (PTF, TL/MWh)");
    await ptf.fill("6200");
    await expect(form).toContainText(
        "PTF için 0 ile 4.500 TL/MWh arasında bir fiyat girin; 31 Aralık 2026 sonrası için tarihi değiştirin.",
    );
    await form.getByLabel("Tarih").fill("2027-01-01");
    await expect(ptf).toHaveValue("");
    await ptf.fill("7600");
    await expect(form).toContainText(
        "PTF için 0 ile 7.500 TL/MWh arasında bir fiyat girin.",
    );
});

test("January price fields, ruler and pasted rows use the two delivery limits", async ({
    page,
}) => {
    await page.goto(guide.path);
    await fold(page, settings);
    const ptf = field(page, "Gün öncesi fiyatı (PTF, TL/MWh)");
    const smf = field(page, "Sistem fiyatı (SMF, TL/MWh)");
    await instrument(page).getByLabel("Tarih").fill("2027-01-01");
    await expect(assumptions(page)).toContainText(samplePrices);
    await ptf.fill("6500");
    await smf.fill("6000");
    const slider = sum(page).getByRole("slider", { name: /PTF/ });
    await slider.press("End");
    await expect(ptf).toHaveValue("7500");
    await expect(result(page)).toHaveText(/^450,00\sTL$/);
    await slider.scrollIntoViewIfNeeded();
    const { width, height } = (await slider.boundingBox())!;
    await slider.click({ position: { x: 1, y: height / 2 } });
    await expect(ptf).toHaveValue("0");
    await slider.click({ position: { x: width - 1, y: height / 2 } });
    await expect(ptf).toHaveValue("7500");
    await slider.press("Home");
    await expect(ptf).toHaveValue("0");
    await ptf.fill("7500,01");
    await expect(ptf).toHaveAccessibleDescription(/PTF için 0 ile 7\.500/);
    await expect(result(page)).toHaveText("—");
    await ptf.fill("7500");
    await fold(page, paste);
    const sheet = field(page, "Plan ve üretim (isteğe bağlı: PTF, SMF)");
    await sheet.fill("8;7;7500;6000");
    await expect(result(page)).toHaveText(/^135,00\sTL$/);
    for (const price of ["6000,01", "-1", "7000"]) {
        await sheet.fill("8;7;7500;6000\n8;7;7000;" + price);
        await expect(sheet).toHaveAccessibleDescription(
            /2\. satır: SMF için 0 ile 6\.000/,
        );
        await expect(result(page)).toHaveText("—");
    }
});

test("unlicensed plants can revise the balanced direction independently of energy", async ({
    page,
}) => {
    await page.goto(guide.path);
    await fold(page, settings);
    const form = instrument(page);
    const ptf = field(page, "Gün öncesi fiyatı (PTF, TL/MWh)");
    const smf = field(page, "Sistem fiyatı (SMF, TL/MWh)");
    await form
        .getByLabel("Santral türü")
        .selectOption("unlicensedTransmission");
    await form.getByLabel("Tarih").fill("2027-01-01");
    await expect(assumptions(page)).toContainText(samplePrices);
    const plan = field(page, "Planladığınız üretim (MWh)");
    await plan.fill("");
    await ptf.fill("7000");
    await smf.fill("7000,00");
    const direction = form.getByLabel("Sistem yönü");
    await expect(direction).toBeVisible();
    await direction.selectOption("balanced");
    await expect(assumptions(page)).not.toContainText("fiyat eksik");
    await expect(caption(page)).not.toContainText("Fiyat eksik");
    await plan.fill("8");
    await expect(form).not.toContainText("PTF ve SMF'yi girin");
    await expect(direction).toHaveValue("balanced");
    await expect(result(page)).not.toHaveText("—");
    await direction.selectOption("surplus");
    await expect(result(page)).toHaveText("—");
    await expect(smf).toHaveAccessibleDescription(/SMF için 0 ile 6\.000/);
    await ptf.fill("7001");
    await expect(direction).toHaveCount(0);
});

test("a rejected price does not hide the published day or the other price error", async ({
    page,
}) => {
    await page.goto(guide.path);
    await fold(page, settings);
    const ptf = field(page, "Gün öncesi fiyatı (PTF, TL/MWh)");
    const smf = field(page, "Sistem fiyatı (SMF, TL/MWh)");
    await ptf.fill("8000");
    await smf.fill("6500");
    await expect(assumptions(page)).not.toContainText("fiyat eksik");
    await expect(instrument(page)).not.toContainText(
        "Bu günün fiyatı burada yok",
    );
    await expect(ptf).toHaveAccessibleDescription(/PTF için 0 ile 4\.500/);
    await expect(smf).toHaveAccessibleDescription(/SMF için 0 ile 4\.500/);
});

test("a price ruler with an irregular ceiling has usable keys and exact endpoints", async ({
    page,
}) => {
    for (const [low, high] of [
        [0, 4510],
        [1.1, 4510.123456],
    ] as const) {
        const { range, step } = priceHandle(low, high);
        await page.setContent(
            `<input type="range" min="${range[0]}" max="${range[1]}" step="${step}">`,
        );
        const slider = page.getByRole("slider");
        await slider.press("End");
        await expect(slider).toHaveValue(String(high));
        await slider.press("ArrowLeft");
        expect(high - Number(await slider.inputValue())).toBeGreaterThanOrEqual(
            1,
        );
        await slider.press("Home");
        await expect(slider).toHaveValue(String(low));
    }
});

import type { Page } from "@playwright/test";
import { test, expect } from "./support/test";
import { readBundle } from "../src/lib/content/store";
import { marketPages } from "../src/lib/public-metadata";

const bundle = readBundle();
const guide = bundle.articles.find((a) => a.meta.slug === "kupst-nedir")!.meta;
const { guideIndex } = marketPages;
const calculator = guide;
const total = (page: Page) => page.locator("#gunluk-hesap form output");
const calculatorForm = (page: Page) =>
    page.getByRole("form", { name: "KÜPST hesaplama bilgileri" });
const field = (page: Page, name: string) =>
    calculatorForm(page).getByRole("textbox", { name, exact: true });
const example = (page: Page) =>
    page.getByRole("form", { name: "Kendi saatinizi hesaplayın" });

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
    await expect(example(page).getByLabel("Net üretim (MWh)")).toBeEditable();
    const menu = page.getByRole("navigation", { name: "Rehber menüsü" });
    const details = menu.locator("details");
    const summary = details.locator("summary");
    await summary.focus();
    await summary.press("Enter");
    await expect(details).toHaveAttribute("open", "");
    const target = details.getByRole("link", {
        name: "Santral türüne göre tolerans ve katsayı",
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
        .getByRole("link", { name: "Santral türüne göre tolerans ve katsayı" })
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

test("the calculator box does not jump when scripts take over", async ({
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
    await plainPage.goto(guide.path);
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
    await page.goto(guide.path);
    await expect(example(page).getByLabel("Net üretim (MWh)")).toBeEditable();
    const after = await measure(page);
    expect(Math.abs(after.output - before.output)).toBeLessThanOrEqual(4);
    expect(Math.abs(after.section - before.section)).toBeLessThanOrEqual(4);
});

test("the calculator shows every step of an hour and sends nothing", async ({
    page,
}) => {
    await page.goto(calculator.path);
    await page.locator("#gunluk-hesap > summary").click();
    await page.waitForLoadState("networkidle");
    const requests: string[] = [];
    page.on("request", (request) => requests.push(request.url()));
    await calculatorForm(page)
        .getByLabel("Tarih", { exact: true })
        .fill("2027-01-01");
    await expect(total(page)).toHaveText(/^45,00\sTL$/);
    await field(page, "PTF (TL/MWh)").fill("2.500,00");
    await expect(total(page)).toHaveText(/^150,00\sTL$/);
    const steps = page.locator("#gunluk-hesap form ol > li");
    await expect(steps).toHaveCount(5);
    await expect(steps.nth(3)).toContainText("750; 2.500; 400");
    await expect(steps.nth(3).getByRole("link")).toHaveAttribute(
        "href",
        /20250121-3\.htm$/,
    );
    await calculatorForm(page)
        .getByLabel(/en az 30 arıza/)
        .check();
    await expect(total(page)).toHaveText(/^240,00\sTL$/);
    await calculatorForm(page)
        .getByLabel("Santral türü")
        .selectOption("Lisanssız GES, iletimden bağlı");
    await expect(calculatorForm(page).getByLabel(/arıza kaydı/)).toHaveCount(0);
    await field(page, "Üretim (MWh)").fill("9");
    await expect(steps.nth(2)).toContainText("tolerans içinde");
    await expect(total(page)).toHaveText(/^0,00\sTL$/);
    await field(page, "Üretim (MWh)").press("Enter");
    await expect(page).toHaveURL(calculator.path);
    expect(requests).toEqual([]);
});

test("the calculator refuses unclear numbers and calculates a pasted day", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(calculator.path);
    await page.locator("#gunluk-hesap > summary").click();
    const price = field(page, "PTF (TL/MWh)");
    await price.fill("2.500");
    await expect(price).toHaveAccessibleDescription(/Nokta binlik mi/);
    await expect(total(page)).toHaveCount(0);
    await price.fill("2500");
    await expect(total(page)).toHaveText(/^150,00\sTL$/);

    const day = calculatorForm(page).getByLabel("Tarih", { exact: true });
    await day.fill("2026-10-31");
    await expect(day).toHaveAccessibleDescription(
        /1 Kasım 2026 – 31 Aralık 2027 arasındaki günleri kapsar/,
    );
    await expect(total(page)).toHaveCount(0);
    await day.fill("2027-01-01");

    await calculatorForm(page).getByLabel("Tüm gün").check();
    const sheet = calculatorForm(page).getByLabel("Saatlik veriler");
    await sheet.fill("10\t8\t600");
    await expect(sheet).toHaveAccessibleDescription(
        /^1\. satır: Her satırda dört sütun/,
    );
    const night = "0\t0\t2.100,00\t2.000,00";
    const rows = Array.from({ length: 24 }, (_, hour) =>
        hour === 9 || hour === 10 ? "10\t8\t600\t400" : night,
    );
    await sheet.fill(rows.slice(0, 23).join("\n"));
    await expect(page.locator("#gunluk-hesap form")).toContainText(
        "Ara toplam (23 saat)",
    );
    await expect(page.locator("#gunluk-hesap form")).not.toContainText(
        "Günlük toplam KÜPST",
    );
    await sheet.fill(rows.join("\n"));
    await expect(page.locator("#gunluk-hesap form")).toContainText(
        "Günlük toplam KÜPST",
    );
    await expect(total(page)).toHaveText(/^90,00\sTL$/);
    const hours = page.locator("#gunluk-hesap form details");
    await expect(hours).toHaveCount(24);
    await hours.nth(9).locator("summary").click();
    await expect(hours.nth(9)).toContainText("09:00–10:00");
    await expect(hours.nth(9).locator("ol > li")).toHaveCount(5);
    await day.fill("2028-01-01");
    await expect(hours).toHaveCount(0);
});

test("the calculator accepts spreadsheet labels and explains invalid readings", async ({
    page,
}) => {
    await page.goto(calculator.path);
    await page.locator("#gunluk-hesap > summary").click();
    const plan = field(page, "Beklenen üretim (MWh)");
    const price = field(page, "PTF (TL/MWh)");
    await expect(plan).toBeEditable();
    await plan.fill("-1");
    await expect(plan).toHaveAccessibleDescription(/Net çekiş planlanan/);
    await plan.fill("10");
    await price.fill("1e4");
    await expect(price).toHaveAccessibleDescription("Sayı girin.");
    await price.fill("9007199254740992");
    await expect(price).toHaveAccessibleDescription("Sayı girin.");
    await price.fill("1.250.000");
    await expect(total(page)).toHaveText(/^75.000,00\sTL$/);

    await calculatorForm(page)
        .getByLabel("Santral türü")
        .selectOption("unlicensedTransmission");
    const production = field(page, "Üretim (MWh)");
    await production.fill("-1");
    await expect(production).toHaveAccessibleDescription(
        "Üretim sıfırdan küçük olamaz.",
    );
    await calculatorForm(page)
        .getByLabel("Santral türü")
        .selectOption("licensed");
    await expect(field(page, "Net üretim (MWh)")).toHaveValue("-1");
    await expect(total(page)).toHaveText(/^637.500,00\sTL$/);

    await calculatorForm(page).getByLabel("Tüm gün").check();
    const sheet = calculatorForm(page).getByLabel("Saatlik veriler");
    const heading = "Plan;Üretim;PTF;SMF";
    await sheet.fill(heading);
    await expect(sheet).toHaveAccessibleDescription("Değer girin.");
    await sheet.fill(heading + "\n10;8;;400");
    await expect(sheet).toHaveAccessibleDescription("1. satır: Değer girin.");
    await sheet.fill(heading + "\n\n10 8 600 400");
    await expect(total(page)).toHaveText(/^45,00\sTL$/);
    await sheet.fill(Array(25).fill("10;8;600;400").join("\n"));
    await expect(sheet).toHaveAccessibleDescription(
        /en fazla yirmi dört satır/,
    );
    await expect(total(page)).toHaveCount(0);
});

import type { Page } from "@playwright/test";
import { test, expect } from "./support/test";
import { readBundle } from "../src/lib/content/store";
import { marketPages } from "../src/lib/public-metadata";

const bundle = readBundle();
const guide = bundle.articles.find((a) => a.meta.slug === "kupst-nedir")!.meta;
const { guideIndex } = marketPages;
const calculator = guide;
const total = (page: Page) => page.locator("#hesapla output").first();
const calculatorForm = (page: Page) =>
    page.getByRole("form", { name: "KÜPST hesaplama bilgileri" });
const field = (page: Page, name: string) =>
    calculatorForm(page).getByRole("textbox", { name, exact: true });
const example = calculatorForm;
test("moving the cloud charges both sides until the two clouds meet", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(guide.path);
    const form = calculatorForm(page);
    const slider = form.getByRole("slider", { name: "Bulutu sürükleyin" });
    await expect(total(page)).toHaveText(/^45,00\sTL$/);
    await expect(form).toContainText(/73,14\sTL/);
    await expect(form).toContainText(/36,61\sTL/);
    await expect(form).toContainText(
        /KÜPST 192 TL, dengesizliğin net kaybı 1.884 TL/,
    );
    await expect(field(page, "PTF (TL/MWh)")).toHaveValue("610,11");
    await form.getByRole("button", { name: "Gecikti" }).click();
    const forecast = form.getByRole("button", { name: /^Saat 10\s*,/ });
    const late = form.getByRole("button", { name: /^Saat 14\s*,/ });
    await expect(forecast).not.toHaveAccessibleName(/, 0,00/);
    await expect(late).not.toHaveAccessibleName(/, 0,00/);
    await forecast.click();
    await expect(field(page, "Net üretim (MWh)")).toHaveValue("6,1");
    await late.click();
    await expect(field(page, "Net üretim (MWh)")).toHaveValue("4,7");
    for (let i = 0; i < 35; i++) await slider.press("ArrowLeft");
    await expect(slider).toHaveValue("10.5");
    await expect(form).toContainText(/15 Kasım 2026 fiyatları0,00\sTL/);
    await form.getByRole("button", { name: "Gelmedi" }).click();
    await expect(field(page, "Plan (beklenen üretim, MWh)")).toHaveValue("8");
    await expect(field(page, "Net üretim (MWh)")).toHaveValue("10");
    await form.getByLabel(/kestiği üretim/).press("Home");
    await expect(total(page)).toHaveText(/^0,00\sTL$/);
    await form.getByRole("button", { name: "Beklenmedik" }).click();
    await form.getByLabel("Santral türü").selectOption("storage");
    await expect(total(page)).toHaveText(/^112,50\sTL$/);
    await form.getByRole("button", { name: "Fiyat 0 TL olsa" }).click();
    await expect(form).toContainText(/olmasaydı 0,00\sTL/);
    await form
        .getByRole("button", { name: "Fazla (+2 MWh)", exact: true })
        .click();
    await expect(total(page)).toHaveText(/^112,50\sTL$/);
    // A preset starts from the opening cloud, not from the one left behind.
    await form.getByRole("button", { name: "Örnek güne dön" }).click();
    await form.getByLabel("Santral türü").selectOption("licensed");
    await form.getByRole("button", { name: "Gecikti" }).click();
    await form.getByRole("button", { name: "Fiyat 0 TL olsa" }).click();
    await expect(form).toContainText(/gün toplamı73,14\sTL/);
    await form.getByRole("button", { name: "Örnek güne dön" }).click();
    await expect(slider).toHaveValue("13");
});

test("unlicensed plants get their note and no imbalance aside", async ({
    page,
}) => {
    await page.goto(guide.path);
    const form = calculatorForm(page);
    await expect(
        form
            .getByRole("combobox", { name: "Saat", exact: true })
            .locator("option"),
    ).toHaveCount(10);
    const kind = form.getByLabel("Santral türü");
    const aside = form.getByRole("link", { name: /Satış plana/ });
    await kind.selectOption("storage");
    await expect(aside).toBeVisible();
    await expect(form).not.toContainText("Dengesizlik KÜPST'den ayrıdır");
    for (const unlicensed of [
        "unlicensedTransmission",
        "unlicensedDistribution",
    ]) {
        await kind.selectOption(unlicensed);
        await expect(aside).toHaveCount(0);
    }
    await expect(form.getByText(/Tek santral için/).first()).toBeVisible();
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

test("a shared hour restores validated figures and keeps them across section jumps", async ({
    page,
}) => {
    const link =
        "#case=day=2027-01-01&hour=22&plan=10&actual=8&ptf=2500&smf=400&kind=licensed&faults=1";
    await page.goto(guide.path + link);
    await expect(total(page)).toHaveText(/^240,00\sTL$/);
    await expect(
        calculatorForm(page).getByRole("combobox", {
            name: "Saat",
            exact: true,
        }),
    ).toHaveValue("22");
    const cross = calculatorForm(page).getByRole("link", {
        name: /Satış plana/,
    });
    await expect(cross).toHaveAttribute(
        "href",
        /day=2027-01-01&hour=22.*soldMwh=10&producedMwh=8&dayAheadPrice=2500/,
    );
    await calculatorForm(page)
        .getByRole("link", { name: /24 saat yapıştır/ })
        .click();
    await expect(total(page)).toHaveText(/^240,00\sTL$/);
    await calculatorForm(page)
        .getByRole("button", { name: /Saat 22/ })
        .click();
    await page.goto(guide.path + link.replace("licensed", "storage"));
    await expect(calculatorForm(page).getByLabel("Santral türü")).toHaveValue(
        "storage",
    );
    await expect(cross).toHaveAttribute("href", /faults=0/);
    await page.goto(guide.path + "#case=kind=licensed");
    await expect(total(page)).toHaveText(/^45,00\sTL$/);
    await page.goto(guide.path + link);
    await expect(total(page)).toHaveText(/^240,00\sTL$/);
    await page.goto(guide.path + link.replace("hour=22", "hour=24"));
    await expect(total(page)).toHaveText(/^45,00\sTL$/);
});

test("the calculator shows every step of an hour and sends nothing", async ({
    page,
}) => {
    await page.goto(calculator.path);
    await page.waitForLoadState("networkidle");
    const requests: string[] = [];
    page.on("request", (request) => requests.push(request.url()));
    await calculatorForm(page)
        .getByLabel("Hangi günün kuralları")
        .fill("2027-01-01");
    await expect(total(page)).toHaveText(/^45,00\sTL$/);
    await field(page, "PTF (TL/MWh)").fill("2.500,00");
    await expect(total(page)).toHaveText(/^150,00\sTL$/);
    const steps = page.locator("#hesapla table tbody tr");
    await expect(steps).toHaveCount(5);
    await expect(steps.nth(3)).toContainText("750, PTF 2.500, SMF 1,28");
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
    await expect(steps.nth(2)).toContainText("Tolerans içinde");
    await expect(total(page)).toHaveText(/^0,00\sTL$/);
    await field(page, "Üretim (MWh)").press("Enter");
    expect(
        await calculatorForm(page).evaluate((form) =>
            form.dispatchEvent(
                new Event("submit", { bubbles: true, cancelable: true }),
            ),
        ),
    ).toBe(false);
    await expect(page).toHaveURL(calculator.path);
    expect(requests).toEqual([]);
});

test("the calculator refuses unclear numbers and calculates a pasted day", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(calculator.path);
    const price = field(page, "PTF (TL/MWh)");
    const stale = page.locator('#hesapla [data-stale="true"]').first();
    const height = () =>
        page.evaluate(() => document.documentElement.scrollHeight);
    const before = await height();
    await price.fill("2.500");
    await expect(price).toHaveAccessibleDescription(/Nokta binlik mi/);
    await expect(stale).toBeVisible();
    await expect(total(page)).toHaveText(/^45,00\sTL$/);
    expect(await height()).toBeGreaterThan(before - 20);
    await price.fill("0");
    const actual = field(page, "Net üretim (MWh)");
    await actual.fill("9,19");
    await expect(
        calculatorForm(page)
            .getByRole("button", { name: /Saat 13/ })
            .locator("b"),
    ).toHaveText(/^<1/);
    await actual.fill("8");
    await price.fill("2500");
    await expect(total(page)).toHaveText(/^150,00\sTL$/);

    const day = calculatorForm(page).getByLabel("Hangi günün kuralları");
    await day.fill("2026-10-31");
    await expect(day).toHaveAccessibleDescription(
        /1 Kasım 2026 – 31 Aralık 2027 arasında bir gün seçin/,
    );
    await expect(stale).toBeVisible();
    await day.fill("2027-01-01");

    const sheet = calculatorForm(page).getByLabel("Saatlik veriler");
    await sheet.fill("10\t8\t600");
    await expect(sheet).toHaveAccessibleDescription(
        /^1\. satır: Her satırda dört sütun/,
    );
    const night = "0\t0\t2.100,00\t2.000,00";
    const rows = Array.from({ length: 24 }, (_, hour) =>
        hour === 9
            ? "10\t8\t600\t400"
            : hour === 10
              ? "10\t12\t600\t400"
              : night,
    );
    await sheet.fill(rows.slice(0, 23).join("\n"));
    await expect(page.locator("#gunluk-hesap")).toContainText(
        "Ara toplam (23 saat)",
    );
    await expect(page.locator("#gunluk-hesap")).not.toContainText(
        "Günlük toplam KÜPST",
    );
    await expect(
        calculatorForm(page).getByRole("button", { name: /Satır 01/ }),
    ).toBeVisible();
    await sheet.fill(rows.join("\n"));
    await expect(page.locator("#gunluk-hesap")).toContainText(
        "Günlük toplam KÜPST",
    );
    await expect(page.locator("#gunluk-hesap output")).toHaveText(
        /^90,00\sTL$/,
    );
    const hours = page.locator("#gunluk-hesap details");
    await expect(hours).toHaveCount(2);
    const csv = await page
        .getByRole("link", { name: "CSV indir" })
        .getAttribute("href");
    const lines = decodeURIComponent(csv!).split("\r\n");
    expect(lines).toHaveLength(25);
    expect(lines[10]).toBe("9;10;8;600;400;1,2;750;45");
    await page.getByRole("link", { name: /Grafiğe git/ }).click();
    await expect(page.locator("#sahne")).toBeInViewport();
    await calculatorForm(page)
        .getByRole("button", { name: /Saat 10/ })
        .click();
    await expect(
        calculatorForm(page).getByRole("combobox", {
            name: "Saat",
            exact: true,
        }),
    ).toHaveValue("10");
    await expect(hours.last().locator("summary")).toContainText("fazla");
    await hours.first().locator("summary").click();
    await expect(hours.first()).toContainText("09:00–10:00");
    await expect(hours.first().locator("tbody tr")).toHaveCount(5);
    await day.fill("2028-01-01");
    await expect(hours).toHaveCount(0);
    await page.getByText("Yapıştırılan verileri temizle").click();
    await expect(sheet).toHaveValue("");
});

test("the calculator accepts spreadsheet labels and explains invalid readings", async ({
    page,
}) => {
    await page.goto(calculator.path);
    const plan = field(page, "Plan (beklenen üretim, MWh)");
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
    await expect(
        page.locator('#hesapla [data-stale="true"]').first(),
    ).toBeVisible();
});

test.describe("a phone with reduced motion", () => {
    test.use({
        hasTouch: true,
        viewport: { width: 390, height: 844 },
        reducedMotion: "reduce",
    });
    test("a horizontal touch moves the cloud without taking vertical scrolling", async ({
        page,
    }) => {
        await page.goto(guide.path);
        const range = calculatorForm(page).getByRole("slider", {
            name: "Bulutu sürükleyin",
        });
        await expect(range).toHaveCSS("touch-action", "pan-y");
        await range.scrollIntoViewIfNeeded();
        const box = (await range.boundingBox())!;
        const cdp = await page.context().newCDPSession(page);
        const finger = {
            x: box.x + box.width * 0.55,
            y: box.y + box.height / 2,
        };
        await cdp.send("Input.dispatchTouchEvent", {
            type: "touchStart",
            touchPoints: [finger],
        });
        await cdp.send("Input.dispatchTouchEvent", {
            type: "touchMove",
            touchPoints: [{ ...finger, x: box.x + box.width * 0.82 }],
        });
        await cdp.send("Input.dispatchTouchEvent", {
            type: "touchEnd",
            touchPoints: [],
        });
        await expect(range).not.toHaveValue("13");
        await expect(total(page)).not.toHaveText(/^45,00\sTL$/);
        await calculatorForm(page)
            .getByRole("combobox", { name: "Saat", exact: true })
            .selectOption("8");
        await expect(
            calculatorForm(page).getByRole("button", { name: /Saat 08/ }),
        ).toHaveAttribute("aria-pressed", "true");
        await calculatorForm(page)
            .getByRole("combobox", { name: "Saat", exact: true })
            .selectOption("9");
        await expect(
            calculatorForm(page).getByRole("button", { name: /Saat 09/ }),
        ).toHaveAttribute("aria-pressed", "true");
    });
});

test("the next sunny hour changes at the Istanbul gate and rolls over at night", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-12-31T09:29:59Z"));
    await page.goto(guide.path);
    const line = page.getByText(/Şu anda planını/);
    await expect(line).toContainText("bugün 13:00–14:00");
    await page.clock.setFixedTime(new Date("2026-12-31T09:30:00Z"));
    await page.clock.fastForward(1000);
    await expect(line).toContainText("bugün 14:00–15:00");
    await page.clock.setFixedTime(new Date("2026-12-31T18:00:00Z"));
    await page.clock.fastForward(60000);
    await expect(line).toContainText("yarın 08:00–09:00");
    await page.clock.setFixedTime(new Date("2010-01-01T12:00:00Z"));
    await page.clock.fastForward(60000);
    await expect(line).toHaveCount(0);
    const date = calculatorForm(page).getByLabel("Hangi günün kuralları");
    await date.fill("2026-12-31");
    await page.getByRole("button", { name: "2027'ye bak" }).click();
    await expect(date).toHaveValue("2027-01-01");
    await page.getByRole("button", { name: "2026'yla karşılaştır" }).click();
    await expect(date).toHaveValue("2026-12-31");
    await expect(total(page)).toHaveText(/^45,00\sTL$/);
});

test("changing plant type points back to a previously edited negative hour", async ({
    page,
}) => {
    await page.goto(guide.path);
    const form = calculatorForm(page);
    const hour = form.getByRole("combobox", { name: "Saat", exact: true });
    await field(page, "Net üretim (MWh)").fill("-1");
    await hour.selectOption("12");
    await form
        .getByLabel("Santral türü")
        .selectOption("unlicensedDistribution");
    await expect(hour).toHaveValue("13");
    await expect(field(page, "Üretim (MWh)")).toHaveAccessibleDescription(
        "Üretim sıfırdan küçük olamaz.",
    );
    await field(page, "Üretim (MWh)").fill("10");
    await expect(total(page)).toHaveText(/^0,00\sTL$/);
});

test("a pasted day keeps the system direction on its way to the imbalance page", async ({
    page,
}) => {
    await page.goto(calculator.path);
    const rows = Array.from({ length: 24 }, (_, hour) =>
        hour === 12 ? "10;8;2450;3200" : "0;0;750;750",
    );
    await page.getByLabel("Saatlik veriler").fill(rows.join("\n"));
    await expect(page.getByText("Sistem dengede varsayılır.")).toHaveCount(0);
    const href = await page
        .getByRole("link", {
            name: "Satış plana eşitse dengesizliği hesaplayın →",
        })
        .getAttribute("href");
    await page.goto(href!, { waitUntil: "networkidle" });
    await expect(
        page.getByRole("status", { name: "Net dengesizlik kaybı" }),
    ).toHaveText(/^1\.884\sTL$/);
});

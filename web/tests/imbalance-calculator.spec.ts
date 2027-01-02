import type { Locator, Page } from "@playwright/test";
import { accessibilityViolations } from "./support/accessibility";
import { test, expect } from "./support/test";
import { readBundle } from "../src/lib/content/store";
import {
    linkFields,
    openLink,
    reduce,
    startOf,
    toward,
    viewOf,
} from "../src/features/public-site/instruments/imbalance/model";
import { noticesOf } from "../src/features/public-site/instruments/imbalance/texts";
import { marketHours } from "../src/features/public-site/instruments/market-days";

const bundleRules = readBundle().ruleData.rules;
const guide = readBundle().articles.find(
    (a) => a.meta.slug === "enerji-dengesizligi",
)!.meta;
const form = (page: Page) =>
    page.getByRole("form", { name: "Bir saatin dengesizlik hesabı" });
const field = (page: Page, name: string) =>
    form(page).getByRole("textbox", { name, exact: true });
const made = (page: Page) => field(page, "Gerçekleşen net üretim (MWh)");
const sale = (page: Page) => field(page, "Sattığınız elektrik (MWh)");
const amount = (page: Page, name: string) =>
    form(page).getByRole("status", { name, exact: true });
const loss = (page: Page) => amount(page, "Dengesizlik");
const cost = (page: Page) => amount(page, "KÜPST");
const total = (page: Page) => amount(page, "Toplam");
const stale = (page: Page) => form(page).locator('#tutar[data-stale="true"]');
const button = (page: Page, name: string | RegExp) =>
    page.getByRole("button", { name });
const day = (page: Page, name: string) =>
    form(page)
        .getByRole("group", { name: /Örnek gün/ })
        .getByRole("button", { name });
const assumptions = (page: Page) =>
    form(page).locator("summary", { hasText: "Değiştir" });
const settings = (page: Page) => assumptions(page).click();
const compare = (page: Page) =>
    form(page).locator("summary", {
        hasText: "Uzlaştırma bildirimiyle karşılaştır",
    });
const sun = (page: Page) =>
    form(page).getByRole("slider", { name: "Üretimi sürükleyin" });
const scene = (page: Page) => sun(page).locator("..");
const pole = (page: Page, look: "sale" | "plan") =>
    scene(page).locator(`[aria-hidden] > [data-look="${look}"] > i`).first();
const price = (page: Page) => page.locator('[data-part="price"]');
const lira = (text: string) =>
    new RegExp(`^${text.replaceAll(".", "\\.")}\\sTL$`);

const left = (item: Locator) =>
    item.evaluate((element) => element.getBoundingClientRect().left);
// The visible part of a money bar, in pixels.
const paid = (page: Page, look: "loss" | "cost") =>
    scene(page)
        .locator(`span[data-look="${look}"] > i`)
        .first()
        .evaluate((bar) => {
            const clip = bar.parentElement!.getBoundingClientRect();
            return bar.getBoundingClientRect().bottom - clip.top;
        });

test("the Turkish ending follows the last figure that is read", () => {
    expect(
        [0, 6, 8, 9, 10, 20, 98.25, 7.3, 100, 11.5].map((value) =>
            toward(value),
        ),
    ).toEqual([
        "0'a",
        "6'ya",
        "8'e",
        "9'a",
        "10'a",
        "20'ye",
        "98,25'e",
        "7,3'e",
        "100'e",
        "11,5'e",
    ]);
});

test("three days price the same miss while the sun and the sale stay", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto(guide.path);
    await expect(page).toHaveTitle(
        "Enerji dengesizliği maliyeti hesaplama | Pyracast",
    );
    const answer = page.locator("main header p").first();
    await expect(answer).toContainText(/1\.884\sTL.*192\sTL/);
    const fixed = await answer.innerText();
    await expect(loss(page)).toHaveText(lira("1.884"));
    await expect(cost(page)).toHaveText(lira("192"));
    await expect(total(page)).toHaveText(lira("2.076"));
    await expect(assumptions(page)).toContainText(
        /10 Aralık 2026 · Gün öncesi fiyatı \(PTF\)\s2\.450 · Sistem fiyatı \(SMF\)\s3\.200\sTL\/MWh · Lisanslı GES · satış = plan/,
    );
    await expect(form(page)).toContainText(
        "Kim öder? Kendiniz satıyorsanız siz. Toplayıcıyla çalışıyorsanız payınızı sözleşmeniz belirler.",
    );
    await expect(form(page)).toContainText(
        /1\sMWh eksik 942\sTL, 1\sMWh fazla 73,50\sTL/,
    );
    const places = async () => [
        await left(sun(page)),
        await left(pole(page, "sale")),
        await sun(page).inputValue(),
    ];
    const before = await places();

    await day(page, "13 Aralık").click();
    await expect(loss(page)).toHaveText(lira("165"));
    await expect(form(page)).toContainText(/1\sMWh fazla 1\.904\sTL/);
    expect(await places()).toEqual(before);
    await day(page, "20 Aralık").click();
    await expect(loss(page)).toHaveText(lira("206"));
    await expect(day(page, "20 Aralık")).toHaveAttribute(
        "aria-pressed",
        "true",
    );
    expect(await places()).toEqual(before);
    await expect(answer).toHaveText(fixed);
});

test("twice the money is twice the bar and pressing Enter changes nothing", async ({
    page,
}) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto(guide.path);
    await made(page).fill("9");
    await expect(loss(page)).toHaveText(lira("942"));
    const single = await paid(page, "loss");
    await made(page).fill("8");
    await expect(loss(page)).toHaveText(lira("1.884"));
    expect(Math.abs((await paid(page, "loss")) / single - 2)).toBeLessThan(
        0.05,
    );
    await made(page).press("Enter");
    await expect(made(page)).toHaveValue("8");
    await expect(page).toHaveURL(new RegExp(`${guide.path}$`));
});

test("each correction clears its own bill and the other flag stands", async ({
    page,
}) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto(guide.path);
    const plan = await left(pole(page, "plan"));
    const sold = await left(pole(page, "sale"));
    const fixSale = button(page, /^Satışı 8'e çek/);
    const fixPlan = button(page, /^Planı 8'e çek/);
    await expect(fixSale).toContainText("Gün içi piyasa (GİP), son 11:00");
    await expect(fixPlan).toContainText("Üretim planı (KGÜP), son 11:30");

    await fixSale.click();
    await expect(loss(page)).toHaveText(lira("0"));
    await expect(cost(page)).toHaveText(lira("192"));
    await compare(page).click();
    await expect(compare(page).locator("..")).toContainText(
        "Satışla üretim eşit; bildirimde dengesizlik satırı çıkmaz. KÜPST ayrı satırdadır.",
    );
    expect(await left(pole(page, "plan"))).toBe(plan);
    expect(await left(pole(page, "sale"))).toBeLessThan(sold);
    await fixSale.click();
    await expect(loss(page)).toHaveText(lira("1.884"));

    await fixPlan.click();
    await expect(loss(page)).toHaveText(lira("1.884"));
    await expect(cost(page)).toHaveText(lira("0"));
    expect(await left(pole(page, "sale"))).toBe(sold);
    // The bill of a correction is seen only while it is drawn.
    await day(page, "13 Aralık").click();
    await expect(fixPlan).toHaveAttribute("aria-pressed", "false");
    await expect(cost(page)).toHaveText(lira("165"));

    await fixSale.click();
    await sale(page).fill("11");
    await expect(fixSale).toHaveAttribute("aria-pressed", "false");
    await made(page).fill("11");
    await expect(button(page, /^Satışı 11'e çek/)).toBeDisabled();
    await made(page).fill("-1");
    await expect(button(page, /^Planı/)).toBeDisabled();
});

test("the figures of extreme prices follow the rules of the chosen day", async ({
    page,
}) => {
    await page.goto(guide.path);
    await settings(page);
    const ptf = field(page, "Gün öncesi fiyatı (PTF, TL/MWh)");
    const smf = field(page, "Sistem fiyatı (SMF, TL/MWh)");
    const direction = form(page).getByLabel("Sistem yönü");
    await expect(direction).toHaveCount(0);
    await made(page).fill("11");
    await ptf.fill("2750");
    await smf.fill("900");
    await expect(loss(page)).toHaveText(lira("1.904"));
    await expect(price(page)).toContainText("Düşük fiyat: SMF");
    await expect(price(page)).not.toContainText("Bildirimde");
    await compare(page).click();
    await expect(compare(page).locator("..")).toContainText(
        /Bildirimde bu 1\sMWh için 846\sTL alacak görürsünüz\. PTF ile satılsaydı geliriniz 2\.750\sTL olurdu; kaybınız aradaki 1\.904\sTL\. KÜPST ayrı satırdadır\./,
    );

    await ptf.fill("0");
    await smf.fill("0");
    await direction.selectOption("surplus");
    await expect(loss(page)).toHaveText(lira("106"));
    await expect(price(page)).toContainText("Ucuz saat borcu");
    await expect(compare(page).locator("..")).toContainText(
        /Bildirimde bu 1\sMWh için 106\sTL borç görürsünüz\. PTF ile satılsaydı geliriniz 0\sTL olurdu; toplam kaybınız 106\sTL\. KÜPST ayrı satırdadır\./,
    );
    await made(page).fill("9");
    await expect(price(page)).toContainText("Eşik fiyat");

    await made(page).fill("8");
    await ptf.fill("4500");
    await smf.fill("4500");
    await direction.selectOption("deficit");
    await expect(loss(page)).toHaveText(lira("1.017"));
    await expect(price(page)).toContainText("Artırılmış tavan");
    await expect(price(page)).toContainText(/4\.725\sTL\/MWh/);
    await form(page).getByLabel("Tarih").fill("2027-01-02");
    await expect(form(page)).toContainText("Bu günün fiyatı burada yok");
    await expect(loss(page)).toHaveText("—");
    await expect(total(page)).toHaveCount(0);
    await expect(price(page)).toHaveCount(0);
    await ptf.fill("4500");
    await expect(loss(page)).toHaveText("—");
    await smf.fill("4500");
    await direction.selectOption("deficit");
    await expect(loss(page)).toHaveText(lira("540"));
    await ptf.fill("2450");
    await smf.fill("3200");
    await expect(loss(page)).not.toHaveText(lira("540"));
    await expect(form(page)).not.toContainText("kesinleşmedi");
});

test("a balancing group pays outside its limit and shows no total", async ({
    page,
}) => {
    await page.goto(guide.path);
    await settings(page);
    await sale(page).fill("50");
    await made(page).fill("46");
    await field(page, "Gün öncesi fiyatı (PTF, TL/MWh)").fill("2700");
    await field(page, "Sistem fiyatı (SMF, TL/MWh)").fill("3800");
    const group = form(page).getByLabel(/Dengeden sorumlu grupta \(DSG\)/);
    await group.check();
    await expect(loss(page)).toHaveText(lira("1.992"));
    await expect(total(page)).toHaveCount(0);
    await expect(assumptions(page)).toContainText(
        "Dengeden sorumlu grup (DSG)",
    );
    await expect(form(page)).toContainText(
        "Kim öder? Tutar grup sorumlusuna yazılır, payınızı sözleşmeniz belirler.",
    );
    await expect(form(page)).toContainText(
        "Hesap, şebekeden çekişi olmayan santral içindir.",
    );
    const limit = price(page).locator("p", { hasText: "Grup sınırı" });
    await expect(limit.getByRole("link")).toHaveAttribute(
        "href",
        /20251018-19\.pdf$/,
    );
    await form(page).getByLabel("Tarih").fill("2027-01-01");
    await expect(field(page, "Gün öncesi fiyatı (PTF, TL/MWh)")).toHaveValue(
        "0",
    );
    await field(page, "Gün öncesi fiyatı (PTF, TL/MWh)").fill("2700");
    await field(page, "Sistem fiyatı (SMF, TL/MWh)").fill("3800");
    await expect(loss(page)).toHaveText(lira("2.058,40"));
    await expect(limit.getByRole("link")).toHaveAttribute(
        "href",
        /20261205-12\.pdf$/,
    );
    await made(page).fill("48");
    await expect(loss(page)).toHaveText(lira("0"));
    await compare(page).click();
    await expect(compare(page).locator("..")).toContainText(
        "Farkın tamamı grup sınırı içinde kaldı; bireysel dengesizlik satırı çıkmaz. KÜPST ayrı satırdadır.",
    );
});

test("the plant and its plan change the KÜPST and a plant that cannot sell sees only its plan", async ({
    page,
}) => {
    await page.goto(guide.path);
    await settings(page);
    const plan = field(page, "Üretim planı (KGÜP, MWh)");
    const kind = form(page).getByLabel("Santral türü");
    await plan.fill("8");
    await expect(cost(page)).toHaveText(lira("0"));
    await expect(loss(page)).toHaveText(lira("1.884"));
    await plan.fill("-1");
    await expect(plan).toHaveAccessibleDescription(/Net çekiş planlanan/);
    await expect(stale(page)).toBeVisible();
    await plan.fill("x");
    await expect(plan).toHaveAccessibleDescription("Sayı girin.");
    // Matching values do not re-link an edited plan.
    await plan.fill("10");
    await sale(page).fill("9");
    await expect(plan).toHaveValue("10");
    await sale(page).fill("10");
    await form(page)
        .getByLabel(/Bu ay bu üretim biriminde en az 30 arıza kaydı var/)
        .check();
    await expect(cost(page)).toHaveText(lira("307,20"));
    await kind.selectOption("storage");
    await expect(cost(page)).toHaveText(lira("480"));

    await kind.selectOption("unlicensedDistribution");
    await expect(loss(page)).toHaveCount(0);
    await expect(total(page)).toHaveCount(0);
    await expect(sale(page)).toHaveCount(0);
    await expect(price(page)).toHaveCount(0);
    await expect(button(page, /çek/)).toHaveCount(0);
    await expect(form(page)).toContainText(
        "Dengesizlik, satışı yapan tedarik şirketine veya toplayıcıya yazılır.",
    );
    await expect(made(page)).toHaveCount(0);
    const production = field(page, "Gerçekleşen üretim (MWh)");
    await production.fill("-1");
    await expect(production).toHaveAccessibleDescription(
        "Üretim sıfırdan küçük olamaz.",
    );
    await expect(stale(page)).toBeVisible();
    await production.fill("8");
    await field(page, "Planladığınız üretim (MWh)").fill("20");
    await expect(cost(page)).not.toHaveText(lira("0"));
    await field(page, "Planladığınız üretim (MWh)").blur();
    await expect(sun(page)).toHaveAttribute("max", "33.8");
    await kind.selectOption("licensed");
    await form(page).getByLabel("Tarih").fill("2026-10-31");
    // The day arrives with its prices; figures typed before that are replaced.
    await expect(field(page, "Gün öncesi fiyatı (PTF, TL/MWh)")).toHaveValue(
        "",
    );
    await field(page, "Gün öncesi fiyatı (PTF, TL/MWh)").fill("2450");
    await field(page, "Sistem fiyatı (SMF, TL/MWh)").fill("3200");
    await expect(cost(page)).not.toHaveText("—");
});

test("unclear numbers and foreign dates are explained without a stale total", async ({
    page,
}) => {
    await page.goto(guide.path);
    await settings(page);
    const ptf = field(page, "Gün öncesi fiyatı (PTF, TL/MWh)");
    await ptf.fill("2.500");
    await expect(ptf).toHaveAccessibleDescription(/Nokta binlik mi/);
    await expect(stale(page)).toBeVisible();
    await expect(loss(page)).toHaveText("—");
    await ptf.fill("5000");
    await expect(ptf).toHaveAccessibleDescription(/0 ile 4\.500 TL\/MWh/);
    await ptf.fill("2450");
    await expect(stale(page)).toHaveCount(0);
    await sale(page).fill("");
    await expect(sale(page)).toHaveAccessibleDescription("Değer girin.");
    await sale(page).fill("10");
    const date = form(page).getByLabel("Tarih");
    await date.fill("2028-01-01");
    await expect(date).toHaveAccessibleDescription(
        /1 Ocak 2025 – 31 Aralık 2027 arasında bir gün seçin/,
    );
    await expect(loss(page)).toHaveText("—");
});

test("a date brings its prices and the reader's own hour stays one press away", async ({
    page,
}) => {
    await page.goto(guide.path);
    const own = button(page, "Sizin saatiniz");
    await expect(own).toHaveCount(0);
    await made(page).fill("7,3");
    await settings(page);
    await form(page).getByLabel("Tarih").fill("2026-11-15");
    await expect(
        field(page, "Gün öncesi fiyatı (PTF, TL/MWh)"),
    ).not.toHaveValue("2450");
    await form(page).getByLabel("Saat", { exact: true }).selectOption("13");
    await expect(field(page, "Gün öncesi fiyatı (PTF, TL/MWh)")).toHaveValue(
        "610,11",
    );
    await expect(field(page, "Sistem fiyatı (SMF, TL/MWh)")).toHaveValue(
        "1,28",
    );
    await expect(own).toHaveAttribute("aria-pressed", "true");
    await day(page, "10 Aralık").click();
    await expect(field(page, "Gün öncesi fiyatı (PTF, TL/MWh)")).toHaveValue(
        "2450",
    );
    await expect(made(page)).toHaveValue("7,3");
    await own.click();
    await expect(field(page, "Gün öncesi fiyatı (PTF, TL/MWh)")).toHaveValue(
        "610,11",
    );
    // A typed price belongs to no day; the hour then only names it.
    await field(page, "Sistem fiyatı (SMF, TL/MWh)").fill("700");
    await form(page).getByLabel("Saat", { exact: true }).selectOption("6");
    await expect(field(page, "Sistem fiyatı (SMF, TL/MWh)")).toHaveValue("700");
    await expect(assumptions(page)).toContainText(
        /15 Kasım 2026 · .*fiyat varsayımı/,
    );
});

test("the later of two quick dates wins", async ({ page }) => {
    await page.goto(guide.path);
    await page.waitForLoadState("networkidle");
    let release = () => {};
    const held = new Promise<void>((resolve) => (release = resolve));
    await page.route("**/*.js*", async (route) => {
        await held;
        await route.continue();
    });
    await settings(page);
    const date = form(page).getByLabel("Tarih");
    await date.fill("2026-11-15");
    await date.fill("2026-11-16");
    release();
    await expect(assumptions(page)).toContainText(
        /16 Kasım 2026 · Gün öncesi fiyatı \(PTF\)/,
    );
    await expect(date).toHaveValue("2026-11-16");
});

test("prices that cannot be loaded are asked for", async ({ page }) => {
    await page.goto(guide.path);
    await page.waitForLoadState("networkidle");
    await page.route("**/*.js*", (route) => route.abort());
    const days = page.locator("#eksik-fazla");
    const hour = days.getByLabel("Karşılaştırma saati");
    await hour.selectOption("8");
    await expect(hour).toHaveValue("12");
    await settings(page);
    await form(page).getByLabel("Tarih").fill("2026-11-15");
    await expect(form(page)).toContainText("Bu günün fiyatı burada yok");
});

test("the SMF on the price ruler and the sun move the same hour by keyboard", async ({
    page,
}) => {
    await page.goto(guide.path);
    const smf = price(page).getByRole("slider", { name: /SMF/ });
    await expect(price(page)).toContainText(
        /2\sMWh × 942\sTL\/MWh = 1\.884\sTL/,
    );
    await compare(page).click();
    await expect(compare(page).locator("..")).toContainText(
        /Bildirimde bu 2\sMWh için 6\.784\sTL borç görürsünüz\. Aynı enerjinin PTF karşılığı 4\.900\sTL; kaybınız aradaki 1\.884\sTL\. KÜPST ayrı satırdadır\./,
    );
    await smf.press("ArrowRight");
    await expect(loss(page)).toHaveText(lira("1.937"));
    await smf.press("Home");
    await expect(smf).toHaveAttribute("aria-valuetext", /^0\sTL\/MWh/);
    await expect(loss(page)).toHaveText(lira("147"));

    await day(page, "10 Aralık").click();
    await sun(page).press("ArrowRight");
    await expect(made(page)).toHaveValue("8,1");
    await sun(page).press("End");
    await expect(made(page)).toHaveValue("13");
    await expect(sun(page)).toHaveAttribute(
        "aria-valuetext",
        /^13\sMWh, dengesizlik 220,50\sTL, KÜPST/,
    );
    await expect(scene(page)).toContainText(/3\sMWh fazla/);
});

test("62 days show which side costs more and a picked day opens above", async ({
    page,
}) => {
    await page.goto(guide.path);
    const days = page.locator("#eksik-fazla");
    await expect(days).toContainText("32 gün eksik pahalı");
    await expect(days).toContainText("29 gün fazla pahalı");
    await expect(days).toContainText("1 gün eşit.");
    const pick = days.getByRole("slider", { name: "Günü seçin" });
    await expect(pick).toHaveAttribute("aria-valuetext", /^10 Aralık 2026/);
    await days.getByLabel("Karşılaştırma saati").selectOption("8");
    await expect(days).not.toContainText("32 gün eksik pahalı");
    await pick.press("Home");
    const name = (await days.locator("strong").first().innerText()).trim();
    await days.getByText("62 günün tablosu").click();
    await expect(
        days
            .getByRole("table", { name: "Günlere göre 1 MWh hatanın bedeli" })
            .getByRole("row"),
    ).toHaveCount(63);
    await made(page).fill("9");
    await button(page, /Bu saati aç/).click();
    await expect(assumptions(page)).toContainText(
        new RegExp(`${name} · Gün öncesi fiyatı \\(PTF\\)`),
    );
    await expect(form(page).getByLabel("Saat", { exact: true })).toHaveValue(
        "8",
    );
    await expect(made(page)).toHaveValue("9");
    await expect(loss(page)).toBeInViewport();
});

test("a shared hour opens as it was sent and a broken link opens the example", async ({
    page,
    context,
}) => {
    await context.grantPermissions(["clipboard-read", "clipboard-write"]);
    const requests: string[] = [];
    await page.goto(guide.path);
    await page.waitForLoadState("networkidle");
    await page.evaluate(() => document.fonts.ready);
    page.on("request", (request) => requests.push(request.url()));
    await day(page, "13 Aralık").click();
    await made(page).fill("11,5");
    await form(page).locator("summary", { hasText: "Paylaş" }).click();
    const read = () => page.evaluate(() => navigator.clipboard.readText());
    await button(page, "Özeti kopyala").click();
    await expect
        .poll(read)
        .toMatch(/Dengesizlik 2\.856\sTL.*KÜPST 96,25\sTL.*Toplam/s);
    expect(requests).toEqual([]);
    await button(page, "Bağlantıyı kopyala").click();
    await expect.poll(read).toContain("#case=");
    const example = await read();
    await page.goto(example);
    await page.reload();
    await expect(made(page)).toHaveValue("11,5");
    await expect(day(page, "13 Aralık")).toHaveAttribute(
        "aria-pressed",
        "true",
    );

    const grouped = example
        .replace("group=0", "group=1")
        .replace("systemMarginalPrice=900", "systemMarginalPrice=950");
    await page.goto(grouped);
    await page.reload();
    await expect(button(page, "Sizin saatiniz")).toHaveAttribute(
        "aria-pressed",
        "true",
    );
    await form(page).locator("summary", { hasText: "Paylaş" }).click();
    await button(page, "Özeti kopyala").click();
    await expect.poll(read).toContain("Grup sınırı %5");

    await page.goto(
        example
            .replace("plant=licensed", "plant=unlicensedTransmission")
            .replace("plan=10", "plan=12"),
    );
    await page.reload();
    await expect(field(page, "Planladığınız üretim (MWh)")).toHaveValue("12");
    await form(page).locator("summary", { hasText: "Paylaş" }).click();
    await button(page, "Özeti kopyala").click();
    await expect.poll(read).not.toContain("Dengesizlik");

    // Unequal prices decide the direction, whatever the link says.
    await page.goto(example.replace("direction=surplus", "direction=balanced"));
    await page.reload();
    await expect(made(page)).toHaveValue("11,5");
    await expect(loss(page)).toHaveText(lira("2.856"));

    for (const broken of [
        example.replace("hour=12", "hour=25"),
        example.replace("day=2026-12-13", "day=2031-01-01"),
        example.replace("dayAheadPrice=2750", "dayAheadPrice="),
        example.split("&")[0]!,
    ]) {
        await page.goto(broken);
        await page.reload();
        await expect(made(page)).toBeEditable();
        await expect(made(page)).toHaveValue("8");
        await expect(loss(page)).toHaveText(lira("1.884"));
    }
    // A link followed on the open page needs no reload.
    for (const link of [example, grouped]) {
        await page.goto(link);
        await expect(made(page)).toHaveValue("11,5");
    }
    await expect(total(page)).toHaveCount(0);
});

test("without scripts the example stands with its drawing and nothing jumps when they load", async ({
    baseURL,
    browser,
    context,
    page,
}) => {
    const viewport = { width: 390, height: 844 };
    const plain = await browser.newContext({
        baseURL,
        viewport,
        javaScriptEnabled: false,
    });
    const plainPage = await plain.newPage();
    await plainPage.goto(guide.path);
    await expect(loss(plainPage)).toHaveText(lira("1.884"));
    await expect(
        plainPage.getByText("Üretim 8\u00a0MWh", { exact: true }),
    ).toBeVisible();
    await expect(
        plainPage.locator("#hesapla :is(button, input[type=range]):visible"),
    ).toHaveCount(0);
    await expect(
        plainPage.locator("#hesapla summary", { hasText: "Paylaş" }),
    ).toBeHidden();
    await expect(plainPage.locator("#hesapla summary:visible")).toContainText([
        /10 Aralık 2026 · Gün öncesi fiyatı \(PTF\)\s2\.450 · Sistem fiyatı \(SMF\)\s3\.200\sTL\/MWh · Lisanslı GES · satış = plan/,
        "Uzlaştırma bildirimiyle karşılaştır",
    ]);
    await expect(
        plainPage.locator("#hesapla summary span", { hasText: "Değiştir" }),
    ).toBeHidden();
    await plain.close();
    // The page a reader sees while the scripts are still on their way.
    const waitingPage = await context.newPage();
    await waitingPage.setViewportSize(viewport);
    await waitingPage.route(/\.js(\?|$)/, (route) => route.abort());
    await waitingPage.goto(guide.path);
    const before = (await loss(waitingPage).boundingBox())!.y;
    await waitingPage.close();
    await page.setViewportSize(viewport);
    await page.goto(guide.path);
    await expect(made(page)).toBeEditable();
    expect(
        Math.abs((await loss(page).boundingBox())!.y - before),
    ).toBeLessThanOrEqual(1);
});

test("the contents menu still reaches the original imbalance anchors", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(guide.path);
    const menu = page.getByRole("navigation", { name: "Rehber menüsü" });
    for (const id of [
        "ne-degisiyor",
        "dsg-kim-tasir",
        "kupst-farki",
        "nasil-hesaplanir",
    ]) {
        await menu.getByText("İçindekiler").click();
        await menu.locator('a[href="#' + id + '"]').click();
        await expect(page.locator("#" + id + " h2")).toBeInViewport();
    }
    await menu.getByText("İçindekiler").click();
    await menu.locator('a[href="#hesapla"]').click();
    await expect(made(page)).toBeInViewport();
});

for (const colorScheme of ["light", "dark"] as const) {
    test(`the page is accessible and fits a narrow phone in ${colorScheme}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 320, height: 700 });
        await page.emulateMedia({ colorScheme });
        await page.goto(guide.path);
        await settings(page);
        await field(page, "Gün öncesi fiyatı (PTF, TL/MWh)").fill("2.500");
        await sale(page).fill("");
        expect(await accessibilityViolations(page)).toEqual([]);
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBe(320);
    });
}

test.describe("a phone", () => {
    test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });

    test("a swipe down the page changes nothing", async ({ page }) => {
        await page.goto(guide.path);
        await page.waitForLoadState("networkidle");
        const cdp = await page.context().newCDPSession(page);
        for (const range of await page.getByRole("slider").all()) {
            await range.evaluate((element) =>
                element.scrollIntoView({
                    block: "center",
                    behavior: "instant",
                }),
            );
            const value = await range.inputValue();
            const from = await page.evaluate(() => scrollY);
            const box = (await range.boundingBox())!;
            const x = box.x + box.width * 0.8;
            const y = box.y + box.height / 2;
            const touch = (type: "touchStart" | "touchMove", down: number) =>
                cdp.send("Input.dispatchTouchEvent", {
                    type,
                    touchPoints: [{ x, y: y - down }],
                });
            await touch("touchStart", 0);
            for (let step = 1; step <= 8; step++)
                await touch("touchMove", step * 25);
            // Chromium flings on lift unless the finger has rested for 80 ms, and scrollIntoView does not stop a fling.
            await page.waitForTimeout(100);
            await cdp.send("Input.dispatchTouchEvent", {
                type: "touchEnd",
                touchPoints: [],
            });
            await expect
                .poll(() => page.evaluate(() => scrollY))
                .toBeGreaterThan(from);
            await expect(range).toHaveValue(value);
        }
        await expect(loss(page)).toHaveText(lira("1.884"));
    });

    test("the plan stands while the sale walks", async ({ page }) => {
        await page.goto(guide.path);
        await page.waitForLoadState("networkidle");
        const plan = await left(pole(page, "plan"));
        await expect(pole(page, "sale")).toHaveCSS(
            "transition-duration",
            /^0\.4s/,
        );
        await button(page, /^Satışı 8'e çek/).tap();
        await expect(loss(page)).toHaveText(lira("0"));
        expect(await left(pole(page, "plan"))).toBe(plan);
        await expect
            .poll(() => left(pole(page, "sale")))
            .toBeLessThan(plan - 80);
        expect(await left(pole(page, "plan"))).toBe(plan);
        await page.emulateMedia({ reducedMotion: "reduce" });
        await expect(pole(page, "sale")).toHaveCSS("transition-duration", "0s");
    });
});

const rules = (page: Page) =>
    form(page).getByRole("group", { name: /^Kurallar/ });
const year = (page: Page, name: string) =>
    rules(page).getByRole("button", { name: new RegExp(`^${name}`) });
const ptfField = (page: Page) => field(page, "Gün öncesi fiyatı (PTF, TL/MWh)");
const smfField = (page: Page) => field(page, "Sistem fiyatı (SMF, TL/MWh)");

async function openAt(page: Page, instant: string, hash = "") {
    await page.clock.setFixedTime(new Date(instant));
    await page.goto(guide.path + hash);
}

const clocks = [
    {
        instant: "2026-12-31T23:59:00+03:00",
        today: "10 Aralık 2026",
        years: ["2025", "2026", "2027"],
        pressed: "2026",
    },
    {
        instant: "2027-01-01T00:01:00+03:00",
        today: "1 Ocak 2027",
        years: ["2025", "2026", "2027"],
        pressed: "2027",
    },
    {
        instant: "2028-02-29T12:00:00+03:00",
        today: "31 Aralık 2027",
        years: ["2025", "2026", "2027"],
        pressed: "2027",
    },
];
for (const { instant, today, years, pressed } of clocks) {
    test(`the page opened at ${instant} follows the rules of that day with the sample prices`, async ({
        page,
    }) => {
        await openAt(page, instant);
        await expect(rules(page).getByRole("button")).toHaveText(
            years.map((name) => new RegExp(`^${name}`)),
        );
        await expect(form(page)).toContainText(`Kurallar: ${today}`);
        await expect(year(page, pressed)).toHaveAttribute(
            "aria-pressed",
            "true",
        );
        await expect(assumptions(page)).toContainText("10 Aralık 2026");
        await expect(total(page)).toHaveText(lira("2.076"));
    });
}

test("another year's rules price the same hour with the same prices", async ({
    page,
}) => {
    await openAt(page, "2026-12-30T12:00:00+03:00");
    await expect(year(page, "2025")).toContainText("1.788 TL");
    await expect(year(page, "2026")).toContainText("2.076 TL");
    await expect(year(page, "2027")).toContainText("2.076 TL");
    await year(page, "2025").click();
    await expect(year(page, "2025")).toHaveAttribute("aria-pressed", "true");
    await expect(form(page)).toContainText("Kurallar: 31 Aralık 2025");
    await expect(total(page)).toHaveText(lira("1.788"));
    await expect(assumptions(page)).toContainText(
        /10 Aralık 2026 · Gün öncesi fiyatı \(PTF\)\s2\.450 · Sistem fiyatı \(SMF\)\s3\.200/,
    );
    await year(page, "2027").click();
    await expect(total(page)).toHaveText(lira("2.076"));
    await expect(form(page)).not.toContainText("kesinleşmedi");

    // A day picked anew is priced by its own rules.
    await day(page, "13 Aralık").click();
    await expect(form(page)).toContainText("Kurallar: 13 Aralık 2026");
});

test("an open 2027 amount is one amount with the word beside it", async ({
    page,
}) => {
    await openAt(page, "2026-12-30T12:00:00+03:00");
    await day(page, "20 Aralık").click();
    await expect(loss(page)).toHaveText(lira("206"));
    await expect(form(page).locator("#tutar")).not.toContainText(
        "kesinleşmedi",
    );
    await expect(year(page, "2027")).toContainText("kesinleşmedi");
    await year(page, "2027").click();
    await expect(loss(page)).toHaveText(lira("206"));
    await expect(year(page, "2027")).toContainText("kesinleşmedi");
    await expect(year(page, "2026")).not.toContainText("kesinleşmedi");
    await expect(form(page).locator("#tutar")).toContainText("kesinleşmedi");
    await expect(form(page)).not.toContainText("eşik");

    await settings(page);
    await ptfField(page).fill("0,00");
    const direction = form(page).getByLabel("Sistem yönü");
    await direction.selectOption("deficit");
    await year(page, "2026").click();
    await expect(form(page).locator("#tutar")).not.toContainText(
        "kesinleşmedi",
    );
    await expect(direction).toHaveValue("deficit");
    await expect(assumptions(page)).toContainText(
        /20 Aralık 2026 · .*fiyat varsayımı/,
    );
});

test("a group member keeps the typed hour across rules and hours", async ({
    page,
}) => {
    await openAt(page, "2026-12-30T12:00:00+03:00");
    await settings(page);
    await page.getByLabel(/Dengeden sorumlu grupta \(DSG\)/).check();
    await expect(year(page, "2026")).toContainText("1.413 TL");
    await expect(year(page, "2027")).toContainText("1.422,42 TL");
    await year(page, "2027").click();
    await expect(loss(page)).toHaveText(lira("1.422,42"));
    await form(page).getByLabel("Saat", { exact: true }).selectOption("13");
    await expect(year(page, "2027")).toHaveAttribute("aria-pressed", "true");
    await expect(ptfField(page)).not.toHaveValue("");
    await button(page, "10 Aralık").click();
    await button(page, "Sizin saatiniz").click();
    await expect(year(page, "2027")).toHaveAttribute("aria-pressed", "true");
    await expect(form(page).getByLabel("Saat", { exact: true })).toHaveValue(
        "13",
    );
});

test("a price that only newer ceilings allow offers only the rules that price it", async ({
    page,
}) => {
    await openAt(page, "2026-12-30T12:00:00+03:00");
    await settings(page);
    await ptfField(page).fill("7000");
    await expect(loss(page)).toHaveText("—");
    await expect(rules(page).getByRole("button")).toHaveText([
        /^2026/,
        /^2027/,
    ]);
    await year(page, "2027").click();
    // The hour's own year stays, without an amount it cannot have.
    await expect(rules(page).getByRole("button")).toHaveText([
        /^2026\s*—/,
        /^2027/,
    ]);
    await expect(loss(page)).not.toHaveText("—");
});

test("a shared link keeps the day and the rules, and older links still open", async ({
    page,
    context,
}) => {
    await context.grantPermissions(["clipboard-read", "clipboard-write"]);
    const fields =
        "soldMwh=8&producedMwh=7&dayAheadPrice=4500&systemMarginalPrice=4500&hour=17&direction=deficit&plant=licensed&plan=8&linked=0&group=0&faults=0";
    // Older forms: the hour's own day, with or without the retired compareDay.
    await openAt(
        page,
        "2027-01-02T12:00:00+03:00",
        `#case=${fields}&day=2026-12-31`,
    );
    await expect(total(page)).toHaveText(lira("589,50"));
    await expect(form(page)).toContainText("Kurallar: 31 Aralık 2026");
    await page.goto(
        `${guide.path}#case=${fields}&day=2027-01-01&compareDay=2026-11-02`,
    );
    await page.reload();
    await expect(total(page)).toHaveText(lira("351"));
    await expect(form(page)).toContainText("Kurallar: 1 Ocak 2027");

    await year(page, "2026").click();
    await expect(total(page)).toHaveText(lira("589,50"));
    await form(page).locator("summary", { hasText: "Paylaş" }).click();
    const readClip = () => page.evaluate(() => navigator.clipboard.readText());
    await button(page, "Bağlantıyı kopyala").click();
    await expect.poll(readClip).toContain("ruleYear=2026");
    expect(await readClip()).toContain("day=2027-01-01");
    await page.goto(await readClip());
    await page.reload();
    await expect(total(page)).toHaveText(lira("589,50"));
    await expect(form(page)).toContainText("Kurallar: 31 Aralık 2026");
    await expect(assumptions(page)).toContainText("1 Ocak 2027");
});

test("a charge with no rate on a day gives that day no total", () => {
    const book = structuredClone(readBundle().ruleData.rules);
    for (const row of book["kupst.coefficient.licensed"]!)
        if (row.validFrom <= "2026-12-31") row.validUntil ??= "2026-12-31";
    book["kupst.coefficient.licensed"] = book[
        "kupst.coefficient.licensed"
    ]!.filter((row) => row.validFrom <= "2026-12-31") as never;
    const prices = [
        {
            hour: 12,
            dayAheadPrice: 2450,
            systemMarginalPrice: 3200,
            direction: "deficit" as const,
        },
    ];
    const view = viewOf(
        book,
        startOf(book, "2026-12-10", { "2026-12-10": prices }, "2026-12-30"),
    );
    expect(view.total).toBe(2076);
    expect(view.choices.map(({ year, amount }) => [year, amount])).toEqual([
        [2025, 1788],
        [2026, 2076],
        [2027, null],
    ]);
});

const noonRow = (price: number, smf = price) => [
    {
        hour: 12,
        dayAheadPrice: price,
        systemMarginalPrice: smf,
        direction: "balanced" as const,
    },
];

// The hour of `day` as the reader sees it on `today`, after picking the date.
function seenOn(
    book: typeof bundleRules,
    today: string,
    day: string,
    price: number,
) {
    const start = startOf(
        book,
        "2026-12-10",
        { "2026-12-10": noonRow(2450) },
        today,
    );
    const asked = reduce(book, start, { type: "requestDay", day });
    return reduce(book, asked, { type: "day", day, prices: noonRow(price) });
}

const chosenIn = (state: ReturnType<typeof seenOn>) => {
    const view = viewOf(bundleRules, state);
    return {
        ruleDate: view.ruleDate,
        years: view.choices.map(({ year }) => year),
        own: view.choices.find(
            ({ year }) => year === Number(view.day.slice(0, 4)),
        ),
    };
};
const allYears = [2025, 2026, 2027];

test("the hour's own year holds its own day whatever is chosen and whatever today is", () => {
    // The ceiling rose after both hours, on 5 April 2025 and 4 April 2026.
    for (const [today, hourDay] of [
        "2026-12-30",
        "2027-01-01",
        "2028-02-29",
    ].flatMap((today) => [
        [today, "2025-12-01"],
        [today, "2026-03-15"],
    ])) {
        let state = seenOn(bundleRules, today!, hourDay!, 3000);
        const before = chosenIn(state);
        expect(before.ruleDate, today).toBe(hourDay);
        expect(before.years, today).toEqual(allYears);
        const own = Number(hourDay!.slice(0, 4));
        for (const year of [2025, 2027, 2026, own]) {
            state = reduce(bundleRules, state, { type: "rules", year });
            const after = chosenIn(state);
            expect(after.years, today).toEqual(allYears);
            expect(after.own!.amount, today).toBe(before.own!.amount);
        }
        expect(chosenIn(state).ruleDate, today).toBe(hourDay);
    }
});

test("an old link's rule day counts only by its year and is written back as one", () => {
    const fields =
        "soldMwh=10&producedMwh=8&plan=10&dayAheadPrice=120&systemMarginalPrice=120&hour=12&direction=balanced&plant=licensed&linked=0&group=0&faults=0";
    for (const [today, day, ruleDay, ruleDate, written] of [
        ["2026-12-30", "2026-03-10", "2026-12-30", "2026-03-10", undefined],
        ["2026-12-30", "2027-01-10", "2026-10-31", "2026-12-30", 2026],
        ["2027-01-01", "2027-01-10", "2026-10-31", "2026-12-31", 2026],
        ["2027-01-01", "2026-12-10", "2025-06-01", "2025-12-31", 2025],
        ["2028-02-29", "2026-12-10", "2027-03-01", "2027-12-31", 2027],
    ] as const) {
        const start = seenOn(bundleRules, today, "2026-12-10", 120);
        const open = openLink(
            new URLSearchParams(`${fields}&day=${day}&ruleDay=${ruleDay}`),
            bundleRules,
            start,
        );
        let state = reduce(bundleRules, start, open!);
        const view = viewOf(bundleRules, state);
        expect(view.ruleDate, `${today} ${ruleDay}`).toBe(ruleDate);
        const link = linkFields(view) as Record<string, unknown>;
        expect(link.ruleDay).toBeUndefined();
        expect(link.ruleYear).toBe(written);
        // No year goes when another is chosen.
        state = reduce(bundleRules, state, { type: "rules", year: 2027 });
        expect(chosenIn(state).years).toEqual(allYears);
    }
});

test("a provisional plain formula marks its amount, not the page", () => {
    const book = structuredClone(bundleRules);
    const row = book["imbalance.formula"]!.find(
        ({ validFrom }) => validFrom === "2027-01-01",
    )!;
    row.formula = "plain";
    const view = viewOf(book, seenOn(book, "2027-01-02", "2027-01-01", 120));
    expect(view.unconfirmed.hour).toBe(true);
    expect(noticesOf(view)).not.toContain("Dengesizlik hesabı kesinleşmedi.");
});

test("sample days on both sides of the new year each use their own year's rules", () => {
    const start = startOf(
        bundleRules,
        "2026-12-10",
        { "2026-12-10": noonRow(2450) },
        "2027-01-02",
    );
    const openDay = (day: string) => {
        const prices = marketHours(day);
        expect(prices.length, day).toBeGreaterThan(0);
        const asked = reduce(bundleRules, start, { type: "requestDay", day });
        return viewOf(
            bundleRules,
            reduce(bundleRules, asked, { type: "day", day, prices }),
        );
    };
    const dec31 = openDay("2026-12-31");
    expect(dec31.ruleDate).toBe("2026-12-31");
    expect(dec31.rules.priceCeiling.value).toBe(4500);
    expect(dec31.rules.groupLimit.value).toBe(0.05);
    expect(dec31.unconfirmed.hour).toBe(false);

    const jan01 = openDay("2027-01-01");
    expect(jan01.ruleDate).toBe("2027-01-01");
    expect(jan01.rules.priceCeiling.value).toBe(7500);
    expect(jan01.rules.balancingPriceCeiling.value).toBe(6000);
    expect(jan01.rules.groupLimit.value).toBe(0.049);
    expect(jan01.unconfirmed.hour).toBe(true);
});

test("each figure says it is not final only where the outcome is open", async ({
    page,
}) => {
    await openAt(page, "2026-12-30T12:00:00+03:00");
    await year(page, "2027").click();
    await settings(page);
    await ptfField(page).fill("50");
    await smfField(page).fill("500");
    // The missing unit and this hour are settled; the surplus unit is open.
    await expect(form(page)).toContainText(
        /1\sMWh eksik 480\sTL, 1\sMWh fazla 153\sTL \(kesinleşmedi\)/,
    );
    await expect(price(page)).not.toContainText("Kesinleşmedi");
    await expect(year(page, "2027")).not.toContainText("kesinleşmedi");

    await smfField(page).fill("50");
    await form(page).getByLabel("Sistem yönü").selectOption("surplus");
    await made(page).fill("12");
    await expect(price(page)).toContainText("Kesinleşmedi");
    await expect(year(page, "2027")).toContainText("kesinleşmedi");
    await compare(page).click();
    await expect(compare(page).locator("..")).toContainText(
        /Kesinleşmedi: Bildirimde bu 2\sMWh için 212\sTL borç/,
    );

    await ptfField(page).fill("6000");
    await smfField(page).fill("5000");
    await made(page).fill("8");
    await expect(price(page)).not.toContainText("Kesinleşmedi");
    // A shortage at the balancing limit, with PTF not higher, is open.
    await smfField(page).fill("6000");
    // Equal prices ask for the direction again.
    await form(page).getByLabel("Sistem yönü").selectOption("deficit");
    await expect(price(page)).toContainText("Kesinleşmedi");

    await ptfField(page).fill("7500");
    // SMF at its ceiling under PTF does not tell the direction either.
    await form(page).getByLabel("Sistem yönü").selectOption("surplus");
    await expect(compare(page).locator("..")).toContainText(
        "Kesinleşmedi: Bildirimde",
    );
});

test("equal prices give an unlicensed plant its KÜPST without a direction prompt", async ({
    page,
}) => {
    await page.goto(guide.path);
    await settings(page);
    await field(page, "Sistem fiyatı (SMF, TL/MWh)").fill("2450");
    const prompt = form(page).getByText(/sistem yönü anlaşılmaz/);
    await expect(prompt).toBeVisible();
    await expect(prompt).toContainText("“Değiştir”");
    await form(page)
        .getByLabel("Santral türü")
        .selectOption("unlicensedTransmission");
    await field(page, "Gerçekleşen üretim (MWh)").fill("7");
    await expect(cost(page)).toHaveText(lira("49"));
    await expect(prompt).toHaveCount(0);
    await expect(assumptions(page)).toContainText(
        /Gün öncesi fiyatı \(PTF\)\s2\.450 · Sistem fiyatı \(SMF\)\s2\.450/,
    );
});

test("dragging SMF below PTF changes the direction with settings closed", async ({
    page,
}) => {
    await page.goto(guide.path);
    const smf = price(page).getByRole("slider", { name: /SMF/ });
    await expect(loss(page)).toHaveText(lira("1.884"));
    await smf.scrollIntoViewIfNeeded();
    const { x, y, width, height } = (await smf.boundingBox())!;
    await page.mouse.move(x + width * 0.65, y + height / 2);
    await page.mouse.down();
    await page.mouse.move(x + width * 0.2, y + height / 2, { steps: 8 });
    await page.mouse.up();
    await expect(loss(page)).toHaveText(lira("147"));
    await settings(page);
    await expect(field(page, "Sistem fiyatı (SMF, TL/MWh)")).toHaveValue(
        /^\d{3}$/,
    );
    await expect(form(page).getByLabel("Sistem yönü")).toHaveCount(0);
});

test("equal manual prices wait for direction and keep the SMF ruler usable", async ({
    page,
}) => {
    await page.goto(guide.path);
    await settings(page);
    await field(page, "Sistem fiyatı (SMF, TL/MWh)").fill("2450");
    await expect(loss(page)).toHaveText("—");
    await expect(total(page)).toHaveCount(0);
    await expect(form(page).getByLabel("Sistem yönü")).toHaveValue("");
    await expect(
        form(page).locator("summary", { hasText: "Paylaş" }),
    ).toHaveCount(0);
    await form(page).getByLabel("Sistem yönü").selectOption("deficit");
    await expect(loss(page)).toHaveText(lira("294"));
    await form(page).getByLabel("Saat", { exact: true }).selectOption("13");
    await expect(loss(page)).toHaveText("—");
    await form(page).getByLabel("Sistem yönü").selectOption("deficit");
    const ruler = price(page).getByRole("slider", { name: /SMF/ });
    await ruler.press("ArrowLeft");
    await expect(loss(page)).toHaveText(lira("147"));
    await ruler.press("ArrowRight");
    await expect(loss(page)).toHaveText("—");
    await ruler.press("ArrowRight");
    await expect(loss(page)).toHaveText(lira("347"));
});

test("sample day labels follow the values on screen", async ({ page }) => {
    await page.goto(guide.path);
    await day(page, "13 Aralık").click();
    await expect(form(page).getByText("Örnek", { exact: true })).toBeVisible();
    await made(page).fill("7");
    await day(page, "10 Aralık").click();
    await expect(
        form(page).getByText("Sizin hesabınız", { exact: true }),
    ).toBeVisible();
    await made(page).fill("8");
    await expect(form(page).getByText("Örnek", { exact: true })).toBeVisible();
});

test("assumptions bar wraps within two lines at 390 and Kim öder covers plant kinds and YEKDEM", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(guide.path);
    const bar = assumptions(page);
    await expect(bar).toBeVisible();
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
    await expect(form(page)).not.toContainText("YEKDEM");

    await made(page).fill("12");
    await expect(form(page)).toContainText(
        "Yenilenebilir enerji desteği (YEKDEM) kapsamındaysanız planı aşan üretimin desteği bazı saatlerde kesilebilir; bu tutara dahil değil.",
    );

    await settings(page);
    await expect(
        form(page).getByRole("link", { name: "EPİAŞ Şeffaflık Platformu" }),
    ).toBeVisible();
    const kind = form(page).getByLabel("Santral türü");
    await kind.selectOption("unlicensedDistribution");
    await expect(bar).not.toContainText("satış = plan");
    await expect(compare(page)).toHaveCount(0);
    await expect(form(page)).toContainText(
        "Bu tutar tek santrale çıkmaz. Satışı yapan tedarik şirketinin veya toplayıcının portföyüne hesaplanır; size kesinti olarak yansıyabilir.",
    );
    const selfLink = form(page).getByRole("link", {
        name: "Ek yükü kaçta çalıştırmalı? →",
    });
    await expect(selfLink).toHaveAttribute("href", "/tr/hesapla/oz-tuketim/");
    expect((await selfLink.boundingBox())!.height).toBeGreaterThanOrEqual(44);

    await kind.selectOption("unlicensedTransmission");
    await expect(form(page)).toContainText(
        "Kim öder? KÜPST'yi santral sahibi öder.",
    );
    await expect(form(page)).toContainText(
        "Dengesizlik, satışı yapan tedarik şirketine veya toplayıcıya yazılır.",
    );
});

test("a value that cannot be read takes the comparison away and is named outside the closed settings", async ({
    page,
}) => {
    await page.goto(guide.path);
    await settings(page);
    await field(page, "Üretim planı (KGÜP, MWh)").fill("x");
    await form(page).getByLabel("Tarih").fill("2026-12-20");
    await expect(field(page, "Gün öncesi fiyatı (PTF, TL/MWh)")).toHaveValue(
        "0",
    );
    await expect(assumptions(page)).toContainText("20 Aralık 2026");
    await expect(assumptions(page)).not.toContainText("2.450");
    await expect(compare(page)).toHaveCount(0);
    await expect(form(page)).toContainText(
        "“Değiştir” bölümündeki hatalı değeri düzeltin.",
    );
    await field(page, "Üretim planı (KGÜP, MWh)").fill("10");
    await expect(compare(page)).toBeVisible();
});

test("the comparison names no sale income for a net draw and the group's own statement for a member", async ({
    page,
}) => {
    await page.goto(guide.path);
    await settings(page);
    await sale(page).fill("0");
    await made(page).fill("-0,5");
    await field(page, "Gün öncesi fiyatı (PTF, TL/MWh)").fill("2000");
    await field(page, "Sistem fiyatı (SMF, TL/MWh)").fill("2200");
    await compare(page).click();
    await expect(compare(page).locator("..")).toContainText(
        /borç görürsünüz\. Aynı enerjinin PTF karşılığı 1\.000\sTL/,
    );
    await sale(page).fill("10");
    await made(page).fill("13");
    await form(page)
        .getByLabel(/Dengeden sorumlu grupta \(DSG\)/)
        .check();
    await expect(compare(page).locator("..")).toContainText(
        /Grup sorumlusunun bildiriminde grup sınırı dışındaki 2,35\sMWh için .* alacak yer alır\./,
    );
});

test("imbalance desktop bill reserves visible space on both sides of the plus in #tutar", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto(guide.path);
    await expect(loss(page)).toHaveText(lira("1.884"));
    await expect(page.locator("#tutar")).toContainText("192");
    await expect(total(page)).toHaveText(lira("2.076"));
    const spacing = await page.locator("#tutar").evaluate((bill) => {
        const items = [...bill.children] as HTMLElement[];
        const lossOut = items[0]!
            .querySelector("output")!
            .getBoundingClientRect();
        const kupstOut = items[1]!
            .querySelector("output")!
            .getBoundingClientRect();
        return {
            gap: kupstOut.left - lossOut.right,
        };
    });
    expect(
        spacing.gap,
        "real gap between 1.884 TL and 192 TL around +",
    ).toBeGreaterThanOrEqual(28);
});

test("January prices step at the day-ahead limit and cap a balanced hour", async ({
    page,
}) => {
    await page.goto(guide.path);
    await settings(page);
    const ptf = field(page, "Gün öncesi fiyatı (PTF, TL/MWh)");
    const smf = field(page, "Sistem fiyatı (SMF, TL/MWh)");
    await form(page).getByLabel("Tarih").fill("2027-01-01");
    await expect(ptf).toHaveValue("0");
    await expect(
        form(page).getByRole("link", { name: /15201/ }),
    ).toHaveAttribute("href", /epias\.com\.tr/);
    await ptf.fill("7500");
    await smf.fill("6000");
    const direction = form(page).getByLabel("Sistem yönü");
    await direction.selectOption("surplus");
    await expect(loss(page)).toHaveText(lira("1.222,50"));
    await expect(form(page).locator("#tutar")).toContainText("kesinleşmedi");
    await expect(form(page).getByRole("status", { name: "KÜPST" })).toHaveText(
        lira("450"),
    );
    const slider = price(page).getByRole("slider", { name: /SMF/ });
    await expect(slider).toHaveAttribute("max", "6000");
    await slider.scrollIntoViewIfNeeded();
    const { width, height } = (await slider.boundingBox())!;
    await slider.click({ position: { x: 1, y: height / 2 } });
    await expect(smf).toHaveValue("0");
    await slider.click({ position: { x: width - 1, y: height / 2 } });
    await expect(smf).toHaveValue("6000");
    await slider.press("Home");
    await expect(smf).toHaveValue("0");
    await slider.press("End");
    await expect(smf).toHaveValue("6000");
    await ptf.fill("6500");
    await direction.selectOption("surplus");
    await expect(loss(page)).toHaveText(lira("390"));
    await smf.fill("6000,01");
    await expect(smf).toHaveAccessibleDescription(/SMF için 0 ile 6\.000/);
    await expect(loss(page)).toHaveText("—");
    await ptf.fill("7000");
    await smf.fill("7000");
    await expect(loss(page)).toHaveText("—");
    await expect(total(page)).toHaveCount(0);
});

test("SMF at its ceiling under PTF asks for the direction", async ({
    page,
}) => {
    await page.goto(guide.path);
    await settings(page);
    const ptf = field(page, "Gün öncesi fiyatı (PTF, TL/MWh)");
    const smf = field(page, "Sistem fiyatı (SMF, TL/MWh)");
    const direction = form(page).getByLabel("Sistem yönü");
    await form(page).getByLabel("Tarih").fill("2027-01-02");
    await expect(ptf).toHaveValue("");
    await ptf.fill("7000");
    await smf.fill("6000");
    await expect(direction).toHaveValue("");
    await expect(loss(page)).toHaveText("—");
    await expect(form(page)).toContainText("sistem yönü anlaşılmaz");
    for (const [value, amount, long] of [
        ["deficit", "840", "1\\.180"],
        ["balanced", "420", "1\\.180"],
        ["surplus", "420", "1\\.360"],
    ] as const) {
        await direction.selectOption(value);
        await expect(loss(page)).toHaveText(lira(amount));
        await expect(form(page)).toContainText(
            new RegExp(`1\\sMWh fazla ${long}\\sTL`),
        );
    }
    await smf.fill("5900");
    await expect(direction).toHaveCount(0);
    // Surplus: 2 MWh short at 7.000 x 1,03, less the day-ahead 7.000.
    await expect(loss(page)).toHaveText(lira("420"));
});

test("a chosen direction counts only in the rule years whose prices do not decide it", async ({
    page,
}) => {
    await openAt(page, "2026-12-30T12:00:00+03:00");
    await settings(page);
    await form(page).getByLabel("Tarih").fill("2026-12-10");
    await ptfField(page).fill("7000");
    await smfField(page).fill("4500");
    const direction = form(page).getByLabel("Sistem yönü");
    await direction.selectOption("deficit");
    await expect(year(page, "2027")).toContainText("840 TL");

    await year(page, "2027").click();
    await expect(direction).toHaveCount(0);
    await expect(loss(page)).toHaveText(lira("420"));
    await expect(total(page)).toHaveText(lira("840"));

    await year(page, "2026").click();
    await expect(direction).toHaveValue("deficit");
});

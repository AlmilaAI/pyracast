import { expect, test, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import { readBundle } from "../src/lib/content/store";
import { formatDay, plantDay, shiftDay } from "../src/lib/format/time";
import { readCaseFragment } from "../src/features/public-site/instruments/case-fragment";
import { konyaDaylight } from "../src/features/public-site/instruments/kgup/daylight";
import {
    adviceOf,
    answerText,
    datedGates,
    gatesFor,
    leadOf,
    linkFields,
    openLink,
    start,
    summaryOf,
    viewOf,
    type State,
} from "../src/features/public-site/instruments/kgup/model";

const { rules } = readBundle().ruleData;
const path = "/tr/rehber/kgup/";
const newYear = "2027-01-01";
const istanbul = (day: string, time: string) =>
    new Date(`${day}T${time}+03:00`);

function read(time: string, state: Partial<State> = {}, day = "2026-12-31") {
    return viewOf(datedGates(rules, day, konyaDaylight), istanbul(day, time), {
        ...start,
        ...state,
    });
}
const said = (time: string, state: Partial<State> = {}) => {
    const view = read(time, state);
    return `${leadOf(view)} ${answerText(view)}`;
};

test("every hour closes for the sale 60 and for the plan 30 minutes before it, over both days", () => {
    const dated = datedGates(rules, "2026-12-31");
    expect(dated.map(({ day }) => day)).toEqual([
        "2026-12-31",
        newYear,
        "2027-01-02",
    ]);
    const midnight = istanbul(newYear, "00:00:00").getTime();
    const wrong = [];
    for (let at = -360; at < 1440; at++) {
        const now = new Date(midnight + at * 60_000 + 59_999);
        for (const hour of [0, 1, 8, 13, 17, 23]) {
            const view = viewOf(dated, now, {
                ...start,
                pick: { day: newYear, hour },
            });
            const plan = at < hour * 60 - 30;
            // The reader's hour gives way to the next day once all are shut.
            if (view.day !== newYear) {
                if (plan || at < 16 * 60 + 30) wrong.push({ at, hour });
                continue;
            }
            if (
                view.at !== at ||
                view.hour !== (at < 0 && !plan ? view.hour : hour) ||
                view.sale!.open !== at < hour * 60 - 60 ||
                view.plan.open !== plan
            )
                wrong.push({ at, hour });
        }
    }
    expect(wrong).toEqual([]);
    expect(gatesFor({}, newYear)).toBeNull();
    expect(datedGates({}, newYear)).toEqual([]);
});

test("the answer names what is still open in one sentence", () => {
    const at = (hour: number) => ({ pick: { hour } });
    expect(said("11:42:59")).toBe(
        "13:00–14:00 için satış 18 dk, plan 48 dk açık.",
    );
    expect(said("09:59:38")).toBe(
        "11:00–12:00 için satış 1 dk, plan 31 dk açık.",
    );
    expect(said("12:00:00", at(13))).toBe(
        "13:00–14:00 için satış kapandı, plan 30 dk açık.",
    );
    expect(said("12:30:00", at(13))).toBe(
        "13:00–14:00 için satış ve plan kapandı.",
    );
    expect(said("11:42:00", { ...at(13), ordered: true })).toBe(
        "13:00–14:00 için satış 18 dk açık, plan kilitli.",
    );
    expect(said("12:10:00", { ...at(13), ordered: true })).toBe(
        "13:00–14:00 için satış kapandı, plan kilitli.",
    );
    expect(said("16:29:59")).toBe(
        "17:00–18:00 için satış kapandı, plan 1 dk açık.",
    );
    expect(said("16:30:00")).toBe(
        "yarın 08:00–09:00 için satış 1 sa 30 dk sonra açılır, plan 15 sa açık.",
    );
    expect(said("18:00:00")).toBe(
        "yarın 08:00–09:00 için satış 13 sa, plan 13 sa 30 dk açık.",
    );
    expect(said("11:42:00", { plant: "transmission" })).toBe(
        "13:00–14:00 için plan 48 dk açık.",
    );
    expect(said("12:30:00", { ...at(13), plant: "distribution" })).toBe(
        "13:00–14:00 için plan kapandı.",
    );
});

test("an instruction counts only between its start at 17:00 and the close of the plan", () => {
    const ordered = { ordered: true };
    expect(read("16:59:59", ordered).ordered).toBe(false);
    expect(read("17:00:00", ordered).ordered).toBe(true);
    expect(read("12:29:59", { ...ordered, pick: { hour: 13 } }).ordered).toBe(
        true,
    );
    expect(read("12:30:00", { ...ordered, pick: { hour: 13 } }).canOrder).toBe(
        false,
    );
    const { hours } = read("11:42:00", { ...ordered, pick: { hour: 14 } });
    expect(hours.filter(({ plan }) => plan).map(({ id }) => id)).toEqual([
        13, 15, 16, 17,
    ]);
    // The order stays with its hour when the day turns under an open page.
    expect(
        read("20:40:00", { ...ordered, pick: { day: "2026-12-31", hour: 13 } })
            .ordered,
    ).toBe(false);
});

test("the advice says who acts and what is left to do", () => {
    const pick = { hour: 13 };
    const advice = (time: string, state: Partial<State> = {}) =>
        adviceOf(read(time, { pick, ...state }));
    expect(advice("11:42:00")).toContain("İkisini ayrı ayrı");
    expect(advice("12:10:00")).toContain("satış açığını kapatmaz");
    expect(advice("12:30:00")).toContain(
        "dengesizliğe ve plandan sapma bedeline (KÜPST)",
    );
    expect(advice("11:42:00", { ordered: true })).toContain("kesinleştirdi");
    expect(advice("16:40:00")).toContain("(GİP) açılınca");
    expect(advice("11:42:00", { plant: "aggregator" })).toContain(
        "toplayıcınız",
    );
    expect(advice("11:42:00", { plant: "distribution" })).toContain(
        "görevli tedarik",
    );
    expect(advice("11:42:00", { plant: "transmission" })).toContain(
        "TEİAŞ'a sorun",
    );
    expect(
        adviceOf(
            read("09:00:00", {
                plant: "transmission",
                pick: { hour: 13 },
                example: { day: newYear, at: -600 },
            }),
        ),
    ).toContain("kendiniz");
    expect(advice("12:30:00", { plant: "transmission" })).toBe(
        "Bu saatin planı artık düzeltilemez.",
    );
});

test("a link keeps the hour, the plant and a tried time, and refuses the rest", () => {
    const open = (text: string) => openLink(readCaseFragment("#case=" + text));
    expect(open("hour=13&plant=licensed")).toEqual({
        plant: "licensed",
        pick: { hour: 13 },
        ordered: false,
    });
    const tried = open("hour=13&plant=aggregator&at=700&ordered=1");
    expect(tried).toEqual({
        plant: "aggregator",
        pick: { hour: 13 },
        ordered: true,
        example: { at: 700 },
    });
    expect(linkFields(read("09:00:00", tried))).toEqual({
        hour: 13,
        plant: "aggregator",
        at: 700,
        ordered: 1,
    });
    expect(summaryOf(read("09:00:00", tried))).toContain("Örnek saat 11:40");
    expect(openLink(null)).toBe(start);
    for (const bad of [
        "hour=24&plant=licensed",
        "hour=&plant=licensed",
        "hour=1.5&plant=licensed",
        "hour=13&plant=toString",
        "hour=13",
        "plant=licensed",
    ])
        expect(open(bad), bad).toBe(start);
    for (const at of ["-121", "1440", "x", ""])
        expect(open(`hour=13&plant=licensed&at=${at}`).example).toBeUndefined();
    // In the evening a shared hour means tomorrow's.
    expect(read("21:00:00", { pick: { hour: 10 } })).toMatchObject({
        day: newYear,
        hour: 10,
    });
});

const instrument = (page: Page) =>
    page.getByRole("form", { name: "Satış ve plan için kalan süre" });
const answer = (page: Page) => page.locator("#kalan");
const hours = (page: Page) =>
    page.getByRole("slider", { name: "Teslim saati" });
const time = (page: Page) =>
    page.getByRole("slider", { name: "Saat kaç olsun?" });
const back = (page: Page) => page.getByRole("button", { name: "Şimdi'ye dön" });

async function open(page: Page, hash = "", at = "11:42:38") {
    await page.clock.setFixedTime(istanbul("2026-12-31", at));
    await page.goto(path + hash);
    await page.waitForLoadState("networkidle");
}

test("the present minute closes a gate and turns the year without a reload", async ({
    page,
}) => {
    await page.clock.pauseAt(istanbul("2026-12-31", "11:59:38"));
    await page.goto(path + "#case=hour=13&plant=licensed");
    await expect(answer(page)).toContainText("satış 1 dk, plan 31 dk açık.");
    await page.clock.fastForward(22_000);
    await expect(answer(page)).toContainText("satış kapandı, plan 30 dk açık.");
    await page.clock.fastForward("30:00");
    await expect(answer(page)).toContainText("satış ve plan kapandı.");
    await page.clock.fastForward("11:29:30");
    await expect(instrument(page)).toContainText("Şimdi 23:59");
    await expect(instrument(page)).toContainText("Yarın, 1 Ocak 2027");
    await expect(answer(page)).toContainText("13:00–14:00");
    await page.clock.fastForward("01:00");
    await expect(instrument(page)).toContainText("Şimdi 00:00");
    await expect(instrument(page)).toContainText("Bugün, 1 Ocak 2027");
});

test("a chosen hour keeps the clock, a tried time is named as an example", async ({
    page,
}) => {
    await open(page);
    await expect(page).toHaveTitle(
        "KGÜP nedir, saat kaça kadar bildirilir? | Pyracast",
    );
    const form = instrument(page);
    await expect(form).toContainText("Günün ilk açık saati:");
    await expect(hours(page)).toHaveValue("13");
    await hours(page).press("ArrowRight");
    await expect(answer(page)).toContainText(
        "14:00–15:00 için satış 1 sa 18 dk, plan 1 sa 48 dk açık.",
    );
    await expect(form).toContainText("‹ şimdi 11:42");
    await expect(back(page)).toBeHidden();

    await hours(page).press("ArrowLeft");
    await expect(time(page)).toHaveValue("702");
    const box = (await time(page).boundingBox())!;
    // The words and times on the track do not stand in the way of the hand.
    await page.mouse.click(box.x + box.width * 0.2, box.y + 12);
    await expect(form).toContainText("Örnek saat 11:");
    await back(page).click();
    await page.mouse.click(box.x + box.width * 0.6, box.y + box.height / 2);
    await expect(form).toContainText("Örnek saat 12:1");
    await expect(answer(page)).toContainText("satış kapandı, plan");
    await expect(time(page)).toHaveAttribute(
        "aria-valuetext",
        /^12:1\d: satış kapandı/,
    );
    await time(page).press("End");
    await expect(form).toContainText("Örnek saat 13:00");
    await expect(answer(page)).toContainText("satış ve plan kapandı.");
    await time(page).press("Home");
    await expect(form).toContainText("Örnek saat 11:00");
    await back(page).click();
    await expect(form).toContainText("Şimdi 11:42");
    await expect(answer(page)).toContainText("satış 18 dk, plan 48 dk açık.");
});

test("a column empties with the gates of its hour, and only the closing moves under a drag", async ({
    page,
}) => {
    await open(page, "#case=hour=13&plant=licensed&at=719");
    const column = instrument(page).locator("li[data-active=true]");
    const shut = () =>
        column.evaluate((item) => item.style.getPropertyValue("--shut"));
    expect(await shut()).toBe("0");
    await time(page).press("ArrowRight");
    expect(await shut()).toBe("50");
    for (let minute = 0; minute < 30; minute++)
        await time(page).press("ArrowRight");
    expect(await shut()).toBe("100");

    const box = (await time(page).boundingBox())!;
    await page.mouse.move(box.x + box.width / 2, box.y + 20);
    await page.mouse.down();
    await page.mouse.move(box.x + box.width / 4, box.y + 20, { steps: 4 });
    const sun = instrument(page).locator("[data-seen] >> nth=0");
    await expect(sun).toHaveCSS("transition-duration", "0s");
    await expect(column.locator("i")).toHaveCSS("transition-duration", "0.2s");
    await page.mouse.up();
    await expect(sun).toHaveCSS("transition-duration", "0.4s, 0.2s");
    await page.emulateMedia({ reducedMotion: "reduce" });
    await expect(sun).toHaveCSS("transition-duration", "0s");
    await expect(column.locator("i")).toHaveCSS("transition-duration", "0s");
});

test("an instruction locks the plan of the chosen hour alone", async ({
    page,
}) => {
    await open(page);
    const order = page.getByRole("button", {
        name: "TEİAŞ talimatı geldi (planı kilitler)",
    });
    await order.click();
    await expect(order).toHaveAttribute("aria-pressed", "true");
    await expect(answer(page)).toContainText("satış 18 dk açık, plan kilitli.");
    await expect(page.getByRole("status").first()).toContainText(
        "kesinleştirdi",
    );
    await order.click();
    await expect(answer(page)).toContainText("plan 48 dk açık.");
    await order.click();
    await hours(page).press("End");
    await expect(answer(page)).toContainText("17:00–18:00");
    await expect(order).toHaveAttribute("aria-pressed", "false");
    await hours(page).press("Home");
    await expect(answer(page)).toContainText("08:00–09:00");
    await expect(order).toBeDisabled();
});

test("a plant that does not sell sees only its plan, a night hour is one press away", async ({
    page,
}) => {
    await open(page);
    const form = instrument(page);
    await page.getByLabel("Santral türü").selectOption("distribution");
    await expect(answer(page)).toHaveText(
        /^13:00–14:00 için plan 48 dk açık\.\s*$/,
    );
    await expect(form.getByText("Yalnız plan")).toBeHidden();
    await expect(form).toContainText("görevli tedarik şirketiniz");
    await page.getByLabel("Santral türü").selectOption("licensed");
    await form.getByText("Gece saatleri", { exact: true }).click();
    await form.getByRole("button", { name: "22:00" }).click();
    await expect(answer(page)).toContainText(
        "22:00–23:00 için satış 9 sa 18 dk",
    );
    await expect(hours(page)).toHaveAttribute(
        "aria-valuetext",
        "Gece saati seçili",
    );
});

test("in the last hours of light the page turns to tomorrow, whose sale opens at 18:00", async ({
    page,
}) => {
    await open(page, "", "16:45:00");
    await expect(instrument(page)).toContainText("Yarın, 1 Ocak 2027");
    await expect(answer(page)).toContainText(
        "satış 1 sa 15 dk sonra açılır, plan 14 sa 45 dk açık.",
    );
    await expect(instrument(page)).toContainText("henüz açılmadı");
    await page.getByLabel("Santral türü").selectOption("transmission");
    await expect(instrument(page)).toContainText("TEİAŞ'a sorun");
});

test("the long day of June keeps every hour in reach at 320 px", async ({
    page,
}) => {
    await page.setViewportSize({ width: 320, height: 844 });
    await page.clock.setFixedTime(istanbul("2027-06-21", "04:00:00"));
    await page.goto(path);
    await page.waitForLoadState("networkidle");
    await expect(instrument(page)).toContainText("21 Haziran 2027");
    // Every label keeps its two digits on one line.
    const labels = instrument(page).locator("li[data-active] b");
    const heights = await labels.evaluateAll((all) =>
        all.map((label) => {
            const range = document.createRange();
            range.selectNodeContents(label);
            return range.getClientRects().length;
        }),
    );
    expect(new Set(heights)).toEqual(new Set([1]));
    await hours(page).press("Home");
    const first = Number(await hours(page).inputValue());
    await hours(page).press("End");
    const last = Number(await hours(page).inputValue());
    expect(last - first).toBeGreaterThan(12);
    await expect(instrument(page).locator("li[data-active=true]")).toHaveText(
        new RegExp(String(last)),
    );
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBe(320);
});

test("the cost of a missed correction leads to both calculators with its hour", async ({
    page,
}) => {
    await open(page);
    const links = [
        [/^1\.884,00\sTL dengesizlik$/, "1.884"],
        [/^192,00\sTL plandan sapma bedeli \(KÜPST\)$/, "192,00"],
    ] as const;
    for (const [name, amount] of links) {
        const href = await instrument(page)
            .getByRole("link", { name })
            .getAttribute("href");
        await page.goto(href!);
        await expect(page.getByRole("main")).toContainText("10 Aralık 2026");
        await expect(page.locator("form").first()).toContainText(amount);
        await open(page);
    }
});

test("a delay moves the offers and the price past the plan, which stands still", async ({
    page,
}) => {
    await open(page);
    const section = page.locator("#yarin");
    await expect(section).toContainText(
        "Sisteme erişemiyorsanız yarının üretim planını (KGÜP) ve kullanılabilir gücünü (EAK) 14.30'a kadar Bölgesel Yük Tevzi Merkezine (BYTM) bildirin.",
    );
    const door = (id: string) => section.locator("#" + id);
    const place = (id: string) =>
        door(id).evaluate((item) =>
            Number(item.style.getPropertyValue("--down")),
        );
    await expect(door("gop")).toHaveText("12:30 GÖP teklifi48 dk kaldı");
    await expect(section).toContainText(
        "Kesin fiyattan plan sınırına 1 sa 30 dk",
    );
    const plan = await place("eak");
    expect(await place("kesin")).toBeLessThan(plan);
    await section.getByRole("switch", { name: /GÖP\) 105 dk/ }).check();
    await expect(door("gop")).toContainText("14:15");
    await expect(door("kesin")).toContainText("15:45");
    await expect(door("eak")).toHaveText(
        "15:30 KGÜP ve kullanılabilir güç (EAK)",
    );
    expect(await place("eak")).toBe(plan);
    expect(await place("kesin")).toBeGreaterThan(plan);
    await expect(section).toContainText("fiyatı beklemeden");
    await expect(section).toContainText("1 Ocak 2027 itibarıyla");

    await section.getByText("Bütün saatler ve dayanakları").click();
    const row = (name: string) => section.getByRole("row", { name });
    await expect(row("GİP kapanır")).toContainText("Teslimden 60 dk önce");
    await expect(row("Son KGÜP güncellemesi")).toContainText(
        "GİP kapanışından 30 dk sonra",
    );
    await expect(row("Planı kilitleyen talimat")).toContainText("71/3");
    await expect(row("En uzun GÖP gecikmesi")).toContainText("105 dk");
});

for (const width of [320, 390]) {
    test(`the 18:00 opening clears the chart explanation at ${width} px`, async ({
        page,
    }) => {
        await page.setViewportSize({ width, height: 844 });
        await open(page, "", "17:55:00");
        const chart = page.locator("#yarin");
        const opening = chart.locator("#gip-acilis");
        const note = chart.getByText(/Kesin fiyattan plan sınırına/);
        const box = (await opening.boundingBox())!;
        expect
            .soft(box.y + box.height)
            .toBeLessThanOrEqual((await note.boundingBox())!.y);
        await expect(opening).toContainText("18:00 GİP açılır");
        await expect(chart.getByText(/Satış · EPİAŞ/)).toContainText(
            "Gün içi piyasa (GİP)",
        );
    });
}

test("after the last door of the day nothing is counted down", async ({
    page,
}) => {
    await page.clock.setFixedTime(istanbul(newYear, "18:00:00"));
    await page.goto(path);
    const section = page.locator("#yarin");
    await expect(section.locator('[data-past="true"]')).toHaveCount(5);
    await expect(section.locator("ul")).not.toContainText(["kaldı", "kaldı"]);
});

test("a shared case opens as it was", async ({ page, context }) => {
    await context.grantPermissions(["clipboard-write", "clipboard-read"]);
    await open(page, "#case=hour=13&plant=aggregator&at=730");
    await expect(instrument(page)).toContainText("Örnek saat 12:10");
    await expect(page.getByLabel("Santral türü")).toHaveValue("aggregator");
    await instrument(page).getByText("Paylaş", { exact: true }).click();
    const copied = () => page.evaluate(() => navigator.clipboard.readText());
    await page.getByRole("button", { name: "Bağlantıyı kopyala" }).click();
    await expect
        .poll(copied)
        .toContain("#case=hour=13&plant=aggregator&at=730");
    await page.getByRole("button", { name: "Özeti kopyala" }).click();
    await expect.poll(copied).toContain("satış kapandı, plan 20 dk açık.");
    await page.evaluate(() => {
        location.hash = "case=hour=99";
    });
    await expect(instrument(page)).toContainText("Şimdi 11:42");
});

test.describe("a phone", () => {
    test.use({
        hasTouch: true,
        isMobile: true,
        viewport: { width: 390, height: 844 },
    });

    test("a swipe down the page changes neither the hour nor the time", async ({
        page,
    }) => {
        await open(page);
        const cdp = await page.context().newCDPSession(page);
        for (const range of [hours(page), time(page)]) {
            await expect(range).toHaveCSS("touch-action", "pan-y pinch-zoom");
            await range.evaluate((element) =>
                element.scrollIntoView({
                    block: "center",
                    behavior: "instant",
                }),
            );
            const before = await page.evaluate(() => scrollY);
            const box = (await range.boundingBox())!;
            const x = box.x + box.width * 0.8;
            const y = box.y + box.height / 2;
            const send = (type: "touchStart" | "touchMove", dx = 0, dy = 0) =>
                cdp.send("Input.dispatchTouchEvent", {
                    type,
                    touchPoints: [{ x: x + dx, y: y + dy }],
                });
            await send("touchStart");
            for (let step = 1; step <= 8; step++)
                await send("touchMove", step / 4, -25 * step);
            // Chromium flings on lift unless the finger has rested for 80 ms, and scrollIntoView does not stop a fling.
            await page.waitForTimeout(100);
            await cdp.send("Input.dispatchTouchEvent", {
                type: "touchEnd",
                touchPoints: [],
            });
            await expect
                .poll(() => page.evaluate(() => scrollY))
                .toBeGreaterThan(before);
        }
        await expect(hours(page)).toHaveValue("13");
        await expect(back(page)).toBeHidden();
    });

    test("a tap picks the column under the finger, and the answer stays in sight", async ({
        page,
    }) => {
        await open(page);
        await expect(answer(page)).toBeInViewport({ ratio: 1 });
        const box = (await hours(page).boundingBox())!;
        await page.touchscreen.tap(
            box.x + (box.width * 9.5) / 11,
            box.y + box.height / 2,
        );
        await expect(hours(page)).toHaveValue("16");
        await time(page).evaluate((element) =>
            element.scrollIntoView({ block: "start", behavior: "instant" }),
        );
        await expect(instrument(page)).toContainText(
            "Şimdi 11:42 · 16:00–17:00 için",
        );
    });
});

for (const [width, colorScheme] of [
    [320, "dark"],
    [390, "light"],
    [1440, "light"],
] as const) {
    test(`the page fits and is accessible at ${width} px`, async ({ page }) => {
        await page.emulateMedia({ colorScheme });
        await page.setViewportSize({ width, height: 844 });
        await open(page);
        for (const text of ["Gece saatleri", "Bütün saatler ve dayanakları"])
            await page.getByText(text, { exact: true }).click();
        // The sticky bar covers whatever stands under it.
        await page.evaluate(() => scrollTo({ top: 0, behavior: "instant" }));
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBe(width);
        expect(await accessibilityViolations(page)).toEqual([]);
    });
}

test("without scripts the answer, the drawing and every term remain", async ({
    browser,
    baseURL,
}) => {
    const context = await browser.newContext({
        baseURL,
        javaScriptEnabled: false,
        viewport: { width: 320, height: 844 },
    });
    try {
        const page = await context.newPage();
        await page.goto(path);
        await expect(page.locator("main header p")).toContainText("15:30");
        await expect(instrument(page)).toContainText("Sayfa açıldığında", {
            useInnerText: true,
        });
        await expect(answer(page)).toContainText("plan");
        await expect(
            page.locator(
                "main :is(button, input, select):visible, main form details:visible",
            ),
        ).toHaveCount(0);
        for (const id of "gop eak kgup gip kudup dgp yal yat dbp erteleme".split(
            " ",
        ))
            await expect(page.locator("#" + id)).toHaveCount(1);
        for (const term of [
            "GÖP (Gün Öncesi Piyasası)",
            "EAK (emre amade kapasite)",
            "GİP (Gün İçi Piyasası)",
            "KUDÜP (kesinleşmiş uzlaştırma dönemi",
            "DGP (Dengeleme Güç Piyasası)",
            "YAL (yük alma)",
            "YAT (yük atma)",
            "Dâhilî Bilgi Platformunda (DBP)",
        ])
            await expect(page.locator("article")).toContainText(term);
    } finally {
        await context.close();
    }
});

test("KGÜP counts no bilateral notice down and sends an aggregated plant to its aggregator at once", async ({
    page,
}) => {
    await open(page, "#case=hour=12&plant=aggregator", "17:00:00");
    await expect(instrument(page)).toContainText("sonra açılır");
    await expect(page.locator("main")).not.toContainText("İkili anlaşma");
    await expect(page.locator("main")).toContainText(
        "dâhilî bilgiyi derhâl toplayıcınıza bildirin",
    );
});

test("KGÜP uses named Konya seasonal daylight without promising sunshine after winter sunset", async ({
    page,
}) => {
    // Winter: 30 Dec 2026 15:53 TRT (Konya sunrise ~08:03, sunset ~17:38)
    await page.clock.install({ time: new Date("2026-12-30T12:53:00Z") });
    await page.goto(path);
    const form = instrument(page);
    await expect(form).toContainText("Günün ilk açık saati:");
    await expect(form).not.toContainText("güneşli saati");
    await expect(form).toContainText("Konya");
    const cols = await form.locator("ol li b").allTextContents();
    expect(cols[0]).toBe("08");
    expect(cols.at(-1)).toBe("17");
    const heights = await form.locator("ol li").evaluateAll((els) =>
        els.map((el) => ({
            hour: el.querySelector("b")?.textContent?.trim(),
            tall: Number(getComputedStyle(el).getPropertyValue("--tall")),
        })),
    );
    const h12 = heights.find((h) => h.hour === "12")!.tall;
    const h17 = heights.find((h) => h.hour === "17")!.tall;
    expect(h17).toBeLessThan(h12 * 0.45);

    // After winter sunset (17:45 TRT) and year turn (31 Dec 17:45 -> rolls to 1 Jan 2027 08:00–09:00)
    await page.clock.setFixedTime(new Date("2026-12-31T14:45:00Z"));
    await page.goto(path);
    await expect(form).toContainText("Yarının ilk açık saati:");
    await expect(form).toContainText("1 Ocak 2027 · Konya");
    await expect(answer(page)).toContainText("08:00–09:00");
    // Sun is hidden outside rise/set
    await expect(form.locator('[data-seen="false"]').first()).toBeAttached();

    // Summer: 21 June 2027 10:00 TRT (Konya sunrise ~05:24, sunset ~20:15 -> 16 daylight hours 05..20)
    await page.clock.setFixedTime(new Date("2027-06-21T07:00:00Z"));
    await page.goto(path);
    await expect(form).toContainText("21 Haziran 2027 · Konya");
    await expect(form.locator('[data-stale="true"]')).toHaveCount(0);
    const summerCols = await form.locator("ol li b").allTextContents();
    expect(summerCols[0]).toBe("05");
    expect(summerCols.at(-1)).toBe("20");
    expect(summerCols.length).toBe(16);
    const summerHeights = await form.locator("ol li").evaluateAll((els) =>
        els.map((el) => ({
            hour: el.querySelector("b")?.textContent?.trim(),
            tall: Number(getComputedStyle(el).getPropertyValue("--tall")),
        })),
    );
    const s12 = summerHeights.find((h) => h.hour === "12")!.tall;
    const s20 = summerHeights.find((h) => h.hour === "20")!.tall;
    expect(s20).toBeLessThan(s12 * 0.35);
});

test("KGÜP forces server-independent expiry, withholds sharing on 503, keeps pinned examples across refreshes, and returns to live time", async ({
    page,
    context,
}) => {
    await context.grantPermissions(["clipboard-read", "clipboard-write"]);
    const readClip = () => page.evaluate(() => navigator.clipboard.readText());

    // Read the server's actual current Istanbul date so expiry is forced independently of the calendar.
    const probe = await page.request.get(path);
    const serverDateHeader = probe.headers()["date"];
    expect(serverDateHeader).toBeTruthy();
    const serverDay = plantDay(
        "Europe/Istanbul",
        0,
        new Date(serverDateHeader!),
    );
    // Pick a winter date guaranteed outside the server's 3-day window (25 Jan 2027 unless server is near it).
    const expiredDay =
        serverDay >= "2027-01-22" && serverDay <= "2027-01-28"
            ? "2027-02-08"
            : "2027-01-25";
    const expectedExpired = viewOf(
        datedGates(rules, expiredDay, konyaDaylight),
        istanbul(expiredDay, "16:45"),
        start,
    );
    const expectedExpiredSpan = `${String(expectedExpired.hour).padStart(2, "0")}:00–${String((expectedExpired.hour + 1) % 24).padStart(2, "0")}:00`;

    // 1. Expired browser date with 503 failure must NOT expose borrowed deadlines or allow sharing.
    let fail = true;
    await page.route("**/kgup-gates.json*", async (route) => {
        if (fail) {
            await route.fulfill({ status: 503, body: "" });
        } else {
            await route.continue();
        }
    });
    await page.clock.install({ time: istanbul(expiredDay, "16:45") });
    await page.goto(path);
    const form = instrument(page);
    await expect(form.locator('[data-stale="true"]')).toBeVisible();
    await expect(form).toContainText("yenilenemedi");
    await expect(answer(page)).not.toContainText("08:00–09:00");
    await expect(answer(page)).not.toContainText(expectedExpiredSpan);
    await expect(form.getByText("Paylaş", { exact: true })).toHaveCount(0);
    await expect(
        form.getByRole("button", { name: "Özeti kopyala" }),
    ).toHaveCount(0);

    // Retry succeeds -> shows exact refreshed Konya day/hour and clipboard matches.
    fail = false;
    await form.getByRole("button", { name: "Tekrar dene" }).click();
    await expect(form.locator('[data-stale="true"]')).toHaveCount(0);
    await expect(form).toContainText(
        `Bugün, ${formatDay("tr", expiredDay)} · Konya`,
    );
    await expect(answer(page)).toContainText(`${expectedExpiredSpan} için`);
    await form.getByText("Paylaş", { exact: true }).click();
    await form.getByRole("button", { name: "Özeti kopyala" }).click();
    await expect.poll(readClip).toContain(`${expectedExpiredSpan} için`);

    // 2. Pin an example with ArrowRight on "Saat kaç olsun?", advance +24h and +96h:
    //    - At +24h the pinned day is labelled by date (no false "Bugün,") and keeps its exact gates.
    //    - At +96h the 200 refresh loads live days without wiping the pinned day or hanging on "yükleniyor…".
    //    - Clicking "Şimdi'ye dön" immediately shows the refreshed live date.
    const slider = form.getByRole("slider", { name: "Saat kaç olsun?" });
    await slider.focus();
    await page.keyboard.press("ArrowRight");
    await expect(
        form.getByRole("button", { name: "Şimdi'ye dön" }),
    ).toBeVisible();

    await page.clock.fastForward(24 * 3_600_000);
    await expect(form.locator('[data-stale="true"]')).toHaveCount(0);
    await expect(form).toContainText(`${formatDay("tr", expiredDay)} · Konya`);
    await expect(form).not.toContainText(
        `Bugün, ${formatDay("tr", expiredDay)}`,
    );

    const plus4Day = shiftDay(expiredDay, 4);
    await page.clock.fastForward(72 * 3_600_000);
    // Advance three extra minute ticks to verify it never hangs on "yükleniyor…"
    await page.clock.fastForward(3 * 60_000);
    await expect(form.locator('[data-stale="true"]')).toHaveCount(0);
    await expect(answer(page)).not.toContainText("yükleniyor");
    await expect(form).toContainText(`${formatDay("tr", expiredDay)} · Konya`);

    await form.getByRole("button", { name: "Şimdi'ye dön" }).click();
    await expect(form.locator('[data-stale="true"]')).toHaveCount(0);
    await expect(form).toContainText(
        `Bugün, ${formatDay("tr", plus4Day)} · Konya`,
    );
    await expect(form.getByText("Paylaş", { exact: true })).toBeVisible();

    // 3. Tab left open across +4 more days with 503 failure -> withholds sharing until retry succeeds.
    const plus8Day = shiftDay(expiredDay, 8);
    fail = true;
    await page.clock.fastForward(96 * 3_600_000);
    await expect(form.locator('[data-stale="true"]')).toBeVisible();
    await expect(form).toContainText("yenilenemedi");
    await expect(form.getByText("Paylaş", { exact: true })).toHaveCount(0);
    await expect(answer(page)).not.toContainText("sonra açılır");

    fail = false;
    await form.getByRole("button", { name: "Tekrar dene" }).click();
    await expect(form.locator('[data-stale="true"]')).toHaveCount(0);
    await expect(form).toContainText(
        `Bugün, ${formatDay("tr", plus8Day)} · Konya`,
    );
    await expect(form.getByText("Paylaş", { exact: true })).toBeVisible();
});

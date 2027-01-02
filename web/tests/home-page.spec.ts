import { readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import type { Locator, Page } from "@playwright/test";
import plants from "../src/features/public-site/licensed-plants.json";
import {
    matchPlants,
    type Plant,
} from "../src/features/public-site/match-plant";
import { signUpPath } from "../src/lib/chosen-plant";
import { accessibilityViolations } from "./support/accessibility";
import { cutTexts, lowTargets } from "./support/layout";
import { makeTempReleaseRoot, withLiveServer } from "./support/live-server";
import { expect, test } from "./support/test";
import { downloadedRows } from "./support/workbook";

const languages = ["tr", "en"] as const;
type Language = (typeof languages)[number];
const home = { tr: "/tr/", en: "/" } as const;
const words = {
    tr: {
        clock: "Yarınki saat · Konya",
        now: "Bu saat",
        outage: "Arıza 13:00–15:00",
        allHours: "24 saati göster",
        plant: "Santral adı veya EIC",
        start: "Ücretsiz deneyin",
        next: "Devam edin",
        clear: "Temizle",
        signUp: "Hesap açın",
        excel: "Excel indir",
        copy: "24 saati kopyala",
        copied: "24 saat kopyalandı",
        select: "Seçili sütunu kopyalayın",
    },
    en: {
        clock: "Tomorrow’s hour · Konya",
        now: "This hour",
        outage: "Outage 13:00–15:00",
        allHours: "Show 24 hours",
        plant: "Plant name or EIC code",
        start: "Start free trial",
        next: "Continue",
        clear: "Clear",
        signUp: "Create account",
        excel: "Download Excel",
        copy: "Copy 24 hours",
        copied: "24 hours copied",
        select: "Copy the selected column",
    },
} as const;
// The browser of these tests stands at 15:00 in Türkiye on 10 November 2026, the example at the 11th.
const day = {
    date: "2026-11-11",
    tr: "11 Kasım 2026",
    en: "11 November 2026",
} as const;

const clockOf = (page: Page, language: Language) =>
    page.getByRole("slider", { name: words[language].clock });
const forecast = (page: Page) => page.locator("#how");
/** What the table says for one hour. */
const hourCell = (page: Page, hour: string) =>
    forecast(page).getByRole("row", { name: hour }).getByRole("cell").last();
const kwh = (text: string) => Number(text.replace(",", ""));
const button = (page: Page, name: string) => page.getByRole("button", { name });

async function open(page: Page, language: Language) {
    await page.goto(home[language]);
    // The browser has taken over once the server's day gives way to the day of this test.
    await expect(
        forecast(page).getByText(day[language], { exact: true }),
    ).toBeVisible();
}

async function box(locator: Locator) {
    await locator.scrollIntoViewIfNeeded();
    return (await locator.boundingBox())!;
}

test("plant matches tolerate Turkish and ASCII letters and partial EIC codes", () => {
    const entries = [
        { name: "IŞIĞIM ÇÖZÜM İKİ", eic: "40WTEST-A", province: "İzmir" },
    ];
    for (const text of [
        "ışığım",
        "isigim",
        "cozum iki",
        "İKİ",
        " 40wtest-a ",
        "TEST",
        "izmir",
    ])
        expect(matchPlants(entries, text)).toEqual(entries);
    expect(matchPlants(entries, "absent")).toEqual([]);
});

test("plant matches take any separator and the words of a plant in any order", () => {
    const entries = [
        { name: "Deniz-1 GES", eic: "40W000000011111A", province: "İzmir" },
        { name: "Deniz-12 GES", eic: "40W000000011112B", province: "İzmir" },
        { name: "G4-Ova-3 GES", eic: "40W000000022221C", province: "Niğde" },
        { name: "G4-Ova-4 GES", eic: "40W000000022222D", province: "Niğde" },
        { name: "Ova GES", eic: "40W000000033334E", province: "Konya" },
    ];
    const found = (text: string) =>
        matchPlants(entries, text).map(({ name }) => name);
    expect(found("deniz 1")).toEqual(["Deniz-1 GES", "Deniz-12 GES"]);
    expect(found("Deniz 1 GES")).toEqual(["Deniz-1 GES"]);
    expect(found("deniz12")).toEqual(["Deniz-12 GES"]);
    expect(found("g4 ova 4")).toEqual(["G4-Ova-4 GES"]);
    expect(found("konya ova")).toEqual(["Ova GES"]);
    expect(found("40W 0000 0003 3334E")).toEqual(["Ova GES"]);
    expect(found("Ova GES · Konya · 40W00000003333")).toEqual(["Ova GES"]);
    expect(found("ova mersin")).toEqual([]);
});

for (const language of languages)
    test(`the finder carries a plant chosen by keyboard into sign-up in ${language}`, async ({
        page,
    }) => {
        const { plant: label, next } = words[language];
        const plant = plants.find(({ province }) => province !== "Konya")!;
        await open(page, language);
        const input = page.getByRole("combobox", { name: label });
        await input.fill(plant.province);
        const options = page.getByRole("option");
        await expect(options).toHaveCount(
            matchPlants(plants, plant.province).length,
        );
        await input.fill(plant.eic);
        await expect(options).toHaveCount(1);
        await expect(
            page.getByText(language === "tr" ? "1 santral" : "1 plant", {
                exact: true,
            }),
        ).toBeAttached();
        await input.press("ArrowDown");
        await expect(options).toHaveAttribute("aria-selected", "true");
        await input.press("Enter");
        await expect(input).toHaveValue(`${plant.name} · ${plant.province}`);
        await expect(button(page, next)).toBeFocused();
        await page.route("**/app/?signup=1*", (route) =>
            route.fulfill({ body: "" }),
        );
        await button(page, next).press("Enter");
        await expect(page).toHaveURL(signUpPath(language, plant.eic));
        expect(
            await page.evaluate(() =>
                sessionStorage.getItem("pyracast.chosenPlant"),
            ),
        ).toBe(plant.eic);
    });

test("a typed name takes the visitor to its plant first, an unknown one to sign-up", async ({
    page,
}) => {
    await open(page, "tr");
    const input = page.getByRole("combobox", { name: words.tr.plant });
    const start = button(page, words.tr.start);
    await input.fill("konya");
    await expect(page.getByRole("option").first()).toBeVisible();
    await start.click();
    await expect(input).toBeFocused();
    await expect(page.getByRole("option").first()).toBeVisible();
    await page.getByRole("option").first().click();
    await expect(button(page, words.tr.next)).toBeFocused();
    // Writing again drops the choice.
    await input.fill("böyle bir santral yok");
    await expect(
        page.getByText(
            "Eşleşme yok. Santralinizi kayıt sırasında ekleyebilirsiniz.",
        ),
    ).toBeVisible();
    await input.press("Escape");
    await expect(input).toHaveAttribute("aria-expanded", "false");
    await page.route("**/app/?signup=1*", (route) =>
        route.fulfill({ body: "" }),
    );
    await start.click();
    await expect(page).toHaveURL(signUpPath("tr", ""));
    expect(
        await page.evaluate(() =>
            sessionStorage.getItem("pyracast.chosenPlant"),
        ),
    ).toBeNull();
});

for (const language of languages)
    test(`a chosen plant can be cleared in ${language}`, async ({ page }) => {
        const { plant: label, start, next, clear } = words[language];
        const plant = plants[0]!;
        await page.setViewportSize({ width: 320, height: 640 });
        await open(page, language);
        await expect(button(page, clear)).toHaveCount(0);
        const input = page.getByRole("combobox", { name: label });
        await input.fill(plant.eic);
        await page.getByRole("option").click();
        await expect(button(page, next)).toBeVisible();
        // As after a way back from sign-up.
        await page.evaluate(
            ({ eic, name }) => {
                sessionStorage.setItem("pyracast.chosenPlant", eic);
                sessionStorage.setItem("pyracast.chosenPlantName", name);
            },
            { eic: plant.eic, name: plant.name },
        );
        const { width, height } = await box(button(page, clear));
        expect(Math.min(width, height)).toBeGreaterThanOrEqual(44);
        await button(page, clear).click();
        await expect(input).toHaveValue("");
        await expect(input).toBeFocused();
        await expect(button(page, start)).toBeVisible();
        await expect(button(page, clear)).toHaveCount(0);
        expect(await page.evaluate(() => sessionStorage.length)).toBe(0);
    });

for (const language of languages)
    test(`every link to sign-up carries the plant chosen on this visit in ${language}`, async ({
        page,
    }) => {
        const { plant: label, signUp } = words[language];
        const plant = plants[0]!;
        const carried = () =>
            page.evaluate(() => sessionStorage.getItem("pyracast.chosenPlant"));
        const footer = page
            .getByRole("contentinfo")
            .getByRole("link", { name: signUp });
        const unlicensed = page
            .locator("#plants-info")
            .getByRole("link", { name: signUp });
        await page.route("**/app/?signup=1*", (route) =>
            route.fulfill({ body: "" }),
        );
        await open(page, language);
        await page.getByRole("combobox", { name: label }).fill(plant.eic);
        await page.getByRole("option").click();
        await footer.click();
        await expect(page).toHaveURL(signUpPath(language, plant.eic));
        expect(await carried()).toBe(plant.eic);

        // The tab still remembers the plant; neither link may bring it along unasked.
        for (const link of [footer, unlicensed]) {
            await page.evaluate(
                ([eic]) => sessionStorage.setItem("pyracast.chosenPlant", eic!),
                [plant.eic],
            );
            await open(page, language);
            await link.click();
            await expect(page).toHaveURL(signUpPath(language, ""));
            expect(await carried()).toBeNull();
        }

        await open(page, language);
        await page.getByRole("combobox", { name: label }).fill(plant.eic);
        await page.getByRole("option").click();
        await unlicensed.click();
        await expect(page).toHaveURL(signUpPath(language, ""));
        expect(await carried()).toBeNull();
    });

test("a name typed before the script arrives finds its plant", async ({
    page,
}) => {
    const scripts = Promise.withResolvers<void>();
    await page.route("**/_next/static/chunks/**/*.js*", async (route) => {
        await scripts.promise;
        await route.continue();
    });
    await page.goto("/tr/", { waitUntil: "commit" });
    const input = page.getByRole("combobox", { name: words.tr.plant });
    await input.pressSequentially("konya");
    await expect(page.getByRole("option")).toHaveCount(0);
    scripts.resolve();
    await expect(page.getByRole("option")).toHaveCount(
        matchPlants(plants, "konya").length,
    );
    await expect(input).toHaveValue("konya");
});

for (const language of languages)
    test(`a code typed before the script arrives reaches sign-up in ${language}`, async ({
        page,
    }) => {
        const { eic } = plants[0]!;
        await page.route("**/_next/static/chunks/**/*.js*", (route) =>
            route.abort(),
        );
        await page.route("**/app/?signup=1*", (route) =>
            route.fulfill({ body: "" }),
        );
        for (const submit of ["press", "Enter"]) {
            await page.goto(home[language]);
            const input = page.getByRole("combobox", {
                name: words[language].plant,
            });
            await input.fill(eic);
            if (submit === "Enter") await input.press("Enter");
            else await button(page, words[language].start).click();
            await expect(page).toHaveURL(signUpPath(language, eic));
        }
    });

test("a press before the plant list is there waits for it", async ({
    page,
}) => {
    const plant = plants[0]!;
    const list = Promise.withResolvers<void>();
    await page.route("**/app/?signup=1*", (route) =>
        route.fulfill({ body: "" }),
    );
    await open(page, "tr");
    await expect(page.locator("figure canvas")).toBeVisible();
    await page.route("**/_next/static/chunks/**", async (route) => {
        await list.promise;
        await route.continue();
    });
    await page.getByRole("combobox", { name: words.tr.plant }).fill(plant.name);
    const start = button(page, words.tr.start);
    await start.click();
    await expect(start).toHaveAttribute("aria-busy", "true");
    list.resolve();
    const next = button(page, words.tr.next);
    await expect(next).toBeFocused();
    await next.click();
    await expect(page).toHaveURL(signUpPath("tr", plant.eic));
});

test("a plant list that comes late leaves a visitor who went on alone", async ({
    page,
}) => {
    const start = button(page, words.tr.start);
    /** Presses start with a name that no plant has, before the list is there. */
    async function pressEarly() {
        await page.unrouteAll();
        await page.route("**/app/?signup=1*", (route) =>
            route.fulfill({ body: "" }),
        );
        await open(page, "tr");
        await expect(page.locator("figure canvas")).toBeVisible();
        const list = Promise.withResolvers<void>();
        await page.route("**/_next/static/chunks/**", async (route) => {
            await list.promise;
            await route.continue();
        });
        await page
            .getByRole("combobox", { name: words.tr.plant })
            .fill("böyle bir santral yok");
        await start.click();
        await expect(start).toHaveAttribute("aria-busy", "true");
        return list;
    }
    let list = await pressEarly();
    await page.locator('header a[href="#how"]:visible').click();
    await expect(start).toHaveAttribute("aria-busy", "false");
    list.resolve();
    await page
        .getByRole("combobox", { name: words.tr.plant })
        .fill("yine yok böyle bir santral");
    await expect(page.getByText(/^Eşleşme yok/)).toBeVisible();
    await expect(page).toHaveURL(/\/tr\/#how$/);

    list = await pressEarly();
    list.resolve();
    await expect(page).toHaveURL(signUpPath("tr", ""));

    // Nobody waits for it longer than five seconds.
    await pressEarly();
    await page.clock.runFor(5000);
    await expect(page).toHaveURL(signUpPath("tr", ""));
});

test("a code typed in full goes to sign-up without the plant list", async ({
    page,
}) => {
    const { eic } = plants[0]!;
    const input = page.getByRole("combobox", { name: words.tr.plant });
    // One wrong character is no code.
    const mistyped = `${eic.slice(0, -1)}${eic.endsWith("A") ? "B" : "A"}`;
    for (const [typed, carried] of [
        [` ${eic.toLowerCase()} `, eic],
        [mistyped, null],
    ] as const) {
        await page.unrouteAll();
        await open(page, "tr");
        await expect(page.locator("figure canvas")).toBeVisible();
        await page.route("**/_next/static/chunks/**", (route) => route.abort());
        await page.route("**/app/?signup=1*", (route) =>
            route.fulfill({ body: "" }),
        );
        await input.fill(typed);
        await button(page, words.tr.start).click();
        await expect(page).toHaveURL(signUpPath("tr", carried ?? ""));
        expect(
            await page.evaluate(() =>
                sessionStorage.getItem("pyracast.chosenPlant"),
            ),
        ).toBe(carried);
    }
});

test("before the script every link says that no plant was chosen", async ({
    page,
}) => {
    await page.route("**/_next/static/chunks/**/*.js*", (route) =>
        route.abort(),
    );
    await page.goto("/tr/");
    const links = page.locator('a[href^="/app/?signup=1"]');
    expect(await links.count()).toBeGreaterThan(2);
    for (const link of await links.all())
        await expect(link).toHaveAttribute("href", signUpPath("tr", ""));
});

test("the chosen plant crosses to the other language and leaves the address", async ({
    page,
}) => {
    const plant = plants[0]!;
    await page.route("**/app/?signup=1*", (route) =>
        route.fulfill({ body: "" }),
    );
    await open(page, "tr");
    await page.getByRole("combobox", { name: words.tr.plant }).fill(plant.eic);
    await page.getByRole("option").click();
    await page.getByRole("link", { name: "EN, English" }).click();
    const input = page.getByRole("combobox", { name: words.en.plant });
    await expect(input).toHaveValue(`${plant.name} · ${plant.province}`);
    await expect(page).toHaveURL("/");
    await button(page, words.en.next).click();
    await expect(page).toHaveURL(signUpPath("en", plant.eic));

    await page.goto("/?plant=40W0000000123056");
    await expect(page).toHaveURL("/");
    await expect(input).toHaveValue("");
});

test.describe("a plant handed over while the plant list is on its way", () => {
    const [handed, other] = plants as [Plant, Plant];
    const input = (page: Page) =>
        page.getByRole("combobox", { name: words.en.plant });
    /** Holds back the first file the page asks for after its own scripts: the plant list. */
    async function withListHeld(page: Page) {
        const list = Promise.withResolvers<boolean>();
        const asked = Promise.withResolvers<void>();
        const own = new Set(
            (await (await page.request.get("/")).text()).match(
                /_next\/static\/chunks\/[^"\\]+\.(?:js|css)/g,
            ),
        );
        await page.route("**/_next/static/chunks/**", async (route) => {
            const { pathname } = new URL(route.request().url());
            if (own.has(pathname.slice(1))) return route.continue();
            asked.resolve();
            await ((await list.promise) ? route.continue() : route.abort());
        });
        await page.route("**/app/?signup=1*", (route) =>
            route.fulfill({ body: "" }),
        );
        return { list, asked: asked.promise };
    }

    test("gives way to what the visitor types", async ({ page }) => {
        const { list, asked } = await withListHeld(page);
        await page.goto(`/?plant=${handed.eic}`);
        await asked;
        await expect(input(page)).toHaveValue(handed.eic);
        await input(page).fill(other.name);
        list.resolve(true);
        const found = page.getByRole("option").filter({ hasText: other.eic });
        await expect(found).toBeVisible();
        await expect(input(page)).toHaveValue(other.name);
        await found.click();
        await button(page, words.en.next).click();
        await expect(page).toHaveURL(signUpPath("en", other.eic));
    });

    test("stays cleared once the visitor clears it", async ({ page }) => {
        const { list, asked } = await withListHeld(page);
        await page.goto(`/?plant=${handed.eic}`);
        await asked;
        await button(page, words.en.clear).click();
        list.resolve(true);
        await input(page).fill(other.name);
        await expect(page.getByRole("option").first()).toBeVisible();
        await input(page).fill("");
        await button(page, words.en.start).click();
        await expect(page).toHaveURL(signUpPath("en", ""));
    });

    test("is not lost when the list fails", async ({ page }) => {
        const { list, asked } = await withListHeld(page);
        await page.goto(`/?plant=${handed.eic}`);
        await asked;
        list.resolve(false);
        await expect(page).toHaveURL("/");
        await expect(input(page)).toHaveValue(handed.eic);
        await button(page, words.en.next).click();
        await expect(page).toHaveURL(signUpPath("en", handed.eic));
    });
});

test("a name typed before the script arrives outranks the plant handed over", async ({
    page,
}) => {
    const [handed, other] = plants as [Plant, Plant];
    const scripts = Promise.withResolvers<void>();
    await page.route("**/_next/static/chunks/**/*.js*", async (route) => {
        await scripts.promise;
        await route.continue();
    });
    await page.goto(`/?plant=${handed.eic}`, { waitUntil: "commit" });
    const input = page.getByRole("combobox", { name: words.en.plant });
    await input.pressSequentially(other.name);
    scripts.resolve();
    await expect(
        page.getByRole("option").filter({ hasText: other.eic }),
    ).toBeVisible();
    await expect(page).toHaveURL("/");
    await expect(input).toHaveValue(other.name);
});

test("sign-up stays open when the plant list or the tab's storage fails", async ({
    page,
}) => {
    await page.addInitScript(() => {
        Object.defineProperty(window, "sessionStorage", {
            get() {
                throw new DOMException("Storage disabled", "SecurityError");
            },
        });
    });
    await open(page, "tr");
    await page.route("**/_next/static/chunks/**", (route) => route.abort());
    const input = page.getByRole("combobox", { name: words.tr.plant });
    await input.fill("konya");
    await expect(page.getByRole("option")).toHaveCount(0);
    await page.route("**/app/?signup=1*", (route) =>
        route.fulfill({ body: "" }),
    );
    await button(page, words.tr.start).click();
    await expect(page).toHaveURL(signUpPath("tr", ""));
});

for (const language of languages)
    test(`the clock opens at the visitor's hour and obeys the keyboard in ${language}`, async ({
        page,
    }) => {
        await open(page, language);
        const clock = clockOf(page, language);
        await expect(clock).toHaveValue("900");
        const at = async (hour: string) =>
            `${hour}, ${await hourCell(page, `${hour.slice(0, 2)}:00`).innerText()} MWh`;
        await expect(clock).toHaveAttribute(
            "aria-valuetext",
            await at("15:00"),
        );
        await clock.focus();
        await page.keyboard.press("ArrowRight");
        await expect(clock).toHaveValue("915");
        await page.keyboard.press("ArrowLeft");
        await page.keyboard.press("ArrowDown");
        await expect(clock).toHaveValue("885");
        await expect(clock).toHaveAttribute(
            "aria-valuetext",
            await at("14:45"),
        );
        await expect(
            page.getByRole("figure").getByText("14:00–15:00"),
        ).toBeVisible();
        await page.keyboard.press("End");
        await expect(clock).toHaveValue("1439");
        await expect(clock).toHaveAttribute(
            "aria-valuetext",
            `23:59, ${language === "tr" ? "0,000" : "0.000"} MWh`,
        );
        await button(page, words[language].now).click();
        await expect(clock).toHaveValue("900");
    });

const minuteOf = async (clock: Locator) => Number(await clock.inputValue());

async function fingerOn(page: Page) {
    const finger = await page.context().newCDPSession(page);
    return (
        type: "touchStart" | "touchMove" | "touchEnd",
        x?: number,
        y?: number,
    ) =>
        finger.send("Input.dispatchTouchEvent", {
            type,
            touchPoints: x === undefined ? [] : [{ x, y: y! }],
        });
}

test.describe("touch", () => {
    test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });
    test("a finger turns the clock sideways and scrolls the page up and down", async ({
        page,
    }) => {
        await open(page, "tr");
        const clock = clockOf(page, "tr");
        const touch = await fingerOn(page);
        const track = await box(clock.locator(".."));
        const middle = track.y + track.height / 2;
        await page.touchscreen.tap(track.x + track.width / 3, middle);
        await expect(clock).toHaveValue("480");

        await touch("touchStart", track.x + track.width / 3, middle);
        for (let step = 1; step <= 8; step++)
            await touch(
                "touchMove",
                track.x + track.width * (1 / 3 + step / 24),
                middle,
            );
        await touch("touchEnd");
        await expect(clock).toHaveValue("960");

        const before = await page.evaluate(() => scrollY);
        await touch("touchStart", track.x + 40, middle);
        for (let step = 1; step <= 8; step++)
            await touch("touchMove", track.x + 40, middle - 20 * step);
        await touch("touchEnd");
        await expect
            .poll(() => page.evaluate(() => scrollY))
            .toBeGreaterThan(before + 50);
        await expect(clock).toHaveValue("960");
    });

    test("a finger pulls the sun sideways, taps it to a place and scrolls past it", async ({
        page,
    }) => {
        await open(page, "tr");
        const clock = clockOf(page, "tr");
        const field = page.locator("figure canvas");
        await expect(field).toBeVisible();
        const { x, y, width, height } = await box(field);
        const middle = y + height / 2;
        const touch = await fingerOn(page);
        await page.touchscreen.tap(x + width / 2, middle);
        await expect.poll(() => minuteOf(clock)).toBeGreaterThan(740);
        await expect.poll(() => minuteOf(clock)).toBeLessThan(790);

        await touch("touchStart", x + width / 2, middle);
        for (let step = 1; step <= 8; step++)
            await touch("touchMove", x + width * (0.5 - step / 24), middle);
        await touch("touchEnd");
        await expect.poll(() => minuteOf(clock)).toBeLessThan(620);

        const chosen = await clock.inputValue();
        const before = await page.evaluate(() => scrollY);
        await touch("touchStart", x + width / 2, middle);
        for (let step = 1; step <= 8; step++)
            await touch("touchMove", x + width / 2, middle - 20 * step);
        await touch("touchEnd");
        await expect
            .poll(() => page.evaluate(() => scrollY))
            .toBeGreaterThan(before + 50);
        await expect(clock).toHaveValue(chosen);
    });

    for (const language of languages)
        test(`a finger has 44px for the way back to this hour and for every link in ${language}`, async ({
            page,
        }) => {
            await open(page, language);
            const clock = clockOf(page, language);
            const now = await box(button(page, words[language].now));
            for (const inside of [2, now.height / 2, now.height - 2]) {
                await clock.fill("600");
                await page.touchscreen.tap(
                    now.x + now.width / 2,
                    now.y + inside,
                );
                await expect(clock).toHaveValue("900");
            }
            expect(await lowTargets(page)).toEqual([]);
        });
});

test("the sun over the field can be dragged from morning to evening", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await open(page, "tr");
    const clock = clockOf(page, "tr");
    const field = await box(page.locator("figure canvas"));
    const across = async (from: number, to: number) => {
        await page.mouse.move(
            field.x + field.width * from,
            field.y + field.height / 3,
        );
        await page.mouse.down();
        await page.mouse.move(
            field.x + field.width * to,
            field.y + field.height / 3,
            { steps: 8 },
        );
        await page.mouse.up();
    };
    await expect(page.locator("figure canvas")).toBeVisible();
    await across(0.5, 0.15);
    await expect.poll(() => minuteOf(clock)).toBeLessThan(600);
    await across(0.15, 0.85);
    await expect.poll(() => minuteOf(clock)).toBeGreaterThan(930);
});

test("an outage takes its two hours out of clock, table, copy and Excel", async ({
    page,
    context,
    baseURL,
}) => {
    await context.grantPermissions(["clipboard-read", "clipboard-write"], {
        origin: baseURL!,
    });
    await open(page, "tr");
    const energies = forecast(page).locator("tbody td:last-child");
    const values = () => energies.allInnerTexts();
    await expect(energies).toHaveCount(24);
    const before = await values();
    const sum = (texts: string[]) =>
        texts.reduce((total, text) => total + kwh(text), 0);
    const total = forecast(page).getByText(/^Toplam/);
    const totalled = (texts: string[]) =>
        new RegExp(
            `^Toplam ${(sum(texts) / 1000).toFixed(3).replace(".", ",")} MWh`,
        );
    expect(kwh(before[13]!)).toBeGreaterThan(0);
    await expect(total).toHaveText(totalled(before));

    await clockOf(page, "tr").focus();
    await page.keyboard.press("ArrowLeft");
    await button(page, words.tr.outage).click();
    await expect(button(page, words.tr.outage)).toHaveAttribute(
        "aria-pressed",
        "true",
    );
    const after = before.with(13, "0,000").with(14, "0,000");
    expect(await values()).toEqual(after);
    await expect(total).toHaveText(totalled(after));
    await expect(clockOf(page, "tr")).toHaveAttribute(
        "aria-valuetext",
        "14:45, 0,000 MWh",
    );

    await button(page, words.tr.copy).click();
    await expect(button(page, words.tr.copied)).toBeVisible();
    expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(
        after.join("\n"),
    );
    await page.clock.runFor(3000);
    await expect(button(page, words.tr.copy)).toBeVisible();

    const [file] = await Promise.all([
        page.waitForEvent("download"),
        button(page, words.tr.excel).click(),
    ]);
    expect(file.suggestedFilename()).toBe(`Pyracast-${day.date}-tr.xlsx`);
    const clock = (hour: number) => `${hour}:00`.padStart(5, "0");
    expect(await downloadedRows(file)).toEqual([
        ["Tarih", "Başlangıç", "Bitiş", "Tahmin (MWh)"],
        ["Örnek · Konya · 10 MW AC", null, null, null],
        ...Array.from({ length: 11 }, (_, index) => 7 + index).map((hour) => [
            day.date,
            clock(hour),
            clock(hour + 1),
            kwh(after[hour]!) / 1000,
        ]),
    ]);
    const facts = await downloadedRows(file, 2);
    expect(facts).toContainEqual(["Arıza", "13:00–15:00"]);
    expect(facts).toContainEqual(["Günlük toplam (MWh)", sum(after) / 1000]);
});

test("the column can be copied by hand where the clipboard is closed", async ({
    page,
}) => {
    await page.addInitScript(() => {
        Object.defineProperty(navigator, "clipboard", {
            value: { writeText: () => Promise.reject(new Error("closed")) },
        });
    });
    await open(page, "en");
    await button(page, words.en.copy).click();
    await expect(button(page, words.en.select)).toBeVisible();
    const column = forecast(page).getByRole("textbox", { name: "MWh" });
    await expect(column).toHaveValue(
        (
            await forecast(page).locator("tbody td:last-child").allInnerTexts()
        ).join("\n"),
    );
    expect(
        await column.evaluate(
            (area: HTMLTextAreaElement) =>
                area.selectionEnd - area.selectionStart,
        ),
    ).toBe(24 * 6 - 1);
});

test("a phone lists the daylight hours and all 24 on request", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await open(page, "en");
    const rows = forecast(page).locator("tbody tr:visible");
    await expect(rows).toHaveCount(11);
    await expect(rows.first()).toContainText("07:00");
    await page.getByRole("checkbox", { name: words.en.allHours }).check();
    await expect(rows).toHaveCount(24);
});

test("the example moves on at midnight in Türkiye and when a kept page returns", async ({
    page,
}) => {
    const shown = (date: string) =>
        forecast(page).locator(`time[datetime="${date}"]`);
    await page.clock.setSystemTime("2026-11-10T20:59:30Z");
    await page.goto("/tr/");
    await expect(shown("2026-11-11")).toHaveText("11 Kasım 2026");
    await expect(clockOf(page, "tr")).toHaveValue("630");
    await page.clock.runFor(31_000);
    await expect(shown("2026-11-12")).toHaveText("12 Kasım 2026");

    await page.clock.setSystemTime("2026-12-01T09:20:00Z");
    await page.evaluate(() =>
        window.dispatchEvent(
            new PageTransitionEvent("pageshow", { persisted: true }),
        ),
    );
    await expect(shown("2026-12-02")).toHaveText("2 Aralık 2026");
    await expect(clockOf(page, "tr")).toHaveValue("740");
});

test("this hour follows the clock until the visitor chooses another", async ({
    page,
}) => {
    const clock = clockOf(page, "tr");
    const restore = (now: string) =>
        page.clock.setSystemTime(now).then(() =>
            page.evaluate(() =>
                window.dispatchEvent(
                    new PageTransitionEvent("pageshow", {
                        persisted: true,
                    }),
                ),
            ),
        );
    await page.clock.setSystemTime("2026-11-10T20:20:00Z");
    await page.goto("/tr/");
    await expect(page.locator("figure canvas")).toBeVisible();
    await page.clock.setSystemTime("2026-11-10T20:59:00Z");
    await button(page, words.tr.now).click();
    await expect(clock).toHaveValue("1439");
    // The next morning the browser shows the kept page again.
    await restore("2026-11-11T07:53:00Z");
    await expect(clock).toHaveValue("653");
    await page.clock.runFor(7 * 60_000 + 1000);
    await expect(clock).toHaveValue("660");

    await clock.focus();
    await page.keyboard.press("ArrowRight");
    await expect(clock).toHaveValue("675");
    await restore("2026-11-11T12:30:00Z");
    await expect(clock).toHaveValue("675");
});

test("the table names the hour of the highest output only when it stands alone", async ({
    page,
}) => {
    const peak = forecast(page).getByText(/^Toplam/);
    await open(page, "tr");
    await expect(peak).toHaveText(/En yüksek 10:00 \(6,933 MWh\)$/);
    // In June the example stands at its 10 MW for hours.
    await page.clock.setSystemTime("2027-06-20T09:00:00Z");
    await page.evaluate(() => window.dispatchEvent(new Event("pageshow")));
    await expect(
        forecast(page).getByRole("cell", { name: "10,000", exact: true }),
    ).not.toHaveCount(1);
    await expect(peak).toHaveText(/En yüksek 10,000 MWh$/);
});

test("the browser takes over the server's hour without changing it", async ({
    page,
}) => {
    await expect(async () => {
        const response = await page.request.get("/tr/");
        await page.clock.setSystemTime(response.headers().date!);
        const html = await response.text();
        const [, served] = html.match(/aria-valuetext="([^"]+)"/)!;
        await page.goto("/tr/");
        const clock = clockOf(page, "tr");
        const first = await clock.getAttribute("aria-valuetext");
        expect(first!.slice(-10)).toBe(served!.slice(-10));
        // A drawn field proves that the browser has taken over.
        await expect(page.locator("figure canvas")).toBeVisible();
        expect(await clock.getAttribute("aria-valuetext")).toBe(first);
    }).toPass();
});

for (const language of languages)
    test(`larger text keeps every link and figure on the screen in ${language}`, async ({
        page,
    }) => {
        await open(page, language);
        for (const [width, size] of [
            [1280, "150%"],
            [390, "125%"],
            [390, "200%"],
            [640, "200%"],
        ] as const) {
            await page.setViewportSize({ width, height: 900 });
            await page.evaluate((fontSize) => {
                document.documentElement.style.fontSize = fontSize;
            }, size);
            expect(await cutTexts(page), `${width} ${size}`).toEqual([]);
        }
        await page.locator("header summary").click();
        await expect(
            page.locator("header details").getByRole("link").last(),
        ).toBeInViewport();
    });

for (const language of languages)
    test(`the phone menu leads to a section and the plants' table to sign-up and contact in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await open(page, language);
        const menu = page.locator("header details");
        const summary = menu.locator("summary");
        const bar = await page.getByRole("banner").boundingBox();
        await summary.click();
        expect(await page.getByRole("banner").boundingBox()).toEqual(bar);
        await page.keyboard.press("Escape");
        await expect(menu).not.toHaveAttribute("open", "");
        await summary.click();
        await menu
            .getByRole("link", {
                name: language === "tr" ? "Teklif ve KGÜP" : "Offers & KGÜP",
            })
            .click();
        await expect(menu).not.toHaveAttribute("open", "");
        await expect(page).toHaveURL(`${home[language]}#how`);
        await expect(
            forecast(page).getByRole("heading").first(),
        ).toBeInViewport();

        const plantLink = (name: string) =>
            page.locator("#plants-info").getByRole("link", { name });
        await expect(
            plantLink(language === "tr" ? "Hesap açın" : "Create account"),
        ).toHaveAttribute("href", signUpPath(language, ""));
        await plantLink(
            language === "tr" ? "Bize ulaşın" : "Talk to us",
        ).click();
        await expect(
            page.getByRole("link", { name: "info@pyracast.app" }),
        ).toBeInViewport();
    });

for (const language of languages)
    test(`the page reads, and signs up without a script in ${language}`, async ({
        browser,
        baseURL,
    }) => {
        const context = await browser.newContext({
            baseURL,
            javaScriptEnabled: false,
            locale: language,
            viewport: { width: 390, height: 844 },
        });
        const page = await context.newPage();
        await page.goto(home[language]);
        const { now, excel, copy, outage, start } = words[language];
        for (const name of [now, excel, copy, outage])
            await expect(button(page, name)).toBeHidden();
        await expect(page.getByRole("slider")).toBeHidden();
        await expect(page.getByRole("combobox")).toBeHidden();
        await expect(forecast(page).locator("tbody tr:visible")).toHaveCount(
            24,
        );
        await expect(page.locator("figure")).toContainText("MWh");
        await expect(page.locator("figure canvas")).toBeHidden();
        await expect(sunOf(page)).toHaveCount(1);
        await page.locator("summary").click();
        await expect(
            page.getByRole("banner").getByRole("link", {
                name: language === "tr" ? "Teklif ve KGÜP" : "Offers & KGÜP",
            }),
        ).toBeVisible();
        await page.locator("summary").click();
        const plant = plants[0]!;
        await page
            .getByRole("textbox", {
                name: language === "tr" ? "EIC kodu" : "EIC code",
            })
            .fill(plant.eic);
        await button(page, start).click();
        expect(Object.fromEntries(new URL(page.url()).searchParams)).toEqual(
            Object.fromEntries(
                new URL(signUpPath(language, plant.eic), baseURL).searchParams,
            ),
        );
        // The app itself needs a script: it says so and names a way to us.
        const says = page.locator("main noscript p");
        await expect(says).toBeVisible();
        await expect(says).toContainText("JavaScript");
        await expect(
            says.getByRole("link", { name: "info@pyracast.app" }),
        ).toHaveAttribute("href", "mailto:info@pyracast.app");
        await context.close();
    });

test("high contrast colours show where the clock stands", async ({ page }) => {
    await page.emulateMedia({
        forcedColors: "active",
        reducedMotion: "reduce",
    });
    await open(page, "tr");
    const clock = clockOf(page, "tr");
    const track = clock.locator("..");
    // At night no hour has a bar: only the knob moves.
    await clock.fill("65");
    const before = await track.screenshot();
    await clock.fill("115");
    expect((await track.screenshot()).equals(before)).toBe(false);
});

const sunOf = (page: Page) => page.locator("figure circle[r='31']:visible");
const sunAt = async (page: Page) => (await sunOf(page).boundingBox())!.x;

test("the day runs once from sunrise to the visitor's hour and then rests", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    // 15:00 in Türkiye on the server's day, so that the page keeps the sun of its first picture.
    const { date } = (await page.request.get("/tr/")).headers();
    const day = new Date(Date.parse(date!) + 3 * 60 * 60 * 1000);
    const afternoon = day.setUTCHours(12, 0, 0, 0);
    await page.clock.setSystemTime(afternoon);
    await page.clock.pauseAt(afternoon + 1000);
    await page.goto("/tr/");
    const field = (await page.locator("figure canvas").boundingBox())!;
    // Before the script has come and when it starts, the sun is rising.
    expect(await sunAt(page)).toBeLessThan(field.x + field.width * 0.1);
    await page.clock.runFor(50);
    await expect(page.locator("figure canvas")).toBeVisible();
    const way = [await sunAt(page)];
    for (let step = 0; step < 14; step++) {
        await page.clock.runFor(150);
        way.push(await sunAt(page));
    }
    expect(way).toEqual(way.toSorted((a, b) => a - b));
    expect(way[0]).toBeLessThan(field.x + field.width * 0.1);
    expect(way.at(-1)! - way[0]!).toBeGreaterThan(field.width * 0.3);
    expect(new Set(way).size).toBeGreaterThan(5);
    expect(new Set(way.slice(-2)).size).toBe(1);

    await page.evaluate(() => scrollTo(0, document.body.scrollHeight));
    await page.clock.runFor(500);
    await page.evaluate(() => scrollTo(0, 0));
    await page.clock.runFor(200);
    expect(await sunAt(page)).toBe(way.at(-1));
});

for (const [failure, fail] of Object.entries({
    "without its script": (page: Page) =>
        page.route("**/_next/static/chunks/**/*.js*", (route) => route.abort()),
    "without a canvas": (page: Page) =>
        page.addInitScript(() => {
            HTMLCanvasElement.prototype.getContext = () => null;
        }),
}))
    test(`the field ${failure} shows the hour, not the sunrise`, async ({
        page,
    }) => {
        await fail(page);
        await page.goto("/tr/");
        const still = (name: string) =>
            page.locator(`figure g:has(> defs #field-${name}-glass)`);
        await expect(still("now").or(still("dawn"))).toHaveCount(2);
        await page.evaluate(() => {
            for (const animation of document.getAnimations())
                animation.finish();
        });
        await expect(still("now")).toBeVisible();
        await expect(still("dawn")).toBeHidden();
    });

test("the field is at rest at once for a visitor who wants less motion", async ({
    page,
}) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await open(page, "tr");
    const canvas = page.locator("figure canvas");
    await expect(canvas).toBeVisible();
    await clockOf(page, "tr").focus();
    const [before, moved, settled] = await canvas.evaluate(
        async (field: HTMLCanvasElement) => {
            const before = field.toDataURL();
            const key = { key: "ArrowLeft", bubbles: true };
            for (let step = 0; step < 12; step++) {
                document.activeElement!.dispatchEvent(
                    new KeyboardEvent("keydown", key),
                );
                await new Promise(requestAnimationFrame);
            }
            await new Promise(requestAnimationFrame);
            const moved = field.toDataURL();
            await new Promise((done) => setTimeout(done, 1200));
            return [before, moved, field.toDataURL()];
        },
    );
    expect(moved).not.toBe(before);
    expect(settled).toBe(moved);
    await expect(clockOf(page, "tr")).toHaveValue("720");
});

for (const language of languages)
    test(`every sky and width is readable and accessible in ${language}`, async ({
        page,
    }) => {
        test.setTimeout(90_000);
        const faults: string[] = [];
        page.on("pageerror", ({ message }) => faults.push(message));
        page.on("console", (message) => {
            if (/content security policy|hydrat/i.test(message.text()))
                faults.push(message.text());
        });
        await page.emulateMedia({ reducedMotion: "reduce" });
        await open(page, language);
        await button(page, words[language].outage).click();
        for (const [width, height] of [
            [1440, 900],
            [1280, 720],
            [1024, 768],
            [768, 1024],
            [390, 844],
            [360, 740],
            [320, 640],
        ] as const) {
            await page.setViewportSize({ width, height });
            const at = `${width}`;
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
                at,
            ).toBe(width);
            const tooSmall = await page
                .locator("body *:visible")
                .evaluateAll((elements) =>
                    elements
                        .filter(
                            (element) =>
                                [...element.childNodes].some(
                                    (node) =>
                                        node.nodeType === Node.TEXT_NODE &&
                                        node.textContent!.trim(),
                                ) &&
                                parseFloat(getComputedStyle(element).fontSize) <
                                    12,
                        )
                        .map(({ textContent }) => textContent),
                );
            expect(tooSmall, at).toEqual([]);
        }
        const clock = clockOf(page, language);
        for (const [width, height] of [
            [1440, 900],
            [390, 844],
        ] as const) {
            await page.setViewportSize({ width, height });
            for (const [minute, sky] of [
                ["470", "am"],
                ["720", "day"],
                ["1030", "pm"],
                ["1300", "night"],
            ] as const) {
                await clock.fill(minute);
                await expect(
                    page.locator("main [data-sky]").first(),
                ).toHaveAttribute("data-sky", sky);
                expect(
                    await accessibilityViolations(page),
                    `${width} ${sky}`,
                ).toEqual([]);
            }
        }
        expect(faults).toEqual([]);
    });

test("the steps name tomorrow's deadlines from the market rules, or none", async ({
    page,
}) => {
    const root = makeTempReleaseRoot();
    const file = path.join(root, "releases", "v1", "bundle.json");
    const bundle = JSON.parse(readFileSync(file, "utf8"));
    const { rules } = bundle.ruleData;
    const change = (values: Record<string, number>) => {
        for (const [id, value] of Object.entries(values))
            for (const rule of rules[id]) rule.value = value;
        writeFileSync(file, JSON.stringify(bundle));
    };
    change({
        "market.dayAheadOfferClose": 720,
        "plan.firstNotice": 915,
        "plan.updateAfterIntradayGate": 15,
    });
    await withLiveServer(root, async (origin) => {
        const headings = forecast(page)
            .getByRole("heading", { level: 3 })
            .filter({ hasNotText: "Konya" });
        await page.goto(`${origin}/tr/`);
        await expect(headings).toHaveText([
            "En geç 12:00 Gün öncesi teklifi",
            "En geç 15:15 KGÜP · Günlük üretim programı",
            "Arıza olursa",
        ]);
        await expect(forecast(page)).toContainText(
            "ilgili saatten 45 dakika öncesine kadar",
        );
        await page.goto(`${origin}/`);
        await expect(headings).toHaveText([
            "By 12:00 Day-ahead offer",
            "By 15:15 KGÜP · Daily production plan",
            "If a fault occurs",
        ]);
        await expect(forecast(page)).toContainText(
            "until 45 minutes before delivery",
        );

        for (const rule of rules["plan.firstNotice"])
            rule.validFrom = "2999-01-01";
        change({});
        await page.goto(`${origin}/tr/`);
        await expect(headings).toHaveText([
            "Gün öncesi teklifi",
            "KGÜP · Günlük üretim programı",
        ]);
    });
});

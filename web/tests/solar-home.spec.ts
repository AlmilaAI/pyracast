import { test, expect } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import {
    solarDay,
    localTime,
    sunAt,
    exampleMW,
} from "../src/features/public-site/solar";
import {
    DUSK_INK_SWITCH_ALTITUDE,
    skyState,
    type RGB,
} from "../src/features/public-site/solar-palette";
import { konya } from "../src/features/public-site/places";
import { matchPlants } from "../src/features/public-site/match-plant";
import plants from "../src/features/public-site/licensed-plants.json";
import { signUpPath } from "../src/lib/chosen-plant";

test("solar position agrees with the published SPA example", () => {
    // Reference angles from https://github.com/pvlib/pvlib-python/blob/main/tests/test_solarposition.py
    const pos = sunAt(
        { ...konya, latitude: 39.742476, longitude: -105.1786 },
        Date.parse("2003-10-17T19:30:30Z"),
    );
    expect(pos.azimuth).toBeCloseTo(194.34024, 2);
    expect(pos.altitude).toBeCloseTo(39.88838, 2);
});
test("the clear sky example respects the night and the AC limit", () => {
    const day = solarDay(konya, "2026-12-26");
    expect(day.hours[22]).toEqual({ fixed: 0, tracker: 0 });
    expect(exampleMW(day.at(0), true, false)).toBe(0);
    expect(day.hours[9]!.tracker).toBeGreaterThan(day.hours[9]!.fixed);
    expect(day.hours[12]!.fixed).toBeGreaterThan(day.hours[9]!.fixed);
    for (const sample of day.curve)
        for (const output of Object.values(sample)) {
            expect(output).toBeGreaterThanOrEqual(0);
            expect(output).toBeLessThanOrEqual(10);
        }
    const berlin = {
        name: "Berlin",
        zone: "Europe/Berlin",
        latitude: 52.52,
        longitude: 13.4,
    };
    expect(localTime(berlin, Date.parse("2026-03-29T01:15Z")).minute).toBe(195);
    expect(localTime(konya, Date.parse("2026-12-25T21:01Z"))).toEqual({
        date: "2026-12-26",
        minute: 1,
    });
});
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

test("the finder carries the chosen EIC through the sign-up link", async ({
    page,
}) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto("/tr/");
    const input = page
        .getByRole("combobox", { name: "Santralinizi bulun" })
        .first();
    const plant = plants.find((p) => p.province !== "Konya")!;
    await input.fill(plant.eic);
    await expect(page.getByRole("option")).toHaveCount(1);
    await input.press("ArrowDown");
    await expect(page.getByRole("option")).toHaveAttribute(
        "aria-selected",
        "true",
    );
    await input.press("Enter");
    await expect(input).toHaveValue(plant.name + " · " + plant.province);
    await expect(page.getByText(plant.province, { exact: true })).toBeVisible();
    const link = page
        .locator("[data-plant-selected]")
        .getByRole("link", { name: "Hesap açın" })
        .first();
    await expect(link).toHaveAttribute("href", signUpPath("tr", plant.eic));
    await page.route("**/app/?signup=1*", (route) =>
        route.fulfill({ body: "" }),
    );
    await link.click();
    await expect(page).toHaveURL(signUpPath("tr", plant.eic));
    expect(
        await page.evaluate(() =>
            sessionStorage.getItem("pyracast.chosenPlant"),
        ),
    ).toBe(plant.eic);
});

test("a mobile visitor can choose, clear or register a missing plant", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto("/");
    const input = page.getByRole("combobox").first();
    await input.focus();
    await page.getByRole("option").first().click();
    await page
        .getByRole("button", { name: "Clear", exact: true })
        .first()
        .click();
    await input.fill("no match 9999");
    await expect(page.getByRole("option")).toHaveCount(0);
    await expect(
        page
            .getByRole("link", {
                name: "Unlicensed or not listed? Create an account",
                exact: true,
            })
            .first(),
    ).toHaveAttribute("href", signUpPath("en"));
    await input.press("Escape");
    await expect(input).toHaveAttribute("aria-expanded", "false");
    await page.locator("summary").click();
    await expect(
        page.getByRole("link", { name: "How it works" }),
    ).toBeVisible();
});

test("the keyboard turns the plant from daylight to night without an opening under reduced motion", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.clock.setFixedTime(new Date("2026-12-26T09:45:00Z"));
    await page.goto("/tr/");
    const axis = page.getByRole("slider", {
        name: "Örnek santralin yerel saati",
    });
    await expect(axis).toHaveValue("765");
    expect(
        await page.evaluate(() => sessionStorage.getItem("sunrise")),
    ).toBeNull();
    const homeRoot = page.locator('[data-page="home"]');
    for (const expectedSky of ["day", "night"] as const) {
        if (expectedSky === "night") await axis.press("End");
        await expect(homeRoot).toHaveAttribute("data-sky", expectedSky);
        await expect(homeRoot).toHaveAttribute("data-solar-ready", "");
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBe(390);
        expect(await accessibilityViolations(page)).toEqual([]);
    }
    const tomorrow = solarDay(konya, "2026-12-27").hours.reduce(
        (sum, hour) => sum + hour.tracker,
        0,
    );
    const total =
        "Yarın toplam " +
        tomorrow.toLocaleString("tr", {
            minimumFractionDigits: 1,
            maximumFractionDigits: 1,
        }) +
        " MWh";
    await expect(axis).toHaveAttribute("aria-valuetext", "23:59, " + total);
    await expect(page.getByText(total, { exact: true })).toBeVisible();
    await axis.press("Home");
    await expect(axis).toHaveAttribute("aria-valuetext", /^00:00, Bugün /);
    await page.getByRole("button", { name: "Şimdi" }).click();
    await axis.press("ArrowRight");
    await expect(axis).toHaveValue("766");
    await page.getByRole("button", { name: "Takip sistemi" }).click();
    await expect(
        page.getByRole("button", { name: "Takip sistemi" }),
    ).toHaveAttribute("aria-pressed", "true");
    const comparison = page.getByRole("slider", {
        name: "Karşılaştırma saati",
    });
    await page.getByRole("button", { name: "Arızalı gün" }).click();
    await expect(
        page
            .locator("#comparison dl > div")
            .filter({ hasText: "Üretim" })
            .locator("dd"),
    ).toHaveText("0,0 MWh");
    await page.getByRole("button", { name: "Açık gün" }).click();
    await comparison.focus();
    await comparison.press("ArrowRight");
    await expect(page.locator("#comparison dd").first()).toHaveText("7,0 MWh");
});

test("evening arrival opens on tomorrow's coherent daylight preview with a 1-tap live night toggle", async ({
    page,
}) => {
    await page.setExtraHTTPHeaders({ "cf-ipcountry": "DE" });
    await page.clock.setFixedTime(new Date("2026-12-26T21:30:00Z"));
    await page.goto("/");
    await expect(page.getByText("Berlin", { exact: true })).toBeVisible();
    const axis = page.getByRole("slider", {
        name: "Local time at example plant",
    });
    await expect
        .poll(() => page.evaluate(() => sessionStorage.getItem("sunrise")))
        .toBe("1");
    await page.clock.runFor(2600);
    // Settles on labelled daylight preview (12:00-13:00 tomorrow) instead of snapping back into pitch dark.
    await expect(axis).toHaveValue("720");
    await expect(page.locator("[data-solar-preview]")).toHaveText(
        "Tomorrow, 12:00–13:00",
    );
    await expect(page.locator("[data-solar-summary]")).toContainText(
        "27 December · 10 MW example,",
    );

    // 1-tap toggle inspects the real live night sky (22:30 CET = 1350) while omitting duplicate total from summary.
    const liveToggle = page.getByRole("button", { name: "Now 22:30" });
    await expect(liveToggle).toHaveAttribute("aria-pressed", "false");
    await liveToggle.click();
    await expect(liveToggle).toHaveAttribute("aria-pressed", "true");
    await expect(axis).toHaveValue("1350");
    await expect(page.locator("[data-solar-summary]")).toContainText(
        "27 December · 10 MW example, clear sky",
    );
    await expect(page.locator('[data-page="home"]')).toHaveAttribute(
        "data-sky",
        "night",
    );

    await page.reload();
    await expect(page.locator('[data-page="home"]')).toHaveAttribute(
        "data-sky",
        "day",
    );
    await expect(axis).toHaveValue("720");
    await page.clock.runFor(650);
    await expect(axis).toHaveValue("720");
});

test("a visitor can still register when the directory or tab storage is unavailable", async ({
    page,
}) => {
    await page.addInitScript(() => {
        Object.defineProperty(window, "sessionStorage", {
            get() {
                throw new DOMException("Storage disabled", "SecurityError");
            },
        });
    });
    await page.clock.setFixedTime(new Date("2026-12-26T09:45:00Z"));
    await page.goto("/tr/");
    await expect(page.getByRole("slider").first()).toHaveValue("765");
    await page.route("**/_next/static/chunks/*.js*", (route) => route.abort());
    await page.getByRole("combobox").first().focus();
    await expect(
        page
            .getByRole("link", {
                name: "Lisanssız veya listede yok mu? Hesap açın",
                exact: true,
            })
            .first(),
    ).toHaveAttribute("href", signUpPath("tr"));
});
test("night selection and a manual drag stay usable on a phone", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.emulateMedia({ reducedMotion: "reduce", colorScheme: "dark" });
    await page.clock.setFixedTime(new Date("2026-12-26T19:30:00Z"));
    await page.goto("/tr/");
    const input = page.getByRole("combobox").first();
    await input.fill(plants[0]!.eic);
    await expect(page.getByRole("option")).toHaveCount(1);
    await input.press("ArrowUp");
    await input.press("Enter");
    await expect(
        page
            .locator("[data-plant-selected]")
            .getByRole("link", { name: "Hesap açın" })
            .first(),
    ).toBeVisible();
    expect(await accessibilityViolations(page)).toEqual([]);
    const axis = page.getByRole("slider").first();
    await axis.scrollIntoViewIfNeeded();
    const { x, y, width, height } = (await axis.boundingBox())!;
    await page.mouse.move(x + width * 0.8, y + height / 2);
    await page.mouse.down();
    await page.mouse.move(x + width / 2, y + height / 2, { steps: 6 });
    await page.mouse.up();
    await expect(page.locator('[data-page="home"]')).toHaveAttribute(
        "data-sky",
        "day",
    );
    expect(Number(await axis.inputValue())).toBeCloseTo(720, -1);
});
test("polar winter has no false sunrise or example production", async ({
    page,
}) => {
    await page.setExtraHTTPHeaders({ "cf-ipcountry": "SJ" });
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.clock.setFixedTime(new Date("2026-12-26T11:00:00Z"));
    await page.goto("/");
    await expect(page.getByText("Longyearbyen")).toBeVisible();
    await expect(page.getByRole("slider").first()).toHaveAttribute(
        "aria-valuetext",
        "12:00, Tomorrow total 0.0 MWh",
    );
    await expect(page.getByText("Sunrise")).toHaveCount(0);
});

test("the English dial fits on a phone and follows the clock after sunrise", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.clock.setFixedTime(new Date("2026-12-26T09:45:00Z"));
    await page.goto("/");
    await expect
        .poll(() => page.evaluate(() => sessionStorage.getItem("sunrise")))
        .toBe("1");
    await page.clock.fastForward(2400);
    const axis = page.getByRole("slider").first();
    await expect(axis).toHaveValue("765");
    await page.evaluate(() => document.fonts.ready);
    await expect(page.getByText("12:00–13:00").first()).toBeInViewport({
        ratio: 1,
    });
    await page.clock.setFixedTime(new Date("2026-12-26T09:46:00Z"));
    await page.clock.fastForward(15000);
    await expect(axis).toHaveValue("766");
});

test("the comparison follows the pointer, click and keys through misses and outages", async ({
    page,
}) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto("/tr/");
    const range = page.getByRole("slider", { name: "Karşılaştırma saati" });
    await expect(range).toHaveAttribute(
        "aria-valuetext",
        "13:00–14:00, KGÜP tahmini 6,9 MWh, Üretim 2,1 MWh, KGÜP 7,4 MWh",
    );
    await range.scrollIntoViewIfNeeded();
    const { x, y, width, height } = (await range.boundingBox())!;
    const hourX = (index: number) => 8 + ((width - 16) * index) / 14;
    await page.mouse.move(x + hourX(8), y + height / 2);
    await page.mouse.down();
    await expect(range).toHaveAttribute(
        "aria-valuetext",
        /13:00–14:00, KGÜP tahmini 6,9 MWh, Üretim 2,1 MWh/,
    );
    await page.mouse.move(x + hourX(5), y + height / 2, { steps: 5 });
    await page.mouse.up();
    await expect(range).toHaveAttribute(
        "aria-valuetext",
        /10:00–11:00, KGÜP tahmini 2,4 MWh, Üretim 2,2 MWh/,
    );
    await range.click({ position: { x: hourX(7), y: height / 2 } });
    await page.getByRole("button", { name: "Arızalı gün" }).click();
    await expect(range).toHaveAttribute(
        "aria-valuetext",
        /12:00–13:00, Girişten önceki tahmin 8,2 MWh/,
    );
    await range.press("ArrowRight");
    await expect(range).toHaveAttribute(
        "aria-valuetext",
        /13:00–14:00, Girişten önceki tahmin 8,0 MWh, Üretim 0,0 MWh, KGÜP 7,6 MWh/,
    );
    await expect(page.getByText("Giriş 14:10")).toBeVisible();
    await page.getByRole("button", { name: "Açık gün" }).click();
    await expect(page.getByText("Giriş 14:10")).toHaveCount(0);
});
test("the closing finder shares the choice and clears both fields on a phone", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/tr/");
    const fields = page.getByRole("combobox");
    await fields.last().fill(plants[0]!.eic);
    await page.getByRole("option").click();
    await expect(fields.first()).toHaveValue(
        plants[0]!.name + " · " + plants[0]!.province,
    );
    await expect(
        page
            .locator("[data-plant-selected]")
            .getByRole("link", { name: "Hesap açın" })
            .last(),
    ).toHaveAttribute("href", signUpPath("tr", plants[0]!.eic));
    await page.getByRole("button", { name: "Temizle" }).last().click();
    await expect(fields.first()).toHaveValue("");
    await expect(fields.last()).toBeFocused();
});
test("the market timeline and the plan remain readable without a script", async ({
    browser,
    baseURL,
}) => {
    const page = await browser.newPage({
        baseURL,
        javaScriptEnabled: false,
        viewport: { width: 390, height: 844 },
    });
    try {
        await page.goto("/tr/");
        await expect(page.locator("#how table")).toContainText("11:00–12:00");
        await expect(page.locator("#how")).toContainText("Kesinti miydi?");
        await expect(page.locator("[data-home-plans] ol")).toBeVisible();
        await expect(
            page.getByText("İnverter ve SCADA", { exact: true }),
        ).toBeVisible();
        await expect(page.getByRole("slider")).toHaveCount(0);
    } finally {
        await page.close();
    }
});

test.describe("touch", () => {
    test.use({ hasTouch: true, viewport: { width: 390, height: 844 } });
    test("a tap selects a comparison hour without dragging", async ({
        page,
    }) => {
        await page.emulateMedia({ reducedMotion: "reduce" });
        await page.goto("/");
        const axis = page.getByRole("slider", { name: "Comparison hour" });
        await axis.tap({ position: { x: 12, y: 24 } });
        await expect(axis).toHaveAttribute(
            "aria-valuetext",
            /^05:00–06:00, KGÜP forecast 0.0 MWh/,
        );
        await page.getByRole("button", { name: "Outage", exact: true }).tap();
        await expect(
            page.getByText("The outage began at 13:00", { exact: false }),
        ).toBeVisible();
    });
});

for (const viewport of [
    { width: 1440, height: 900 },
    { width: 1024, height: 768 },
    { width: 960, height: 700 },
    { width: 390, height: 844 },
])
    for (const [path, open, clear] of [
        ["/tr/", "Hesap açın", "Temizle"],
        ["/", "Create an account", "Clear"],
    ] as const)
        test(`a province finds a plant and choosing it leaves the first screen still on ${path} at ${viewport.width}px`, async ({
            page,
        }) => {
            await page.setViewportSize(viewport);
            await page.emulateMedia({ reducedMotion: "reduce" });
            await page.goto(path);
            await page.evaluate(() => document.fonts.ready);
            const opening = page.locator("main section").first();
            const before = (await opening.boundingBox())!.height;
            const input = page.getByRole("combobox").first();
            await input.fill("konya");
            const konyaPlants = plants.filter((p) => p.province === "Konya");
            await expect(page.getByRole("option")).toHaveCount(
                konyaPlants.length,
            );
            await page.getByRole("option").first().click();
            const link = page
                .locator("[data-plant-selected]")
                .getByRole("link", { name: open })
                .first();
            await expect(link).toBeVisible();
            expect((await opening.boundingBox())!.height).toBe(before);
            const card = (await link.locator("..").boundingBox())!;
            const strip = (await page
                .getByRole("slider")
                .first()
                .locator("xpath=ancestor::*[@data-nosnippet][1]")
                .boundingBox())!;
            expect(card.y + card.height).toBeLessThanOrEqual(strip.y);
            await expect(
                page.getByRole("link", { name: "Write to us" }),
            ).toBeHidden();
            await input.press("Backspace");
            await expect(page.getByRole("option").first()).toBeVisible();
            await page
                .getByRole("button", { name: clear, exact: true })
                .first()
                .click();
        });

test("the closing finder opens its list from the keyboard and says how many match", async ({
    page,
}) => {
    await page.goto("/tr/");
    const fields = page.getByRole("combobox");
    await fields.first().fill(plants[0]!.eic);
    await page.getByRole("option").click();
    await page.getByRole("button", { name: "Temizle" }).first().click();
    await fields.first().press("Escape");
    await fields.last().press("ArrowDown");
    await expect(
        page.getByRole("status").filter({ hasText: "santral" }),
    ).toHaveText(plants.length + " santral");
});

test("the valley at the foot of the page is drawn again when it returns to view", async ({
    page,
}) => {
    await page.goto("/");
    const valley = page.locator("canvas").last();
    for (let visit = 0; visit < 2; visit++) {
        await valley.scrollIntoViewIfNeeded();
        await expect.poll(() => valley.getAttribute("width")).not.toBe("300");
        await page.evaluate(() => window.scrollTo(0, 0));
        await expect(page.getByRole("combobox").first()).toBeInViewport();
    }
});

test("choosing a plant plays its day once and parks on tomorrow's daylight preview after dark", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-12-26T19:30:00Z"));
    await page.goto("/tr/");
    const axis = page.getByRole("slider").first();
    await expect
        .poll(() => page.evaluate(() => sessionStorage.getItem("sunrise")))
        .toBe("1");
    await page.clock.runFor(2600);
    await expect(axis).toHaveValue("720");
    await expect(page.locator("[data-solar-preview]")).toHaveText(
        "Yarın, 12:00–13:00",
    );
    await expect(page.locator("[data-solar-summary]")).toContainText(
        "27 Aralık · örnek 10 MW, açık havada",
    );
    await page.getByRole("combobox").first().fill(plants[0]!.eic);
    await page.getByRole("option").click();
    await page.clock.runFor(450);
    await expect(axis).not.toHaveValue("720");
    await page.clock.runFor(1900);
    await expect(axis).toHaveValue("720");
    await page.getByRole("button", { name: "Şimdi 22:30" }).click();
    await expect(axis).toHaveValue("1350");
});

test("the axis shows its focus frame for the keyboard, not for a press", async ({
    page,
}) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto("/tr/");
    const axis = page.getByRole("slider").first();
    const frame = axis.locator("..");
    await axis.click();
    await expect(frame).toHaveCSS("outline-style", "none");
    await axis.press("ArrowRight");
    await expect(frame).toHaveCSS("outline-style", "solid");
});

for (const width of [360, 390])
    test(`no text on the home page is under 12 px at ${width}px`, async ({
        page,
    }) => {
        await page.setViewportSize({ width, height: 844 });
        await page.emulateMedia({ reducedMotion: "reduce" });
        await page.goto("/tr/");
        await page.getByRole("button", { name: "Arızalı gün" }).click();
        await expect(page.getByRole("slider").first()).toBeVisible();
        const small = await page
            .locator("main *")
            .evaluateAll((elements) =>
                elements
                    .filter(
                        (element) =>
                            [...element.childNodes].some(
                                (node) =>
                                    node.nodeType === Node.TEXT_NODE &&
                                    node.textContent!.trim(),
                            ) &&
                            parseFloat(getComputedStyle(element).fontSize) < 12,
                    )
                    .map((element) => element.textContent),
            );
        expect(small).toEqual([]);
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBe(width);
    });

test("solar-palette blends skyTop continuously in OKLab across -18..+75 deg with zero -4 deg cliff and >= 4.5:1 veil contrast", () => {
    const channel = (v: number) => {
        const s = v / 255;
        return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
    };
    const lum = ([r, g, b]: RGB) =>
        0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b);
    const contrast = (a: RGB, b: RGB) => {
        const [hi, lo] = [lum(a), lum(b)].sort((x, y) => y - x);
        return (hi! + 0.05) / (lo! + 0.05);
    };

    let switches = 0;
    let prevPolarity: string | null = null;
    let prevSky: RGB | null = null;
    for (let tenth = 750; tenth >= -180; tenth--) {
        const alt = tenth / 10;
        const p = skyState(alt);
        expect(
            contrast(p.veil, p.ink),
            `veil ink at ${alt}`,
        ).toBeGreaterThanOrEqual(8.5);
        expect(
            contrast(p.veil, p.muted),
            `veil muted at ${alt}`,
        ).toBeGreaterThanOrEqual(5.5);
        expect(
            contrast(p.stripBg, p.stripInk),
            `strip ink at ${alt}`,
        ).toBeGreaterThanOrEqual(12.5);
        if (prevSky) {
            for (let c = 0; c < 3; c++) {
                expect(
                    Math.abs(p.skyTop[c]! - prevSky[c]!),
                    `continuous skyTop channel ${c} at ${alt}`,
                ).toBeLessThanOrEqual(4);
            }
        }
        if (prevPolarity && p.polarity !== prevPolarity) {
            switches++;
            expect(alt).toBeLessThan(DUSK_INK_SWITCH_ALTITUDE);
            expect(alt).toBeGreaterThanOrEqual(DUSK_INK_SWITCH_ALTITUDE - 0.11);
        }
        prevPolarity = p.polarity;
        prevSky = p.skyTop;
    }
    expect(switches).toBe(1);

    // Zero cliff across the former -4° boundary (both dark below -3°).
    const atNeg4 = skyState(-4);
    const belowNeg4 = skyState(-4.01);
    expect(atNeg4.polarity).toBe("dark");
    expect(belowNeg4.polarity).toBe("dark");
    for (let c = 0; c < 3; c++) {
        expect(
            Math.abs(atNeg4.skyTop[c]! - belowNeg4.skyTop[c]!),
        ).toBeLessThanOrEqual(1);
    }

    // Deep navy strip stays steady across all altitudes.
    expect(skyState(30).stripBg).toEqual([15, 46, 64]);
    expect(skyState(0).stripBg).toEqual([15, 46, 64]);
    expect(skyState(-18).stripBg).toEqual([15, 46, 64]);
});

test("before-sunrise arrival parks on today's daylight preview on scroll and toggles live night sky atomically", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1280, height: 844 });
    // Pre-dawn in Turkey (01:30 TRT = 22:30 UTC).
    const nightEpoch = Date.parse("2026-12-29T01:30:00+03:00");
    await page.addInitScript((fixed) => {
        const RealDate = Date;
        class FrozenDate extends RealDate {
            constructor(...args: unknown[]) {
                super(
                    ...(args.length
                        ? (args as [number])
                        : ([fixed] as [number])),
                );
            }
            static override now() {
                return fixed;
            }
        }
        window.Date = FrozenDate as DateConstructor;
    }, nightEpoch);

    await page.goto("/tr/");
    const homeRoot = page.locator('[data-page="home"]');
    const canvas = page.locator("canvas[data-solar-canvas]");
    const strip = page.locator("[data-solar-strip]");
    await expect(canvas).toBeVisible();
    await expect(homeRoot).toHaveAttribute("data-solar-ready", "");

    const sampleSkyLuminance = () =>
        canvas.evaluate((el: HTMLCanvasElement) => {
            const ctx = el.getContext("2d");
            if (!ctx || el.width === 0 || el.height === 0) return null;
            const [r, g, b] = ctx.getImageData(
                Math.floor(el.width * 0.8),
                Math.floor(el.height * 0.2),
                1,
                1,
            ).data;
            return 0.2126 * r! + 0.7152 * g! + 0.0722 * b!;
        });

    // Scrolling cancels the sweep onto today's 12:00-13:00 daylight preview (no snap to pitch black).
    await expect(homeRoot).toHaveAttribute("data-sky", /day|low/);
    await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
    await expect(homeRoot).toHaveAttribute("data-sky", "day");
    await expect(strip).toHaveCSS("background-color", "rgb(15, 46, 64)");
    await page.evaluate(() => window.scrollTo(0, 0));
    await expect(page.locator("[data-solar-preview]")).toHaveText(
        "Bugün, 12:00–13:00",
    );
    await expect.poll(sampleSkyLuminance).toBeGreaterThan(180);

    // 1-tap Şimdi 01:30 ☾ switches atomically to live starry night sky.
    await page.getByRole("button", { name: "Şimdi 01:30" }).click();
    await expect(homeRoot).toHaveAttribute("data-sky", "night");
    await expect(homeRoot).toHaveAttribute("data-polarity", "dark");
    await expect(strip).toHaveCSS("background-color", "rgb(15, 46, 64)");
    await expect.poll(sampleSkyLuminance).toBeLessThan(80);

    // Scrubbing back to 12:30 restores daylight sky atomically.
    const slider = page.getByRole("slider").first();
    await slider.fill("750");
    await expect(homeRoot).toHaveAttribute("data-sky", "day");
    await expect(homeRoot).toHaveAttribute("data-polarity", "light");
    await expect.poll(sampleSkyLuminance).toBeGreaterThan(180);
});

test("mobile 390px and desktop 1440px home keep layout, 15:30 plan, soft-snap, menu, reduced-motion and CSP clean", async ({
    page,
    request,
}) => {
    const consoleErrors: string[] = [];
    const cspViolations: string[] = [];
    page.on("console", (msg) => {
        if (msg.type() === "error") consoleErrors.push(msg.text());
    });
    page.on("pageerror", (err) => consoleErrors.push(err.message));

    await page.setViewportSize({ width: 390, height: 844 });
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.exposeFunction("__reportCsp", (entry: string) => {
        cspViolations.push(entry);
    });
    await page.addInitScript(() => {
        window.addEventListener("securitypolicyviolation", (event) => {
            const report = (
                window as unknown as { __reportCsp?: (entry: string) => void }
            ).__reportCsp;
            report?.(
                `${location.pathname}:${event.violatedDirective}:${event.blockedURI}`,
            );
        });
    });
    await page.goto("/");

    // Primary output figure keeps its full reading size (not shrunk by helper span rules).
    const mobileFigureSize = await page
        .locator("[data-solar-strip] strong .figure")
        .first()
        .evaluate((el) => parseFloat(getComputedStyle(el).fontSize));
    expect(mobileFigureSize).toBeGreaterThanOrEqual(16);

    const scheduleLabel = page.getByText("15:30 next-day KGÜP");
    const sunsetLabel = page
        .locator("span", { hasText: /Sunset\s+\d{2}:\d{2}/ })
        .first();
    await expect(scheduleLabel).toBeVisible();
    await expect(sunsetLabel).toBeVisible();
    const sBox = (await scheduleLabel.boundingBox())!;
    const sunBox = (await sunsetLabel.boundingBox())!;
    const overlaps =
        sBox.x < sunBox.x + sunBox.width &&
        sBox.x + sBox.width > sunBox.x &&
        sBox.y < sunBox.y + sunBox.height &&
        sBox.y + sBox.height > sunBox.y;
    expect(overlaps).toBe(false);

    // Scrubber thumb stays above the 03 hour tick (5-row axis grid).
    const slider = page.getByRole("slider").first();
    await slider.fill("180");
    const track = slider.locator("..");
    const tick03 = track.locator("span", { hasText: /^03$/ });
    const tickBox = (await tick03.boundingBox())!;
    const plotBox = (await track.locator("svg").first().boundingBox())!;
    expect(tickBox.y).toBeGreaterThanOrEqual(plotBox.y + plotBox.height);

    // Reduced-motion preserves no running spatial animations.
    const activeAnims = await page.evaluate(
        () => document.getAnimations().length,
    );
    expect(activeAnims).toBe(0);

    // Mobile buttons and menu toggle meet 44x44px target size.
    for (const name of ["Now", "Fixed", "Tracker, 17% more a year"]) {
        const box = (await page
            .getByRole("button", { name, exact: true })
            .boundingBox())!;
        expect(box.width, name).toBeGreaterThanOrEqual(44);
        expect(box.height, name).toBeGreaterThanOrEqual(44);
    }
    const menuDetails = page.locator("header details");
    const menuSummary = menuDetails.locator("summary");
    expect((await menuSummary.boundingBox())!.height).toBeGreaterThanOrEqual(
        44,
    );
    const topBar = menuSummary.locator('[data-menu-bar="top"]');
    const bottomBar = menuSummary.locator('[data-menu-bar="bottom"]');
    await expect(menuDetails).toHaveCSS("border-top-width", "0px");
    await expect(topBar).toHaveCSS("transform", "none");
    await menuSummary.click();
    await expect(menuDetails).toHaveAttribute("open", "");
    await expect(menuSummary).toHaveCSS("margin-bottom", "0px");
    await expect(topBar).not.toHaveCSS("transform", "none");
    await expect(bottomBar).not.toHaveCSS("transform", "none");

    await expect(
        menuDetails
            .locator("nav")
            .getByRole("link", { name: "Create an account" }),
    ).toHaveCount(0);
    await expect(
        page
            .locator("header > div > div > a")
            .filter({ hasText: "Create an account" }),
    ).toBeVisible();
    await menuSummary.click();
    await expect(menuDetails).not.toHaveAttribute("open", "");

    // Hero search listbox anchors flush beneath the permanent unlicensed link without covering it.
    const input = page.getByRole("combobox").first();
    await input.fill("Konya");
    const listbox = page.getByRole("listbox").first();
    await expect(listbox).toBeVisible();
    const noteLink = page
        .getByRole("link", {
            name: "Unlicensed or not listed? Create an account",
            exact: true,
        })
        .first();
    const noteBox = (await noteLink.boundingBox())!;
    const listBox = (await listbox.boundingBox())!;
    expect(listBox.y).toBeGreaterThanOrEqual(noteBox.y + noteBox.height);
    expect(listBox.y - (noteBox.y + noteBox.height)).toBeLessThanOrEqual(12);

    // Desktop 1440px layout + soft-snap near 12:30 (750) on pointer release.
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/tr/");
    const desktopFigureSize = await page
        .locator("[data-solar-strip] strong .figure")
        .first()
        .evaluate((el) => parseFloat(getComputedStyle(el).fontSize));
    expect(desktopFigureSize).toBeGreaterThanOrEqual(20);
    const trSlider = page.getByRole("slider").first();
    await trSlider.scrollIntoViewIfNeeded();
    const sRect = (await trSlider.boundingBox())!;
    // Drag into the +-6 min soft-snap zone around 12:30 (750), proving smooth drag then snap on release.
    const yMid = sRect.y + sRect.height / 2;
    let curX = sRect.x + sRect.width * 0.4;
    await page.mouse.move(curX, yMid);
    await page.mouse.down();
    curX = sRect.x + sRect.width * (750 / 1439);
    await page.mouse.move(curX, yMid, { steps: 6 });
    let draggedVal = Number(await trSlider.inputValue());
    for (let step = 0; step < 8 && Math.abs(draggedVal - 753) > 2; step++) {
        curX += ((753 - draggedVal) / 1439) * sRect.width;
        await page.mouse.move(curX, yMid);
        draggedVal = Number(await trSlider.inputValue());
    }
    expect(draggedVal).toBeGreaterThanOrEqual(751);
    expect(draggedVal).toBeLessThanOrEqual(756);
    await page.mouse.up();
    await expect(trSlider).toHaveValue("750");
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(1440);

    // KGUP guide renders responsive AVIF/WebP <picture> cover, OG metadata & cacheable static cover headers.
    await page.goto("/tr/rehber/kgup/");
    const coverImg = page.locator("picture img").first();
    await expect(coverImg).toHaveAttribute("width", "1344");
    await expect(coverImg).toHaveAttribute("height", "756");
    await expect(coverImg).toHaveAttribute("loading", "lazy");
    await expect(coverImg).toHaveAttribute("alt", /güneş panelleri/);
    await expect(page.locator('meta[property="og:image"]')).toHaveAttribute(
        "content",
        "https://pyracast.app/guides/kgup-kapak-1344.jpg",
    );
    await expect(
        page.locator('meta[property="og:image:width"]'),
    ).toHaveAttribute("content", "1344");
    await expect(
        page.locator('meta[property="og:image:height"]'),
    ).toHaveAttribute("content", "756");
    await expect(
        page.locator('picture source[type="image/avif"]').first(),
    ).toHaveAttribute("srcset", /kgup-kapak-480\.avif/);
    await expect(
        page.locator('picture source[type="image/webp"]').first(),
    ).toHaveAttribute("srcset", /kgup-kapak-480\.webp/);
    await expect(page.locator("[data-guide-progress]")).toHaveCount(1);

    const coverRes = await request.get("/guides/kgup-kapak-480.avif");
    expect(coverRes.status()).toBe(200);
    expect(coverRes.headers()["cache-control"] ?? "").not.toContain("no-store");
    expect(coverRes.headers()["x-robots-tag"] ?? "").not.toContain("noindex");

    expect(consoleErrors).toEqual([]);
    expect(cspViolations).toEqual([]);
});

// Scrub across the -3° twilight switch, -4° civil twilight, and deep night on 29 Dec 2026 in Konya.
for (const [label, minuteValue, expectedPolarity] of [
    ["low", "1074", "light"],
    ["dusk", "1076", "dark"],
    ["dusk", "1081", "dark"],
    ["night", "1320", "dark"],
] as const)
    test(`real painted canvas maintains >= 4.5:1 text contrast behind header and hero copy at minute ${minuteValue} (${label}) from 320 to 1440px`, async ({
        page,
    }) => {
        const epoch = Date.parse("2026-12-29T12:00:00+03:00");
        await page.emulateMedia({ reducedMotion: "reduce" });
        await page.addInitScript((fixed) => {
            const RealDate = Date;
            class FrozenDate extends RealDate {
                constructor(...args: unknown[]) {
                    super(
                        ...(args.length
                            ? (args as [number])
                            : ([fixed] as [number])),
                    );
                }
                static override now() {
                    return fixed;
                }
            }
            window.Date = FrozenDate as DateConstructor;
        }, epoch);
        for (const viewport of [
            { width: 320, height: 700 },
            { width: 390, height: 844 },
            { width: 768, height: 1024 },
            { width: 1120, height: 800 },
            { width: 1440, height: 900 },
        ]) {
            await page.setViewportSize(viewport);
            await page.goto("/tr/");
            const homeRoot = page.locator('[data-page="home"]');
            await expect(homeRoot).toHaveAttribute("data-solar-ready", "");
            await page.getByRole("slider").first().fill(minuteValue);
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBe(viewport.width);
            await expect(homeRoot).toHaveAttribute("data-sky", label);
            await expect(homeRoot).toHaveAttribute(
                "data-polarity",
                expectedPolarity,
            );

            const result = await page.evaluate(() => {
                const canvas = document.querySelector(
                    "canvas[data-solar-canvas]",
                ) as HTMLCanvasElement;
                const ctx = canvas.getContext("2d")!;
                const cRect = canvas.getBoundingClientRect();
                const parseRgb = (css: string) =>
                    css
                        .match(/[\d.]+/g)!
                        .slice(0, 3)
                        .map(Number) as [number, number, number];
                const channel = (v: number) => {
                    const s = v / 255;
                    return s <= 0.04045
                        ? s / 12.92
                        : ((s + 0.055) / 1.055) ** 2.4;
                };
                const lum = ([r, g, b]: [number, number, number]) =>
                    0.2126 * channel(r) +
                    0.7152 * channel(g) +
                    0.0722 * channel(b);
                const contrast = (
                    a: [number, number, number],
                    b: [number, number, number],
                ) => {
                    const [hi, lo] = [lum(a), lum(b)].sort((x, y) => y - x);
                    return (hi! + 0.05) / (lo! + 0.05);
                };
                const contrastBehind = (el: HTMLElement) => {
                    const rect = el.getBoundingClientRect();
                    const fg = parseRgb(getComputedStyle(el).color);
                    let w = Infinity;
                    for (const fx of [0.2, 0.5, 0.8]) {
                        const px = Math.min(
                            canvas.width - 1,
                            Math.max(
                                0,
                                Math.round(
                                    ((rect.left +
                                        rect.width * fx -
                                        cRect.left) /
                                        cRect.width) *
                                        canvas.width,
                                ),
                            ),
                        );
                        const py = Math.min(
                            canvas.height - 1,
                            Math.max(
                                0,
                                Math.round(
                                    ((rect.top +
                                        rect.height * 0.5 -
                                        cRect.top) /
                                        cRect.height) *
                                        canvas.height,
                                ),
                            ),
                        );
                        const [r, g, b] = ctx.getImageData(px, py, 1, 1).data;
                        w = Math.min(w, contrast(fg, [r!, g!, b!]));
                    }
                    return w;
                };
                const targets = [
                    document.querySelector("header a"),
                    document.querySelector("h1"),
                    ...Array.from(document.querySelectorAll("main section p")),
                    ...Array.from(
                        document.querySelectorAll("[data-solar-lead] small"),
                    ),
                ].filter(
                    (el): el is HTMLElement =>
                        Boolean(el) &&
                        el!.getBoundingClientRect().height > 0 &&
                        el!.getBoundingClientRect().bottom <= cRect.bottom,
                );
                let worst = Infinity;
                for (const el of targets) {
                    worst = Math.min(worst, contrastBehind(el));
                }
                const header = document.querySelector("header")!;
                const details = header.querySelector("details") as HTMLElement;
                const summary = details.querySelector("summary") as HTMLElement;
                const summaryVisible =
                    summary.getBoundingClientRect().height > 0;
                return {
                    worst,
                    detailsBorderTop: getComputedStyle(details).borderTopWidth,
                    summaryColor: getComputedStyle(summary).color,
                    headerColor: getComputedStyle(header).color,
                    summaryContrast: summaryVisible
                        ? contrastBehind(summary)
                        : null,
                };
            });
            expect(
                result.worst,
                `${label} at ${viewport.width}px`,
            ).toBeGreaterThanOrEqual(4.5);
            expect(result.detailsBorderTop).toBe("0px");
            if (viewport.width <= 768) {
                expect(result.summaryColor).toBe(result.headerColor);
                expect(
                    result.summaryContrast,
                    `${label} summary contrast at ${viewport.width}px`,
                ).toBeGreaterThanOrEqual(label === "low" ? 4.5 : 7);
            }
        }
    });

test("DayAxis and ComparisonExample use directionless 400ms settle-wash, preserve night contrast, and respect reduced motion", async ({
    page,
}) => {
    const noonEpoch = Date.parse("2026-12-29T12:45:00+03:00");
    await page.addInitScript((fixed) => {
        const RealDate = Date;
        class FrozenDate extends RealDate {
            constructor(...args: unknown[]) {
                super(
                    ...(args.length
                        ? (args as [number])
                        : ([fixed] as [number])),
                );
            }
            static override now() {
                return fixed;
            }
        }
        window.Date = FrozenDate as DateConstructor;
    }, noonEpoch);
    await page.emulateMedia({ reducedMotion: "no-preference" });
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto("/tr/");
    const strip = page.locator("[data-solar-strip]");
    const slider = strip.getByRole("slider");

    type WashRecord = {
        scope: "strip" | "comparison";
        name: string;
        duration: string;
        hasDataDir: boolean;
        washBg: string;
        worstContrast: number | null;
    };
    await page.evaluate(() => {
        const log: WashRecord[] = [];
        (window as unknown as { __washLog?: WashRecord[] }).__washLog = log;
        const parse = (css: string) =>
            css.match(/[\d.]+/g)!.map(Number) as [
                number,
                number,
                number,
                number?,
            ];
        const ch = (v: number) => {
            const c = v / 255;
            return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
        };
        const lum = ([r, g, b]: [number, number, number]) =>
            0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b);
        document.addEventListener("animationstart", (event) => {
            const target = event.target;
            if (
                !(target instanceof HTMLElement) ||
                !target.classList.contains("solar-settle-wash")
            ) {
                return;
            }
            const stripEl = target.closest("[data-solar-strip]");
            const compEl = target.closest("dd.solar-figure-wrap");
            if (!stripEl && !compEl) return;
            const s = getComputedStyle(target);
            let worstContrast: number | null = null;
            if (stripEl) {
                const wrap = target.closest(".solar-figure-wrap")!;
                const fg = parse(getComputedStyle(wrap).color);
                const bg = parse(getComputedStyle(stripEl).backgroundColor);
                const washBg = parse(s.backgroundColor);
                const contrastAt = (alpha: number) => {
                    const comp: [number, number, number] = [
                        Math.round(washBg[0] * alpha + bg[0] * (1 - alpha)),
                        Math.round(washBg[1] * alpha + bg[1] * (1 - alpha)),
                        Math.round(washBg[2] * alpha + bg[2] * (1 - alpha)),
                    ];
                    const [hi, lo] = [
                        lum([fg[0], fg[1], fg[2]]),
                        lum(comp),
                    ].sort((a, b) => b - a);
                    return (hi! + 0.05) / (lo! + 0.05);
                };
                worstContrast = Math.min(contrastAt(0.45), contrastAt(1));
            }
            log.push({
                scope: stripEl ? "strip" : "comparison",
                name: s.animationName,
                duration: s.animationDuration,
                hasDataDir: target.hasAttribute("data-dir"),
                washBg: s.backgroundColor,
                worstContrast,
            });
        });
    });
    const washEvents = (scope: "strip" | "comparison") =>
        page.evaluate(
            (wanted) =>
                (
                    (window as unknown as { __washLog?: WashRecord[] })
                        .__washLog ?? []
                ).filter((item) => item.scope === wanted),
            scope,
        );

    await slider.fill("0");
    await expect(page.locator('[data-page="home"]')).toHaveAttribute(
        "data-sky",
        "night",
    );

    // Clicking Şimdi from 00:00 (daily total) to live 12:45 (hourly output) triggers directionless 400ms wash.
    await strip.getByRole("button", { name: "Şimdi" }).click();
    await expect.poll(async () => (await washEvents("strip")).length).toBe(1);
    const firstStrip = (await washEvents("strip"))[0]!;
    expect(firstStrip.name).toBe("solarSettleWash");
    expect(firstStrip.duration).toBe("0.4s");
    expect(firstStrip.hasDataDir).toBe(false);

    // Clicking Şimdi from low morning output (08:30) to live 12:45 starts a genuinely new animation.
    await slider.fill("510");
    await strip.getByRole("button", { name: "Şimdi" }).click();
    await expect.poll(async () => (await washEvents("strip")).length).toBe(2);
    expect((await washEvents("strip"))[1]!.hasDataDir).toBe(false);

    // Nighttime discrete commit triggers dark-safe directionless wash and keeps >= 4.5:1 contrast over dark strip.
    await slider.fill("0");
    await expect(page.locator('[data-page="home"]')).toHaveAttribute(
        "data-sky",
        "night",
    );
    let expectedStripCount = 2;
    let nightStripWashBg = "";
    for (const buttonPattern of [/^Sabit/, /takip sistemi/i] as const) {
        const label = String(buttonPattern);
        await strip.getByRole("button", { name: buttonPattern }).click();
        expectedStripCount += 1;
        await expect
            .poll(async () => (await washEvents("strip")).length)
            .toBe(expectedStripCount);
        const rec = (await washEvents("strip")).at(-1)!;
        expect(rec.name, label).toBe("solarSettleWash");
        expect(rec.duration, label).toBe("0.4s");
        expect(rec.hasDataDir, label).toBe(false);
        expect(rec.worstContrast!, label).toBeGreaterThanOrEqual(4.5);
        nightStripWashBg = rec.washBg;
    }

    // ComparisonExample discriminating regression A:
    // Select 18:00 (0,1 MWh in both Cloudy and Clear) -> clicking Açık gün / Bulutlu gün must NOT trigger an extra wash.
    const compRange = page.getByRole("slider", { name: "Karşılaştırma saati" });
    await compRange.scrollIntoViewIfNeeded();
    await compRange.focus();
    const compBox = (await compRange.boundingBox())!;
    const compX = (index: number) => 8 + ((compBox.width - 16) * index) / 14;
    const compY = compBox.height / 2;
    await page.mouse.move(compBox.x + compX(7), compBox.y + compY);
    await page.mouse.down();
    await page.mouse.move(compBox.x + compX(13), compBox.y + compY, {
        steps: 4,
    });
    await page.mouse.up();
    await expect(compRange).toHaveAttribute(
        "aria-valuetext",
        /18:00–19:00, KGÜP tahmini 0,1 MWh/,
    );
    await expect
        .poll(async () => (await washEvents("comparison")).length)
        .toBe(1);
    await page.getByRole("button", { name: "Açık gün" }).click();
    await expect(compRange).toHaveAttribute(
        "aria-valuetext",
        /18:00–19:00, KGÜP tahmini 0,1 MWh/,
    );
    expect(await washEvents("comparison")).toHaveLength(1);
    await page.getByRole("button", { name: "Bulutlu gün" }).click();
    expect(await washEvents("comparison")).toHaveLength(1);

    // ComparisonExample discriminating regression B:
    // Drag to 12:00 (7,3 MWh) -> ArrowRight to 13:00 (6,9 MWh) MUST trigger a wash.
    await compRange.focus();
    await page.mouse.move(compBox.x + compX(13), compBox.y + compY);
    await page.mouse.down();
    await page.mouse.move(compBox.x + compX(7), compBox.y + compY, {
        steps: 4,
    });
    await page.mouse.up();
    await expect(compRange).toHaveAttribute(
        "aria-valuetext",
        /12:00–13:00, KGÜP tahmini 7,3 MWh/,
    );
    await expect
        .poll(async () => (await washEvents("comparison")).length)
        .toBe(2);
    await compRange.focus();
    await page.keyboard.press("ArrowRight");
    await expect(compRange).toHaveAttribute(
        "aria-valuetext",
        /13:00–14:00, KGÜP tahmini 6,9 MWh/,
    );
    await expect
        .poll(async () => (await washEvents("comparison")).length)
        .toBe(3);

    // Drag to 10:00 (2,4 MWh) -> click Açık gün (6,3 MWh): directionless 400ms wash with light-surface color
    // even while the hero sky is night.
    await compRange.focus();
    await page.mouse.move(compBox.x + compX(8), compBox.y + compY);
    await page.mouse.down();
    await page.mouse.move(compBox.x + compX(5), compBox.y + compY, {
        steps: 4,
    });
    await page.mouse.up();
    await expect(compRange).toHaveAttribute(
        "aria-valuetext",
        /10:00–11:00, KGÜP tahmini 2,4 MWh/,
    );
    await expect
        .poll(async () => (await washEvents("comparison")).length)
        .toBe(4);
    await page.getByRole("button", { name: "Açık gün" }).click();
    await expect(compRange).toHaveAttribute(
        "aria-valuetext",
        /10:00–11:00, KGÜP tahmini 6,3 MWh/,
    );
    await expect
        .poll(async () => (await washEvents("comparison")).length)
        .toBe(5);
    const compRec = (await washEvents("comparison")).at(-1)!;
    expect(compRec.name).toBe("solarSettleWash");
    expect(compRec.duration).toBe("0.4s");
    expect(compRec.hasDataDir).toBe(false);
    expect(compRec.washBg).not.toBe(nightStripWashBg);

    // Under prefers-reduced-motion: reduce, neither DayAxis nor ComparisonExample renders a wash,
    // and switching back to no-preference never replays a stale wash.
    await expect(strip.locator(".solar-settle-wash")).toHaveCount(0);
    await expect(
        page.locator("dd.solar-figure-wrap .solar-settle-wash"),
    ).toHaveCount(0);
    await page.emulateMedia({ reducedMotion: "reduce" });
    await strip.getByRole("button", { name: /^Sabit/ }).click();
    await page.getByRole("button", { name: "Bulutlu gün" }).click();
    await expect(strip.locator(".solar-settle-wash")).toHaveCount(0);
    await expect(
        page.locator("dd.solar-figure-wrap .solar-settle-wash"),
    ).toHaveCount(0);
    expect(await washEvents("strip")).toHaveLength(expectedStripCount);
    expect(await washEvents("comparison")).toHaveLength(5);
    await page.emulateMedia({ reducedMotion: "no-preference" });
    expect(await washEvents("strip")).toHaveLength(expectedStripCount);
    expect(await washEvents("comparison")).toHaveLength(5);
});

test("DayAxis tracks the live reading across clock ticks before keyboard commits", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-12-29T12:59:00+03:00") });
    await page.emulateMedia({ reducedMotion: "no-preference" });
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto("/tr/");
    const strip = page.locator("[data-solar-strip]");
    const slider = strip.getByRole("slider");
    const output = strip.locator(".solar-figure-wrap .figure");

    await strip.evaluate((root) => {
        (
            window as unknown as { __liveStripStarts?: number }
        ).__liveStripStarts = 0;
        root.addEventListener("animationstart", (event) => {
            if (
                event.target instanceof HTMLElement &&
                event.target.classList.contains("solar-settle-wash")
            ) {
                (
                    window as unknown as { __liveStripStarts: number }
                ).__liveStripStarts += 1;
            }
        });
    });
    const stripStarts = () =>
        page.evaluate(
            () =>
                (window as unknown as { __liveStripStarts?: number })
                    .__liveStripStarts ?? 0,
        );

    await expect(output).toHaveText("3,81 MWh");
    // Advance live clock across the 13:00 hour boundary: reading updates silently with zero wash.
    await page.clock.fastForward("01:00");
    await expect(output).toHaveText("3,84 MWh");
    expect(await stripStarts()).toBe(0);

    // ArrowRight stays in the 13:00 hour (3,84 -> 3,84 MWh): must NOT falsely wash against stale 3,81 MWh.
    await slider.focus();
    await page.keyboard.press("ArrowRight");
    await expect(output).toHaveText("3,84 MWh");
    expect(await stripStarts()).toBe(0);

    // ArrowLeft back into the 12:00 hour (3,84 -> 3,81 MWh): MUST wash once.
    await page.keyboard.press("ArrowLeft");
    await page.keyboard.press("ArrowLeft");
    await expect(output).toHaveText("3,81 MWh");
    await expect.poll(stripStarts).toBe(1);
});

test("hero mount toggles, sunset label, and EN Write to us stay cleanly separated at 390px and 1440px", async ({
    page,
}) => {
    const fixedEpoch = Date.parse("2026-12-26T09:00:00+03:00");
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.addInitScript((fixed) => {
        const RealDate = Date;
        class FrozenDate extends RealDate {
            constructor(...args: unknown[]) {
                super(
                    ...(args.length
                        ? (args as [number])
                        : ([fixed] as [number])),
                );
            }
            static override now() {
                return fixed;
            }
        }
        window.Date = FrozenDate as DateConstructor;
    }, fixedEpoch);

    for (const [path, mobileButtons, desktopButtons, sunsetPattern] of [
        [
            "/",
            ["Fixed", "Tracker, 17% more a year"],
            ["Fixed, 30° south", "Tracker, 17% more a year"],
            /Sunset\s+\d{2}:\d{2}/,
        ],
        [
            "/tr/",
            ["Sabit", "Takip sistemi, yılda %17 fazla"],
            ["Sabit, 30° güney", "Takip sistemi, yılda %17 fazla"],
            /Gün batımı\s+\d{2}:\d{2}/,
        ],
    ] as const) {
        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto(path);
        await page.evaluate(() => document.fonts.ready);
        await expect(page.locator('[data-page="home"]')).toHaveAttribute(
            "data-solar-ready",
            "",
        );

        let maxButtonBottom = 0;
        for (const label of mobileButtons) {
            const btn = page.getByRole("button", { name: label, exact: true });
            const metrics = await btn.evaluate((el) => {
                const box = el.getBoundingClientRect();
                const rects = [...el.children]
                    .filter((child) => {
                        const s = getComputedStyle(child);
                        return (
                            s.display !== "none" && s.position !== "absolute"
                        );
                    })
                    .map((child) => {
                        const range = document.createRange();
                        range.selectNodeContents(child);
                        return range.getBoundingClientRect();
                    });
                const left = Math.min(...rects.map((r) => r.left));
                const right = Math.max(...rects.map((r) => r.right));
                return {
                    width: box.width,
                    height: box.height,
                    bottom: box.bottom,
                    leftPad: left - box.left,
                    rightPad: box.right - right,
                    scrollWidth: el.scrollWidth,
                    clientWidth: el.clientWidth,
                };
            });
            expect(
                metrics.width,
                `${path} ${label} width`,
            ).toBeGreaterThanOrEqual(44);
            expect(
                metrics.height,
                `${path} ${label} height`,
            ).toBeGreaterThanOrEqual(44);
            expect(
                metrics.leftPad,
                `${path} ${label} left pad`,
            ).toBeGreaterThanOrEqual(8);
            expect(
                metrics.rightPad,
                `${path} ${label} right pad`,
            ).toBeGreaterThanOrEqual(8);
            expect(
                metrics.scrollWidth,
                `${path} ${label} overflow`,
            ).toBeLessThanOrEqual(metrics.clientWidth);
            maxButtonBottom = Math.max(maxButtonBottom, metrics.bottom);
        }

        const sunset = page
            .locator("[data-solar-strip] span", { hasText: sunsetPattern })
            .first();
        const sunsetBox = (await sunset.boundingBox())!;
        expect(
            sunsetBox.y - maxButtonBottom,
            `${path} gap between mount toggle and sunset label at 390px`,
        ).toBeGreaterThanOrEqual(8);

        // Scan the painted canvas around the noon "12" label to verify real pixel clearance below hero sub-copy.
        const heroGap = await page.evaluate((isEn) => {
            const lead = document.querySelector("[data-solar-lead]")!;
            const canvas = document.querySelector(
                "canvas[data-solar-canvas]",
            ) as HTMLCanvasElement;
            const ctx = canvas.getContext("2d")!;
            const cRect = canvas.getBoundingClientRect();
            const scaleX = canvas.width / cRect.width;
            const scaleY = canvas.height / cRect.height;
            const lastRect = lead.lastElementChild!.getBoundingClientRect();
            const writeLink = isEn
                ? [...lead.querySelectorAll("a")].find((a) =>
                      a.textContent?.includes("Write to us"),
                  )
                : null;
            const anchorBottom = writeLink
                ? writeLink.getBoundingClientRect().bottom + 4
                : lastRect.bottom;
            const yStart = Math.max(
                0,
                Math.floor((anchorBottom - 20 - cRect.top) * scaleY),
            );
            const yEnd = canvas.height - 1;
            const xLeft = Math.floor(cRect.width * 0.36 * scaleX);
            const xRight = Math.ceil(cRect.width * 0.6 * scaleX);
            const refX = Math.floor(cRect.width * 0.3 * scaleX);
            const img = ctx.getImageData(
                0,
                0,
                canvas.width,
                canvas.height,
            ).data;
            let firstInkCssY: number | null = null;
            for (let py = yStart; py <= yEnd; py++) {
                const refIdx = (py * canvas.width + refX) * 4;
                const rr = img[refIdx]!;
                const rg = img[refIdx + 1]!;
                const rb = img[refIdx + 2]!;
                for (let px = xLeft; px <= xRight; px++) {
                    const idx = (py * canvas.width + px) * 4;
                    const diff =
                        Math.abs(img[idx]! - rr) +
                        Math.abs(img[idx + 1]! - rg) +
                        Math.abs(img[idx + 2]! - rb);
                    if (diff > 35) {
                        firstInkCssY = cRect.top + py / scaleY;
                        break;
                    }
                }
                if (firstInkCssY !== null) break;
            }
            const stripRect = document
                .querySelector("[data-solar-strip]")!
                .getBoundingClientRect();
            return {
                firstInkCssY,
                gap:
                    firstInkCssY === null
                        ? -Infinity
                        : firstInkCssY - anchorBottom,
                stripBottom: stripRect.bottom,
                scrollWidth: document.documentElement.scrollWidth,
            };
        }, path === "/");
        expect(
            heroGap.firstInkCssY,
            `${path} expected painted noon arc label on canvas at 390px`,
        ).not.toBeNull();
        expect(
            heroGap.gap,
            `${path} painted pixel gap between hero sub-copy and 12 sun-arc label at 390px`,
        ).toBeGreaterThanOrEqual(12);
        expect(
            heroGap.stripBottom,
            `${path} hero console strip fits within 844px mobile viewport`,
        ).toBeLessThanOrEqual(844);
        expect(
            heroGap.scrollWidth,
            `${path} horizontal overflow at 390px`,
        ).toBe(390);

        // Desktop 1440x900 remains balanced with generous toggle padding and clean hero separation.
        await page.setViewportSize({ width: 1440, height: 900 });
        await page.goto(path);
        await page.evaluate(() => document.fonts.ready);
        await expect(page.locator('[data-page="home"]')).toHaveAttribute(
            "data-solar-ready",
            "",
        );
        for (const label of desktopButtons) {
            const btn = page.getByRole("button", { name: label, exact: true });
            const pad = await btn.evaluate((el) => {
                const box = el.getBoundingClientRect();
                const rects = [...el.children]
                    .filter((child) => {
                        const s = getComputedStyle(child);
                        return (
                            s.display !== "none" && s.position !== "absolute"
                        );
                    })
                    .map((child) => {
                        const range = document.createRange();
                        range.selectNodeContents(child);
                        return range.getBoundingClientRect();
                    });
                const left = Math.min(...rects.map((r) => r.left));
                const right = Math.max(...rects.map((r) => r.right));
                return {
                    leftPad: left - box.left,
                    rightPad: box.right - right,
                };
            });
            expect(
                pad.leftPad,
                `${path} ${label} 1440 left`,
            ).toBeGreaterThanOrEqual(12);
            expect(
                pad.rightPad,
                `${path} ${label} 1440 right`,
            ).toBeGreaterThanOrEqual(12);
        }
        if (path === "/") {
            const writeBox = (await page
                .getByRole("link", { name: "Write to us" })
                .boundingBox())!;
            const stripBox = (await page
                .locator("[data-solar-strip]")
                .boundingBox())!;
            expect(
                stripBox.y - (writeBox.y + writeBox.height),
            ).toBeGreaterThanOrEqual(48);
            expect(writeBox.x + writeBox.width).toBeLessThan(765);
        }
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBe(1440);
    }

    // 360px narrow phone keeps symmetric toggle padding, sunset separation, and zero overflow.
    await page.setViewportSize({ width: 360, height: 844 });
    await page.goto("/tr/");
    await page.evaluate(() => document.fonts.ready);
    await expect(page.locator('[data-page="home"]')).toHaveAttribute(
        "data-solar-ready",
        "",
    );
    let max360Bottom = 0;
    for (const label of ["Sabit", "Takip sistemi, yılda %17 fazla"] as const) {
        const metrics = await page
            .getByRole("button", { name: label, exact: true })
            .evaluate((el) => {
                const box = el.getBoundingClientRect();
                const rects = [...el.children]
                    .filter((child) => {
                        const s = getComputedStyle(child);
                        return (
                            s.display !== "none" && s.position !== "absolute"
                        );
                    })
                    .map((child) => {
                        const range = document.createRange();
                        range.selectNodeContents(child);
                        return range.getBoundingClientRect();
                    });
                const left = Math.min(...rects.map((r) => r.left));
                const right = Math.max(...rects.map((r) => r.right));
                return {
                    bottom: box.bottom,
                    leftPad: left - box.left,
                    rightPad: box.right - right,
                    scrollWidth: el.scrollWidth,
                    clientWidth: el.clientWidth,
                };
            });
        expect(
            metrics.leftPad,
            `360px ${label} left pad`,
        ).toBeGreaterThanOrEqual(6);
        expect(
            metrics.rightPad,
            `360px ${label} right pad`,
        ).toBeGreaterThanOrEqual(6);
        expect(
            metrics.scrollWidth,
            `360px ${label} overflow`,
        ).toBeLessThanOrEqual(metrics.clientWidth);
        max360Bottom = Math.max(max360Bottom, metrics.bottom);
    }
    const sunset360 = (await page
        .locator("[data-solar-strip] span", {
            hasText: /Gün batımı\s+\d{2}:\d{2}/,
        })
        .first()
        .boundingBox())!;
    expect(sunset360.y - max360Bottom).toBeGreaterThanOrEqual(8);
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBe(360);

    // At solar noon (12:50 TRT) on 390px EN home, painted sun rays stay below the Write to us underline.
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/");
    await page.evaluate(() => document.fonts.ready);
    await page.getByRole("slider").first().fill("770");
    await expect(page.getByRole("slider").first()).toHaveValue("770");
    const noonGap = await page.evaluate(() => {
        const lead = document.querySelector("[data-solar-lead]")!;
        const writeLink = [...lead.querySelectorAll("a")].find((a) =>
            a.textContent?.includes("Write to us"),
        )!;
        const underlineY = writeLink.getBoundingClientRect().bottom + 4;
        const canvas = document.querySelector(
            "canvas[data-solar-canvas]",
        ) as HTMLCanvasElement;
        const ctx = canvas.getContext("2d")!;
        const cRect = canvas.getBoundingClientRect();
        const scaleX = canvas.width / cRect.width;
        const scaleY = canvas.height / cRect.height;
        const yStart = Math.max(
            2,
            Math.floor((underlineY - 24 - cRect.top) * scaleY),
        );
        const yEnd = canvas.height - 1;
        const xLeft = Math.floor(cRect.width * 0.35 * scaleX);
        const xRight = Math.ceil(cRect.width * 0.65 * scaleX);
        const img = ctx.getImageData(0, 0, canvas.width, canvas.height).data;
        let firstSunCssY: number | null = null;
        for (let py = yStart; py <= yEnd; py++) {
            for (let px = xLeft; px <= xRight; px++) {
                const idx = (py * canvas.width + px) * 4;
                const prevIdx = ((py - 2) * canvas.width + px) * 4;
                const diff =
                    Math.abs(img[idx]! - img[prevIdx]!) +
                    Math.abs(img[idx + 1]! - img[prevIdx + 1]!) +
                    Math.abs(img[idx + 2]! - img[prevIdx + 2]!);
                if (diff > 25) {
                    firstSunCssY = cRect.top + py / scaleY;
                    break;
                }
            }
            if (firstSunCssY !== null) break;
        }
        return {
            firstSunCssY,
            gap: firstSunCssY === null ? -Infinity : firstSunCssY - underlineY,
        };
    });
    expect(noonGap.firstSunCssY).not.toBeNull();
    expect(
        noonGap.gap,
        "solar-noon sun rays must stay below Write to us underline at 390px",
    ).toBeGreaterThanOrEqual(0);
});

test("Cloudflare city headers, interactive city switcher, dual-curve ghost line, Midnight Sun, and promoted #comparison work end-to-end", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.setExtraHTTPHeaders({
        "cf-ipcountry": "TR",
        "cf-ipcity": "Sanliurfa",
    });
    await page.clock.setFixedTime(new Date("2026-12-29T09:30:00Z"));
    await page.goto("/tr/");

    // #comparison is promoted directly below the hero (before PriceExample and #how MarketDay).
    const sectionOrder = await page.evaluate(() => {
        const opening = document.querySelector("[data-solar-opening]")!;
        const comparison = document.getElementById("comparison")!;
        const how = document.getElementById("how")!;
        const price = document.querySelector(".solar-price")!;
        return {
            compAfterHero:
                comparison.getBoundingClientRect().top >=
                opening.getBoundingClientRect().bottom - 2,
            compBeforePrice:
                comparison.getBoundingClientRect().top <
                price.getBoundingClientRect().top,
            priceBeforeHow:
                price.getBoundingClientRect().top <
                how.getBoundingClientRect().top,
        };
    });
    expect(sectionOrder).toEqual({
        compAfterHero: true,
        compBeforePrice: true,
        priceBeforeHow: true,
    });

    // Autonomous operations vision and dusk Panorama remain intact.
    await expect(
        page.getByRole("heading", {
            name: "Hedefimiz otonom işletme.",
            exact: true,
        }),
    ).toBeVisible();

    // Validated cf-ipcity opens directly on Şanlıurfa with dual-curve DayAxis and tracker yearly lead.
    const strip = page.locator("[data-solar-strip]");
    const cityBtn = strip.getByRole("button", { name: "Şanlıurfa" });
    await expect(cityBtn).toBeVisible();
    const tracker = strip.getByRole("button", { name: "Takip sistemi" });
    await expect(tracker).toHaveAttribute("aria-pressed", "true");
    await expect(
        strip.locator("[data-solar-mount] button").first(),
    ).toHaveAccessibleName("Takip sistemi, yılda %18 fazla");
    await expect(tracker.locator("[data-lead]")).toHaveText("yılda +%18");
    await expect(strip.locator("[data-physics-readout]")).toHaveCount(0);
    await expect(strip.locator("[data-active-curve='tracker']")).toHaveCount(1);
    await expect(strip.locator("[data-ghost-curve='fixed']")).toHaveCount(1);

    await strip.getByRole("button", { name: "Sabit, 30° güney" }).click();
    await expect(strip.locator("[data-active-curve='fixed']")).toHaveCount(1);
    await expect(strip.locator("[data-ghost-curve='tracker']")).toHaveCount(1);
    const noonFixed = await strip.locator(".figure").innerText();
    await strip.getByRole("slider").fill("510");
    await expect(strip.locator(".figure")).not.toHaveText(noonFixed);

    // Selecting a plant for sign-up, then switching the illustrative city in {place} ▾ keeps signup plant selection intact!
    const plant = plants.find((p) => p.province === "Konya")!;
    const finder = page.getByRole("combobox").first();
    await finder.fill(plant.eic);
    await page.getByRole("option").first().click();
    const signupLink = page
        .locator("[data-plant-selected]")
        .getByRole("link", { name: "Hesap açın" })
        .first();
    await expect(signupLink).toHaveAttribute(
        "href",
        signUpPath("tr", plant.eic),
    );

    const konyaPickerBtn = strip.getByRole("button", { name: "Konya" });
    await konyaPickerBtn.click();
    const dialog = page.getByRole("dialog", { name: "Örnek santralin ili" });
    await expect(dialog).toBeVisible();
    const searchInput = dialog.getByRole("searchbox", { name: "İl ara" });
    await expect(searchInput).toBeFocused();
    await searchInput.fill("zzzzz");
    await expect(dialog.getByText("Eşleşen il yok.")).toBeVisible();
    await searchInput.fill("van");
    await dialog.getByRole("button", { name: "Van", exact: true }).click();
    await expect(dialog).toHaveCount(0);
    await expect(strip.getByRole("button", { name: "Van" })).toBeVisible();
    // Chosen plant for registration remains completely untouched!
    await expect(signupLink).toHaveAttribute(
        "href",
        signUpPath("tr", plant.eic),
    );

    // Escape closes the picker and restores focus to the trigger button.
    const vanBtn = strip.getByRole("button", { name: "Van" });
    await vanBtn.click();
    await expect(dialog).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(dialog).toHaveCount(0);
    await expect(vanBtn).toBeFocused();

    // Midnight sun lights even the back-facing fixed array through diffuse irradiance.
    await page.setExtraHTTPHeaders({ "cf-ipcountry": "SJ" });
    await page.clock.setFixedTime(new Date("2026-06-20T22:30:00Z"));
    await page.goto("/");
    await expect(
        strip.getByRole("button", { name: "Longyearbyen" }),
    ).toBeVisible();
    await strip.getByRole("button", { name: "Fixed, 30° south" }).click();
    const diffuse = await strip.locator(".figure").innerText();
    expect(diffuse).toMatch(/^0\.[1-9]\d MWh$/);
    await expect(strip.getByText("00:00–01:00")).toBeVisible();
    await strip.getByRole("button", { name: "Tracker" }).click();
    await expect(strip.locator(".figure")).not.toHaveText(diffuse);
});

test("normal-motion dusk polarity crossing switches ink and veil on the exact same frame with >= 4.5:1 contrast including phone small print", async ({
    page,
}) => {
    await page.emulateMedia({ reducedMotion: "no-preference" });
    await page.clock.setFixedTime(new Date("2026-12-29T09:00:00Z"));
    for (const [path, viewport] of [
        ["/", { width: 390, height: 844 }],
        ["/tr/", { width: 390, height: 844 }],
        ["/tr/", { width: 1440, height: 900 }],
    ] as const) {
        await page.setViewportSize(viewport);
        await page.goto(path);
        await expect(page.locator('[data-page="home"]')).toHaveAttribute(
            "data-solar-ready",
            "",
        );
        const slider = page.getByRole("slider").first();
        await slider.fill("1076");
        await expect(page.locator('[data-page="home"]')).toHaveAttribute(
            "data-polarity",
            "dark",
        );

        const minAcrossFrames = await page.evaluate(async () => {
            const sliderEl = document.querySelector(
                'input[type="range"]',
            ) as HTMLInputElement;
            const canvas = document.querySelector(
                "canvas[data-solar-canvas]",
            ) as HTMLCanvasElement;
            const ctx = canvas.getContext("2d")!;
            const parseRgb = (css: string) =>
                css
                    .match(/[\d.]+/g)!
                    .slice(0, 3)
                    .map(Number) as [number, number, number];
            const lin = (v: number) => {
                const s = v / 255;
                return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
            };
            const lum = ([r, g, b]: [number, number, number]) =>
                0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
            const ratio = (
                a: [number, number, number],
                b: [number, number, number],
            ) => {
                const [hi, lo] = [lum(a), lum(b)].sort((x, y) => y - x);
                return (hi! + 0.05) / (lo! + 0.05);
            };
            const sampleFrameWorst = () => {
                const cRect = canvas.getBoundingClientRect();
                const els = [
                    document.querySelector("header a"),
                    document.querySelector("h1"),
                    ...Array.from(
                        document.querySelectorAll(
                            "[data-solar-lead] p, [data-solar-lead] small",
                        ),
                    ),
                ].filter(
                    (el): el is HTMLElement =>
                        Boolean(el) &&
                        el!.getBoundingClientRect().height > 0 &&
                        el!.getBoundingClientRect().bottom <= cRect.bottom,
                );
                let worst = Infinity;
                for (const el of els) {
                    const rect = el.getBoundingClientRect();
                    const fg = parseRgb(getComputedStyle(el).color);
                    const px = Math.min(
                        canvas.width - 1,
                        Math.max(
                            0,
                            Math.round(
                                ((rect.left + rect.width * 0.4 - cRect.left) /
                                    cRect.width) *
                                    canvas.width,
                            ),
                        ),
                    );
                    const py = Math.min(
                        canvas.height - 1,
                        Math.max(
                            0,
                            Math.round(
                                ((rect.top + rect.height * 0.5 - cRect.top) /
                                    cRect.height) *
                                    canvas.height,
                            ),
                        ),
                    );
                    const [r, g, b] = ctx.getImageData(px, py, 1, 1).data;
                    worst = Math.min(worst, ratio(fg, [r!, g!, b!]));
                }
                return worst;
            };

            const setSlider = (v: string) => {
                Object.getOwnPropertyDescriptor(
                    HTMLInputElement.prototype,
                    "value",
                )!.set!.call(sliderEl, v);
                sliderEl.dispatchEvent(new Event("input", { bubbles: true }));
            };

            let worst = sampleFrameWorst();
            setSlider("1074");
            for (let i = 0; i < 6; i++) {
                await new Promise((r) => requestAnimationFrame(r));
                worst = Math.min(worst, sampleFrameWorst());
            }
            setSlider("1076");
            for (let i = 0; i < 6; i++) {
                await new Promise((r) => requestAnimationFrame(r));
                worst = Math.min(worst, sampleFrameWorst());
            }
            return worst;
        });

        expect(
            minAcrossFrames,
            `${path} at ${viewport.width}px frame-by-frame dusk contrast`,
        ).toBeGreaterThanOrEqual(4.5);
    }
});

test("phone 320-390px evening preview and live night keep single-line MWh, non-overlapping controls, and sunset/dawn/midnight coherence", async ({
    page,
}) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.clock.setFixedTime(new Date("2026-12-29T18:30:00Z")); // 21:30 TRT

    for (const width of [320, 360, 390] as const) {
        await page.setViewportSize({ width, height: 844 });
        await page.goto("/tr/");
        const strip = page.locator("[data-solar-strip]");
        await expect(strip).toBeVisible();

        // Evening preview on phone: short clear-sky summary, single-line MWh, non-overlapping pill vs Sabit.
        await expect(
            strip.locator("[data-solar-summary] [data-narrow]"),
        ).toBeVisible();
        await expect(
            strip.locator("[data-solar-summary] [data-narrow]"),
        ).toHaveText("Yarın · örnek 10 MW");
        await expect(
            strip.locator("[data-solar-summary] [data-wide]"),
        ).toBeHidden();
        // The curve is tomorrow's, so its gates belong to the day after it.
        const bid = strip.getByText("12:30 ertesi gün teklifi");
        const plan = strip.getByText("15:30 ertesi gün KGÜP'ü");
        await expect(bid).toBeVisible();
        await expect(plan).toBeVisible();
        const [bidBox, planBox] = [
            await bid.boundingBox(),
            await plan.boundingBox(),
        ];
        expect(bidBox!.x + bidBox!.width).toBeLessThanOrEqual(planBox!.x);
        const previewLayout = await strip.evaluate((root) => {
            const fig = root.querySelector("strong .figure") as HTMLElement;
            const liveBtn = root.querySelector("[data-live]") as HTMLElement;
            const mount = root.querySelector(
                "[data-solar-mount]",
            ) as HTMLElement;
            return {
                figHeight: fig.getBoundingClientRect().height,
                liveOverflow: liveBtn.scrollWidth - liveBtn.clientWidth,
                gapToMount:
                    mount.getBoundingClientRect().left -
                    liveBtn.getBoundingClientRect().right,
                hasReadout:
                    root.querySelector("[data-physics-readout]") !== null,
            };
        });
        expect(
            previewLayout.figHeight,
            `${width}px preview MWh line`,
        ).toBeLessThan(26);
        expect(
            previewLayout.liveOverflow,
            `${width}px preview pill fit`,
        ).toBeLessThanOrEqual(1);
        expect(
            previewLayout.gapToMount,
            `${width}px preview gap to Sabit`,
        ).toBeGreaterThanOrEqual(2);
        expect(previewLayout.hasReadout, `${width}px no explanation line`).toBe(
            false,
        );

        // Switch to live night on phone: pill shows "Şimdi ☾" without running under Sabit.
        await strip.locator("[data-live]").click();
        const nightLayout = await strip.evaluate((root) => {
            const fig = root.querySelector("strong .figure") as HTMLElement;
            const liveBtn = root.querySelector("[data-live]") as HTMLElement;
            const mount = root.querySelector(
                "[data-solar-mount]",
            ) as HTMLElement;
            return {
                figHeight: fig.getBoundingClientRect().height,
                liveOverflow: liveBtn.scrollWidth - liveBtn.clientWidth,
                gapToMount:
                    mount.getBoundingClientRect().left -
                    liveBtn.getBoundingClientRect().right,
            };
        });
        expect(nightLayout.figHeight, `${width}px night MWh line`).toBeLessThan(
            26,
        );
        expect(
            nightLayout.liveOverflow,
            `${width}px live night pill fit`,
        ).toBeLessThanOrEqual(1);
        expect(
            nightLayout.gapToMount,
            `${width}px live night gap to Sabit`,
        ).toBeGreaterThanOrEqual(2);
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBe(width);
    }

    // Live sunset (17:38 TRT, altitude ~ -0.3° > -6°) and live dawn (08:06 TRT) stay on today's live scene, NOT tomorrow noon!
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.clock.setFixedTime(new Date("2026-12-29T14:38:00Z")); // 17:38 TRT
    await page.goto("/tr/");
    await expect(page.getByRole("slider").first()).toHaveValue("1058");
    await expect(page.locator("[data-solar-summary]")).toContainText(
        "29 Aralık · örnek 10 MW, açık hava",
    );

    await page.clock.setFixedTime(new Date("2026-12-29T05:06:00Z")); // 08:06 TRT
    await page.goto("/tr/");
    await expect(page.getByRole("slider").first()).toHaveValue("486");
    await expect(page.locator("[data-solar-summary]")).toContainText(
        "29 Aralık · örnek 10 MW, açık hava",
    );

    // Midnight rollover (29 Dec 23:59 -> 30 Dec 00:00) after scrubbing tomorrow keeps 30 Aralık (never "31 Aralık").
    await page.clock.setFixedTime(new Date("2026-12-29T20:59:00Z")); // 23:59 TRT
    await page.goto("/tr/");
    // The server renders its own day; scrub only after the page has taken over the browser's clock.
    await expect(page.locator("[data-solar-summary]")).toContainText(
        "30 Aralık · örnek 10 MW",
    );
    const slider = page.getByRole("slider").first();
    await slider.fill("840");
    await expect(page.locator("[data-solar-summary]")).toContainText(
        "30 Aralık · örnek 10 MW",
    );
    await page.clock.runFor(90_000); // crosses 00:00 TRT into 30 Dec
    await expect(page.locator("[data-solar-summary]")).toContainText(
        "30 Aralık · örnek 10 MW",
    );
    await expect(page.locator("[data-solar-summary]")).not.toContainText(
        "31 Aralık",
    );
});

test("manual city choice cancels delayed plant-province load, blocked province chunk offers visible retry without uncaught error, and top-scrolled picker flips downward", async ({
    page,
}) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (err) => pageErrors.push(err.message));

    await page.setViewportSize({ width: 1280, height: 800 });
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.clock.setFixedTime(new Date("2026-12-29T09:30:00Z"));

    // 1. Intercept only the provinces JSON chunk: fail first to test ChunkLoadError recovery, then delay to test race invalidation.
    let mode: "fail" | "delay" | "pass" = "fail";
    let releaseDelayed: (() => void) | null = null;
    await page.route("**/_next/static/chunks/*.js*", async (route) => {
        const res = await route.fetch();
        const body = await res.text();
        if (!body.includes("36.99") || !body.includes("35.33")) {
            await route.fulfill({ response: res, body });
            return;
        }
        if (mode === "fail") {
            await route.abort("failed");
            return;
        }
        if (mode === "delay") {
            await new Promise<void>((resolve) => {
                releaseDelayed = resolve;
            });
        }
        await route.fulfill({ response: res, body });
    });

    await page.goto("/tr/");
    const strip = page.locator("[data-solar-strip]");

    // Scroll so the city button sits near the top of the viewport (~90px) -> popover flips downward completely on screen!
    await page.evaluate(() => {
        const btn = document.querySelector("[data-place]")!;
        const top = btn.getBoundingClientRect().top + window.scrollY - 90;
        window.scrollTo(0, Math.max(0, top));
    });
    await strip.locator("[data-place]").click();
    const dialog = page.getByRole("dialog", { name: "Örnek santralin ili" });
    await expect(dialog).toBeVisible();
    const popRect = await dialog.evaluate((el) => {
        const r = el.getBoundingClientRect();
        return { top: r.top, bottom: r.bottom, vh: window.innerHeight };
    });
    expect(popRect.top).toBeGreaterThanOrEqual(8);
    expect(popRect.bottom).toBeLessThanOrEqual(popRect.vh - 8);

    // Quick hubs remain usable while province chunk failed, and visible "Tekrar dene" is shown with zero uncaught pageerror.
    await expect(dialog.getByText("İl listesi yüklenemedi.")).toBeVisible();
    const retryBtn = dialog.getByRole("button", { name: "Tekrar dene" });
    await expect(retryBtn).toBeVisible();
    await dialog
        .locator("[data-hubs]")
        .getByRole("button", { name: "Antalya" })
        .click();
    await expect(strip.getByRole("button", { name: "Antalya" })).toBeVisible();
    expect(pageErrors).toEqual([]);

    // 2. Race check: delay province chunk, pick a non-quick-hub plant (e.g. Karaman/Bitlis), manually pick İzmir before chunk arrives -> stays İzmir!
    const nonHubPlant = plants.find(
        (p) =>
            ![
                "Konya",
                "Şanlıurfa",
                "Kayseri",
                "Antalya",
                "İzmir",
                "Ankara",
                "İstanbul",
                "Van",
            ].includes(p.province),
    )!;
    mode = "delay";
    await page.evaluate(() => window.scrollTo(0, 0));
    const finder = page.getByRole("combobox").first();
    await finder.fill(nonHubPlant.eic);
    await page.getByRole("option").first().click();

    await strip.locator("[data-place]").click();
    await dialog
        .locator("[data-hubs]")
        .getByRole("button", { name: "İzmir" })
        .click();
    await expect(strip.getByRole("button", { name: "İzmir" })).toBeVisible();

    mode = "pass";
    (releaseDelayed as (() => void) | null)?.();
    await page.waitForTimeout(100);
    await expect(strip.getByRole("button", { name: "İzmir" })).toBeVisible();

    // 3. Re-opening CityPicker now loads all 81 provinces cleanly.
    await strip.locator("[data-place]").click();
    await dialog.getByRole("searchbox", { name: "İl ara" }).fill("bitlis");
    await expect(
        dialog.getByRole("button", { name: "Bitlis", exact: true }),
    ).toBeVisible();
    expect(pageErrors).toEqual([]);
});

test("all home range controls and the city search identify their fields", async ({
    page,
}) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto("/tr/");
    for (const name of ["Örnek santralin yerel saati", "Karşılaştırma saati"]) {
        const field = page.getByRole("slider", { name });
        await expect(field).toHaveAttribute("name", /.+/);
        await expect(field).toHaveAttribute("id", /.+/);
    }
    expect(
        await page
            .locator('input[type="range"]')
            .evaluateAll((fields) =>
                fields.every((field) => field.id && field.getAttribute("name")),
            ),
    ).toBe(true);
    await page.locator("[data-place]").click();
    await expect(
        page.getByRole("searchbox", { name: "İl ara" }),
    ).toHaveAttribute("name", /.+/);
});

test("16:55 keeps tracker hourly output ahead of fixed without an explanation line", async ({
    page,
}) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.clock.setFixedTime(new Date("2026-12-30T13:55:00Z"));
    await page.goto("/tr/");
    const strip = page.locator("[data-solar-strip]");
    await expect(strip.getByRole("slider")).toHaveValue("1015");
    await expect(strip.locator("[data-physics-readout]")).toHaveCount(0);
    const figure = strip.locator(".figure");
    await strip.getByRole("button", { name: "Takip sistemi" }).click();
    const tracking = await figure.innerText();
    await strip.getByRole("button", { name: /Sabit/ }).click();
    const fixed = await figure.innerText();
    const value = (label: string) => parseFloat(label.replace(",", "."));
    expect(value(tracking)).toBeGreaterThan(value(fixed));
});

for (const tr of [true, false]) {
    test(`scrubbing tomorrow keeps the exact time visible on phones in ${tr ? "Turkish" : "English"}`, async ({
        page,
    }) => {
        await page.emulateMedia({ reducedMotion: "reduce" });
        await page.setExtraHTTPHeaders({
            "cf-ipcountry": "TR",
            "cf-ipcity": "Konya",
        });
        await page.clock.setFixedTime(new Date("2026-12-29T18:30:00Z"));
        await page.goto(tr ? "/tr/" : "/");
        const strip = page.locator("[data-solar-strip]");
        const slider = strip.getByRole("slider");
        await expect(slider).toHaveValue("720");
        const summary = strip.locator("[data-solar-summary] [data-narrow]");
        for (const width of [390, 320]) {
            await page.setViewportSize({ width, height: 844 });
            await expect(summary).toBeVisible();
            for (const hour of [12, 15]) {
                await slider.fill(String(hour * 60 + 30));
                await expect(summary).toHaveText(
                    `${tr ? "Yarın örnek" : "Tomorrow example"} · ${hour}:30`,
                );
            }
        }
    });

    test(`tomorrow at 07:30 shows a single-line total and tracker yearly lead in ${tr ? "Turkish" : "English"}`, async ({
        page,
    }) => {
        await page.emulateMedia({ reducedMotion: "reduce" });
        await page.setExtraHTTPHeaders({
            "cf-ipcountry": "TR",
            "cf-ipcity": "Konya",
        });
        await page.clock.setFixedTime(new Date("2026-12-29T18:30:00Z"));
        await page.goto(tr ? "/tr/" : "/");
        const strip = page.locator("[data-solar-strip]");
        const slider = strip.getByRole("slider");
        await expect(slider).toHaveValue("720");
        await expect(strip.locator("[data-physics-readout]")).toHaveCount(0);
        await expect(strip.locator("[data-lead]")).toHaveText(
            tr ? "yılda +%17" : "+17% a year",
        );
        await slider.fill("450");
        await strip
            .getByRole("button", { name: tr ? /Sabit/ : /Fixed/ })
            .click();
        await page.evaluate(() => document.fonts.ready);
        for (const [width, height] of [
            [320, 700],
            [390, 844],
        ] as const) {
            await page.setViewportSize({ width, height });
            const summary = strip.locator("[data-solar-summary]");
            const total = strip.locator(".figure");
            await expect(summary).toHaveText(
                tr ? /Örnek · 07:30/ : /Example · 07:30/,
            );
            await expect(total).toHaveText(
                tr ? "Yarın toplam 37,3 MWh" : "Tomorrow total 37.3 MWh",
            );
            for (const part of [summary, total]) {
                expect(
                    await part.evaluate((el) => {
                        const range = document.createRange();
                        range.selectNodeContents(el);
                        const rect = range.getBoundingClientRect();
                        return (
                            rect.height < 26 &&
                            rect.left >= 0 &&
                            rect.right <= innerWidth
                        );
                    }),
                ).toBe(true);
            }
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBe(width);
        }
    });
}

test("the city picker works without the Popover API", async ({ page }) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.addInitScript(() => {
        Reflect.deleteProperty(HTMLElement.prototype, "showPopover");
    });
    await page.goto("/tr/");
    const place = page.locator("[data-place]");
    await place.click();
    const dialog = page.getByRole("dialog", { name: "Örnek santralin ili" });
    await dialog.getByRole("button", { name: "Kapat" }).click();
    await expect(place).toBeFocused();
    await place.click();
    await dialog.getByRole("searchbox", { name: "İl ara" }).fill("Ankara");
    await dialog.getByRole("button", { name: "Ankara" }).click();
    await expect(place).toContainText("Ankara");
});

test("a failed city picker download leaves the dial usable and can be retried", async ({
    page,
}) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto("/tr/");
    const place = page.locator("[data-place]");
    await expect(page.locator('[data-page="home"]')).toHaveAttribute(
        "data-solar-ready",
        "",
    );
    const chunks = "**/_next/static/chunks/*.js*";
    await page.route(chunks, (route) => route.abort());
    await place.click();
    await expect(place).toContainText("Tekrar dene");
    await page.unroute(chunks);
    await page.getByRole("button", { name: /Sabit/ }).click();
    await place.click();
    await expect(page.getByRole("searchbox", { name: "İl ara" })).toBeFocused();
});

test("the first sunrise sweeps from morning to the visitor's afternoon in tracker mode", async ({
    page,
}) => {
    await page.addInitScript(() => {
        new MutationObserver(([change], observer) => {
            const root = change!.target as HTMLElement;
            root.dataset.firstSky = root.dataset.sky;
            observer.disconnect();
        }).observe(document, { subtree: true, attributeFilter: ["data-sky"] });
    });
    await page.clock.pauseAt(new Date("2026-12-30T12:55:00Z"));
    await page.setExtraHTTPHeaders({
        "cf-ipcountry": "TR",
        "cf-ipcity": "Yozgat",
    });
    await page.goto("/tr/");
    const slider = page.getByRole("slider", {
        name: "Örnek santralin yerel saati",
    });
    await expect
        .poll(() => page.evaluate(() => sessionStorage.getItem("sunrise")))
        .toBe("1");
    await page.clock.runFor(16);
    await expect(page.locator('[data-page="home"]')).toHaveAttribute(
        "data-first-sky",
        "low",
    );
    await page.clock.runFor(244);
    await expect(page.locator("[data-active-curve]")).toHaveAttribute(
        "data-active-curve",
        "tracker",
    );
    const morning = Number(await slider.inputValue());
    expect(morning).toBeGreaterThan(480);
    expect(morning).toBeLessThan(720);
    await page.clock.runFor(1500);
    await expect(slider).toHaveValue("955");
});

test("cancelling before the first sunrise frame still paints the live sky", async ({
    page,
}) => {
    await page.clock.pauseAt(new Date("2026-12-30T09:00:00Z"));
    await page.goto("/tr/");
    await expect
        .poll(() => page.evaluate(() => sessionStorage.getItem("sunrise")))
        .toBe("1");
    await page.keyboard.press("Shift");
    await page.clock.runFor(32);
    await expect(page.locator('[data-page="home"]')).toHaveAttribute(
        "data-sky",
        "day",
    );
});

test("the clock stays live before sunrise without sweeping backwards", async ({
    page,
}) => {
    await page.clock.pauseAt(new Date("2026-12-30T04:35:00Z"));
    await page.setExtraHTTPHeaders({
        "cf-ipcountry": "TR",
        "cf-ipcity": "Yozgat",
    });
    await page.goto("/tr/");
    const slider = page.getByRole("slider", {
        name: "Örnek santralin yerel saati",
    });
    await expect(slider).toHaveValue("455");
    await page.clock.runFor(128);
    expect(await slider.inputValue()).toBe("455");
});

test("hero strip omits the explanation line and shows the tracker yearly lead across viewports, languages and polarities", async ({
    page,
}) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.setExtraHTTPHeaders({
        "cf-ipcountry": "TR",
        "cf-ipcity": "Yozgat",
    });

    const contrastRatio = (
        fg: [number, number, number],
        bg: [number, number, number],
    ) => {
        const lin = (c: number) => {
            const s = c / 255;
            return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
        };
        const lum = ([r, g, b]: [number, number, number]) =>
            0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);
        const [hi, lo] = [lum(fg), lum(bg)].sort((a, b) => b - a);
        return (hi! + 0.05) / (lo! + 0.05);
    };

    const readStripMetrics = (strip: ReturnType<typeof page.locator>) =>
        strip.evaluate((root) => {
            const parseRgb = (css: string): [number, number, number] => {
                const m = css.match(/\d+/g)!.map(Number);
                return [m[0]!, m[1]!, m[2]!];
            };
            const firstLineRect = (btn: HTMLButtonElement) => {
                const nameEl =
                    btn.querySelector("[data-name]") ??
                    [...btn.children].find((c) => {
                        const s = getComputedStyle(c);
                        return (
                            s.display !== "none" &&
                            s.position !== "absolute" &&
                            !c.hasAttribute("data-lead")
                        );
                    })!;
                const range = document.createRange();
                range.selectNodeContents(nameEl);
                const r = range.getBoundingClientRect();
                return { top: r.top, bottom: r.bottom };
            };
            const buttons = root.querySelectorAll<HTMLButtonElement>(
                "[data-solar-mount] button",
            );
            const [tBtn, fBtn] = [buttons[0]!, buttons[1]!];
            const leadEl = tBtn.querySelector("[data-lead]") as HTMLElement;
            const fig = root.querySelector("strong .figure") as HTMLElement;
            const liveBtn = root.querySelector("[data-live]") as HTMLElement;
            const tBox = tBtn.getBoundingClientRect();
            const fBox = fBtn.getBoundingClientRect();
            const figRange = document.createRange();
            figRange.selectNodeContents(fig);
            return {
                scrollWidth: document.documentElement.scrollWidth,
                tBox: { top: tBox.top, height: tBox.height, left: tBox.left },
                fBox: { top: fBox.top, height: fBox.height },
                tLine: firstLineRect(tBtn),
                fLine: firstLineRect(fBtn),
                btnFontSize: parseFloat(getComputedStyle(tBtn).fontSize),
                leadFontSize: parseFloat(getComputedStyle(leadEl).fontSize),
                figLines: figRange.getClientRects().length,
                gapToMount: tBox.left - liveBtn.getBoundingClientRect().right,
                tBg: parseRgb(getComputedStyle(tBtn).backgroundColor),
                stripBg: parseRgb(getComputedStyle(root).backgroundColor),
                leadColor: parseRgb(getComputedStyle(leadEl).color),
            };
        });

    for (const [path, expectedName, leadText, clearSky, fixedName] of [
        [
            "/tr/",
            "Takip sistemi, yılda %16 fazla",
            "yılda +%16",
            "açık hava",
            /^Sabit/,
        ],
        ["/", "Tracker, 16% more a year", "+16% a year", "clear sky", /^Fixed/],
    ] as const) {
        await page.clock.setFixedTime(new Date("2026-12-29T18:30:00Z"));
        for (const [width, height] of [
            [1440, 900],
            [768, 900],
            [390, 844],
            [320, 700],
        ] as const) {
            await page.setViewportSize({ width, height });
            await page.goto(path);
            await expect(page.locator('[data-page="home"]')).toHaveAttribute(
                "data-solar-ready",
                "",
            );
            await page.evaluate(() => document.fonts.ready);

            const strip = page.locator("[data-solar-strip]");
            await expect(strip.locator("[data-physics-readout]")).toHaveCount(
                0,
            );
            await expect(
                strip.locator(
                    width <= 740
                        ? "[data-solar-summary] [data-narrow]"
                        : "[data-solar-summary] [data-wide]",
                ),
            ).toContainText(
                width <= 740
                    ? path === "/tr/"
                        ? "örnek"
                        : "example"
                    : clearSky,
            );

            const trackerBtn = strip
                .locator("[data-solar-mount] button")
                .first();
            const fixedBtn = strip.locator("[data-solar-mount] button").nth(1);
            await expect(trackerBtn).toHaveAccessibleName(expectedName);

            const lead = trackerBtn.locator("[data-lead]");
            await expect(lead).toBeVisible();
            await expect(lead).toHaveText(leadText);

            const metrics = await readStripMetrics(strip);
            expect(metrics.scrollWidth, `${path} ${width}px overflow`).toBe(
                width,
            );
            expect(
                metrics.leadFontSize,
                `${path} ${width}px lead >= 12px`,
            ).toBeGreaterThanOrEqual(12);
            expect(
                metrics.leadFontSize,
                `${path} ${width}px lead smaller than button name`,
            ).toBeLessThan(metrics.btnFontSize);
            expect(
                Math.abs(metrics.tBox.height - metrics.fBox.height),
                `${path} ${width}px same button height`,
            ).toBeLessThanOrEqual(0.5);
            expect(
                Math.abs(metrics.tBox.top - metrics.fBox.top),
                `${path} ${width}px aligned button row`,
            ).toBeLessThanOrEqual(0.5);
            expect(
                Math.abs(metrics.tLine.bottom - metrics.fLine.bottom),
                `${path} ${width}px shared first-line baseline`,
            ).toBeLessThanOrEqual(0.5);
            expect(metrics.figLines, `${path} ${width}px single-line MWh`).toBe(
                1,
            );
            expect(
                metrics.gapToMount,
                `${path} ${width}px no overlap`,
            ).toBeGreaterThanOrEqual(2);
            expect(
                contrastRatio(metrics.leadColor, metrics.tBg),
                `${path} ${width}px pressed lead contrast`,
            ).toBeGreaterThanOrEqual(4.5);

            // Switch to fixed mount: zero layout jump and >= 4.5:1 unselected lead contrast.
            await fixedBtn.click();
            await expect(fixedBtn).toHaveAttribute("aria-pressed", "true");
            await expect(
                strip.getByRole("button", { name: fixedName }),
            ).toHaveAttribute("aria-pressed", "true");
            const afterToggle = await readStripMetrics(strip);
            expect(
                Math.abs(afterToggle.tBox.height - metrics.tBox.height),
                `${path} ${width}px no height jump`,
            ).toBeLessThanOrEqual(0.5);
            expect(
                Math.abs(afterToggle.tBox.top - metrics.tBox.top),
                `${path} ${width}px no vertical jump`,
            ).toBeLessThanOrEqual(0.5);
            expect(
                Math.abs(afterToggle.tBox.left - metrics.tBox.left),
                `${path} ${width}px no horizontal jump`,
            ).toBeLessThanOrEqual(0.5);
            expect(
                contrastRatio(afterToggle.leadColor, afterToggle.stripBg),
                `${path} ${width}px unselected lead contrast`,
            ).toBeGreaterThanOrEqual(4.5);

            // Switch to live night (dark polarity): still no explanation line, contrast >= 4.5:1.
            if (width === 1440 || width === 390) {
                await strip.locator("[data-live]").click();
                await expect(
                    page.locator('[data-page="home"]'),
                ).toHaveAttribute("data-polarity", "dark");
                await expect(
                    strip.locator("[data-physics-readout]"),
                ).toHaveCount(0);
                const dark = await readStripMetrics(strip);
                expect(
                    contrastRatio(dark.leadColor, dark.stripBg),
                    `${path} ${width}px dark polarity lead contrast`,
                ).toBeGreaterThanOrEqual(4.5);
            }
        }
    }

    // Polar night and polar day (Longyearbyen): no explanation line and yearly lead remains visible.
    await page.setExtraHTTPHeaders({ "cf-ipcountry": "SJ" });
    await page.setViewportSize({ width: 1440, height: 900 });
    for (const iso of ["2026-12-21T12:00:00Z", "2026-06-21T00:30:00Z"]) {
        await page.clock.setFixedTime(new Date(iso));
        await page.goto("/");
        await expect(page.locator('[data-page="home"]')).toHaveAttribute(
            "data-solar-ready",
            "",
        );
        const strip = page.locator("[data-solar-strip]");
        await expect(strip.locator("[data-physics-readout]")).toHaveCount(0);
        await expect(strip.locator("[data-lead]")).toHaveText("+39% a year");
    }
});

test("320px phone keeps province retry visible without overlapping mount buttons in preview and live night", async ({
    page,
}) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.setExtraHTTPHeaders({
        "cf-ipcountry": "TR",
        "cf-ipcity": "Kahramanmaras",
    });
    await page.clock.setFixedTime(new Date("2026-12-29T18:30:00Z"));
    await page.setViewportSize({ width: 320, height: 700 });

    await page.route("**/_next/static/chunks/*.js*", async (route) => {
        const res = await route.fetch();
        const body = await res.text();
        if (body.includes("36.99") && body.includes("35.33")) {
            await route.abort("failed");
            return;
        }
        await route.fulfill({ response: res, body });
    });

    await page.goto("/tr/");
    await expect(page.locator('[data-page="home"]')).toHaveAttribute(
        "data-solar-ready",
        "",
    );
    await page.evaluate(() => document.fonts.ready);

    const nonHubPlant = plants.find(
        (p) =>
            ![
                "Konya",
                "Şanlıurfa",
                "Kayseri",
                "Antalya",
                "İzmir",
                "Ankara",
                "İstanbul",
                "Van",
            ].includes(p.province),
    )!;
    const finder = page.getByRole("combobox").first();
    await finder.fill(nonHubPlant.eic);
    await page.getByRole("option").first().click();

    const strip = page.locator("[data-solar-strip]");
    const retryBtn = strip.locator("[data-retry-place]");
    await expect(retryBtn).toBeVisible();
    // Repeated failure keeps the retry control visible.
    await retryBtn.click();
    await expect(retryBtn).toBeVisible();

    const checkNoOverlap = async (label: string) => {
        const layout = await strip.evaluate((root) => {
            const mount = root
                .querySelector("[data-solar-mount]")!
                .getBoundingClientRect();
            const axis = root
                .querySelector("input[type='range']")!
                .parentElement!.getBoundingClientRect();
            const controls = [
                ...root.querySelectorAll<HTMLElement>(
                    "[data-place], [data-retry-place], [data-live]",
                ),
            ].map((el) => el.getBoundingClientRect());
            const overlaps = (a: DOMRect, b: DOMRect) =>
                a.left < b.right - 0.5 &&
                a.right > b.left + 0.5 &&
                a.top < b.bottom - 0.5 &&
                a.bottom > b.top + 0.5;
            return {
                scrollWidth: document.documentElement.scrollWidth,
                mountOverlap: controls.some((r) => overlaps(r, mount)),
                axisOverlap: controls.some((r) => overlaps(r, axis)),
            };
        });
        expect(layout.scrollWidth, `${label} overflow`).toBe(320);
        expect(layout.mountOverlap, `${label} mount overlap`).toBe(false);
        expect(layout.axisOverlap, `${label} axis overlap`).toBe(false);
    };

    await checkNoOverlap("320px retry preview");
    await strip.locator("[data-live]").click();
    await expect(page.locator('[data-page="home"]')).toHaveAttribute(
        "data-polarity",
        "dark",
    );
    await checkNoOverlap("320px retry live night");
});

test("1240px evening preview keeps all four timeline labels separated with shared mount baseline and single-line MWh", async ({
    page,
}) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.setExtraHTTPHeaders({
        "cf-ipcountry": "TR",
        "cf-ipcity": "Kahramanmaras",
    });
    await page.clock.setFixedTime(new Date("2026-12-29T18:30:00Z"));
    await page.setViewportSize({ width: 1240, height: 900 });
    await page.goto("/tr/");
    await expect(page.locator('[data-page="home"]')).toHaveAttribute(
        "data-solar-ready",
        "",
    );
    await page.evaluate(() => document.fonts.ready);

    const strip = page.locator("[data-solar-strip]");
    const metrics = await strip.evaluate((root) => {
        const axis = root.querySelector("input[type='range']")!.parentElement!;
        const sunLabels = [...axis.children[0]!.children].map((el) => ({
            text: el.textContent?.trim() ?? "",
            rect: el.getBoundingClientRect(),
        }));
        const markLabels = [...axis.children[1]!.children].map((el) => ({
            text: el.textContent?.trim() ?? "",
            rect: el.getBoundingClientRect(),
        }));
        const all = [...sunLabels, ...markLabels];
        const overlaps: string[] = [];
        for (let i = 0; i < all.length; i++) {
            for (let j = i + 1; j < all.length; j++) {
                const a = all[i]!.rect;
                const b = all[j]!.rect;
                const hit =
                    a.left < b.right + 4 &&
                    a.right + 4 > b.left &&
                    a.top < b.bottom + 1 &&
                    a.bottom + 1 > b.top;
                if (hit) overlaps.push(`${all[i]!.text} <-> ${all[j]!.text}`);
            }
        }
        const buttons = root.querySelectorAll<HTMLButtonElement>(
            "[data-solar-mount] button",
        );
        const [tBtn, fBtn] = [buttons[0]!, buttons[1]!];
        const lineBottom = (btn: HTMLButtonElement) => {
            const range = document.createRange();
            range.selectNodeContents(btn.querySelector("[data-name]")!);
            return range.getBoundingClientRect().bottom;
        };
        const figRange = document.createRange();
        figRange.selectNodeContents(root.querySelector("strong .figure")!);
        return {
            labelCount: all.length,
            overlaps,
            heightDiff: Math.abs(
                tBtn.getBoundingClientRect().height -
                    fBtn.getBoundingClientRect().height,
            ),
            baselineDiff: Math.abs(lineBottom(tBtn) - lineBottom(fBtn)),
            figLines: figRange.getClientRects().length,
        };
    });

    expect(metrics.labelCount).toBe(4);
    expect(
        metrics.overlaps,
        "1240px staggered labels must not overlap",
    ).toEqual([]);
    expect(metrics.heightDiff, "1240px same button height").toBeLessThanOrEqual(
        0.5,
    );
    expect(
        metrics.baselineDiff,
        "1240px shared mount baseline",
    ).toBeLessThanOrEqual(0.5);
    expect(metrics.figLines, "1240px single-line MWh").toBe(1);
});

test("home page keeps bar/legend color parity, requirements heading gap, compact plans, and signed-out account CTAs", async ({
    page,
}) => {
    for (const [path, lang, ctaLabel] of [
        ["/tr/", "tr", "Hesap açın"],
        ["/", "en", "Create an account"],
    ] as const) {
        for (const viewport of [
            { width: 1440, height: 900 },
            { width: 390, height: 844 },
        ]) {
            await page.setViewportSize(viewport);
            await page.emulateMedia({ reducedMotion: "reduce" });
            await page.goto(path);
            await page.evaluate(() => document.fonts.ready);

            // Capture initial scrollHeight at scrollY === 0 before any scroll reveals off-screen sections.
            const initial = await page.evaluate(() => ({
                scrollY: window.scrollY,
                height: document.documentElement.scrollHeight,
            }));
            expect(initial.scrollY).toBe(0);

            // Header account CTA without a selected plant opens sign-up cleanly.
            const headerCta = page
                .locator("header")
                .getByRole("link", { name: ctaLabel, exact: true });
            await expect(headerCta).toHaveAttribute("href", signUpPath(lang));

            // KGÜP card bar and legend colors match by series (.shown and .other).
            const colors = await page.evaluate(() => {
                const legendShown = document.querySelector(
                    ".solar-fragment .chart-legend .shown",
                );
                const barShown = document.querySelector(
                    ".solar-fragment .chart-column > .shown",
                );
                const legendOther = document.querySelector(
                    ".solar-fragment .chart-legend .other",
                );
                const barOther = document.querySelector(
                    ".solar-fragment .chart-column > .other",
                );
                return {
                    legendShown: legendShown
                        ? getComputedStyle(legendShown).backgroundColor
                        : null,
                    barShown: barShown
                        ? getComputedStyle(barShown).backgroundColor
                        : null,
                    legendOther: legendOther
                        ? getComputedStyle(legendOther).backgroundColor
                        : null,
                    barOther: barOther
                        ? getComputedStyle(barOther).backgroundColor
                        : null,
                };
            });
            expect(colors.legendShown).toBeTruthy();
            expect(colors.legendShown).toBe(colors.barShown);
            expect(colors.legendOther).toBeTruthy();
            expect(colors.legendOther).toBe(colors.barOther);
            expect(colors.legendShown).not.toBe(colors.legendOther);

            // Requirements heading clears ruled cards even when wrapped.
            const reqGap = await page.evaluate(() => {
                const firstCard = document.querySelector(
                    "section h2 ~ div article",
                );
                const heading = firstCard
                    ?.closest("section")
                    ?.querySelector("h2");
                if (!firstCard || !heading) return -1;
                return (
                    firstCard.getBoundingClientRect().top -
                    heading.getBoundingClientRect().bottom
                );
            });
            expect(
                reqGap,
                `${path} @${viewport.width} requirements heading gap`,
            ).toBeGreaterThanOrEqual(16);

            // Plans section is compact (well under half the 702-767px panorama baseline)
            // and mentions "planlıyoruz" at most once in Turkish.
            const plansSection = page.locator("[data-home-plans]");
            await plansSection.scrollIntoViewIfNeeded();
            const plansBox = (await plansSection.boundingBox())!;
            expect(
                plansBox.height,
                `${path} @${viewport.width} plans height`,
            ).toBeLessThanOrEqual(
                viewport.width === 1440 ? 351 : lang === "tr" ? 383 : 371,
            );
            await expect(plansSection.locator("li")).toHaveCount(4);
            if (lang === "tr") {
                const plansText = await plansSection.innerText();
                expect(
                    (plansText.match(/planlıyoruz/gi) ?? []).length,
                ).toBeLessThanOrEqual(1);
            }

            // Scroll all the way down to settle every section and confirm scrollHeight stays within 10% (and <=2px) of pre-scroll height.
            await page.evaluate(async () => {
                const step = Math.max(
                    200,
                    Math.floor(window.innerHeight * 0.7),
                );
                for (
                    let y = 0;
                    y <= document.documentElement.scrollHeight;
                    y += step
                ) {
                    window.scrollTo(0, y);
                    await new Promise((r) => requestAnimationFrame(r));
                }
                window.scrollTo(0, document.documentElement.scrollHeight);
                await new Promise((r) => requestAnimationFrame(r));
            });
            const heightAfter = await page.evaluate(
                () => document.documentElement.scrollHeight,
            );
            const heightDelta = Math.abs(initial.height - heightAfter);
            expect(
                heightDelta,
                `${path} @${viewport.width} pre-scroll ${initial.height} vs settled ${heightAfter}`,
            ).toBeLessThanOrEqual(heightAfter * 0.1);
            expect(heightDelta).toBeLessThanOrEqual(2);
        }
    }
});

test("both finders show permanent unlicensed signup link without popup or selected-panel overlap", async ({
    page,
}) => {
    for (const [path, lang, placeholder, linkName] of [
        [
            "/tr/",
            "tr",
            "Lisanslı santral adı veya EIC kodu",
            "Lisanssız veya listede yok mu? Hesap açın",
        ],
        [
            "/",
            "en",
            "Licensed plant name or EIC code",
            "Unlicensed or not listed? Create an account",
        ],
    ] as const) {
        await page.setViewportSize({ width: 390, height: 844 });
        await page.emulateMedia({ reducedMotion: "reduce" });
        await page.goto(path);
        const inputs = page.getByRole("combobox");
        await expect(inputs).toHaveCount(2);
        for (const index of [0, 1]) {
            await expect(inputs.nth(index)).toHaveAttribute(
                "placeholder",
                placeholder,
            );
        }
        const links = page.getByRole("link", { name: linkName, exact: true });
        await expect(links).toHaveCount(2);
        for (const index of [0, 1]) {
            const link = links.nth(index);
            await expect(link).toBeVisible();
            await expect(link).toHaveAttribute("href", signUpPath(lang));
        }
        // Open popup on hero finder: permanent link remains visible and hit-testable (not covered).
        await inputs.first().fill("konya");
        await expect(page.getByRole("option").first()).toBeVisible();
        const heroLink = links.first();
        await expect(heroLink).toBeVisible();
        const hitOpen = await heroLink.evaluate((el) => {
            const r = el.getBoundingClientRect();
            const top = document.elementFromPoint(
                r.left + r.width / 2,
                r.top + r.height / 2,
            );
            return top === el || el.contains(top);
        });
        expect(hitOpen, `${path} hero link uncovered when popup open`).toBe(
            true,
        );
        // Select a plant: permanent link remains visible and uncovered by [data-plant-selected].
        await page.getByRole("option").first().click();
        await expect(
            page.locator("[data-plant-selected]").first(),
        ).toBeVisible();
        const hitSelected = await heroLink.evaluate((el) => {
            const r = el.getBoundingClientRect();
            const top = document.elementFromPoint(
                r.left + r.width / 2,
                r.top + r.height / 2,
            );
            return top === el || el.contains(top);
        });
        expect(
            hitSelected,
            `${path} hero link uncovered when plant selected`,
        ).toBe(true);

        // Hero intro, dashed curve label switching, and delivery table
        await expect(page.locator("main h1 + p")).toHaveText(
            lang === "tr"
                ? "Teklif ve KGÜP için saatlik tahmin. Gün boyu yenilenir."
                : "Hourly forecasts for your bid and KGÜP (production plan). Updated throughout the day.",
        );
        const strip = page.locator("[data-solar-strip]");
        await expect(strip.locator('[data-ghost-label="fixed"]')).toBeVisible();
        await strip
            .getByRole("button", { name: lang === "tr" ? /Sabit/ : /Fixed/ })
            .click();
        await expect(
            strip.locator('[data-ghost-label="tracker"]'),
        ).toBeVisible();
        await expect(
            page.locator("main table").last().locator("tr"),
        ).toHaveCount(4);
    }
});

test("clicking the permanent unlicensed signup link clears any previously chosen licensed EIC from sessionStorage", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/tr/");
    const input = page.getByRole("combobox").first();
    await input.fill("konya");
    await page.getByRole("option").first().click();
    const selectedLink = page
        .locator("[data-plant-selected]")
        .first()
        .getByRole("link");
    await expect(selectedLink).toBeVisible();
    // Simulate having followed the licensed plant signup link in this tab (storing chosenPlant in sessionStorage)
    await page.route("**/app/**", (route) =>
        route.fulfill({
            status: 200,
            contentType: "text/html",
            body: "<!doctype html><main>stub</main>",
        }),
    );
    await selectedLink.click();
    await page.waitForURL(/\/app\/\?signup=1/);
    const storedBefore = await page.evaluate(() =>
        window.sessionStorage.getItem("pyracast.chosenPlant"),
    );
    expect(storedBefore).toBeTruthy();

    // Return to home in same tab and click the permanent unlicensed link -> must clear stored EIC
    await page.goto("/tr/");
    await page
        .getByRole("link", {
            name: "Lisanssız veya listede yok mu? Hesap açın",
            exact: true,
        })
        .first()
        .click();
    await page.waitForURL(/\/app\/\?signup=1&language=tr$/);
    const storedAfter = await page.evaluate(() => ({
        eic: window.sessionStorage.getItem("pyracast.chosenPlant"),
        name: window.sessionStorage.getItem("pyracast.chosenPlantName"),
    }));
    expect(storedAfter).toEqual({ eic: null, name: null });
});

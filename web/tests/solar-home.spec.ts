import { test, expect } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import {
    solarDay,
    localTime,
    sunAt,
    exampleMW,
} from "../src/features/public-site/solar";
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
        .getByRole("link", { name: "Geçmiş günlerimi göster" })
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
        page.getByRole("link", { name: "Not listed? Create an account" }),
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
    for (const night of [false, true]) {
        if (night) await axis.press("End");
        await expect(page.locator("canvas[data-night]")).toHaveAttribute(
            "data-night",
            String(night),
        );
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBe(390);
        expect(await accessibilityViolations(page)).toEqual([]);
    }
    const tomorrow = solarDay(konya, "2026-12-27").hours.reduce(
        (sum, hour) => sum + hour.fixed,
        0,
    );
    const total =
        "Yarın " +
        tomorrow.toLocaleString("tr", { maximumFractionDigits: 1 }) +
        " MWh";
    await expect(axis).toHaveAttribute("aria-valuetext", "23:59, " + total);
    await expect(page.getByText(total, { exact: true })).toBeVisible();
    await axis.press("Home");
    await expect(axis).toHaveAttribute("aria-valuetext", /^00:00, Bugün /);
    await page.getByRole("button", { name: "Şimdi" }).click();
    await axis.press("ArrowRight");
    await expect(axis).toHaveValue("766");
    await page.getByRole("button", { name: "Takipçi" }).click();
    await expect(page.getByRole("button", { name: "Takipçi" })).toHaveAttribute(
        "aria-pressed",
        "true",
    );
    await page.getByRole("button", { name: "Arızalı gün" }).click();
    await expect(page.locator("dd").first()).toHaveText("0,0 MWh");
    await page.getByRole("button", { name: "Açık gün" }).click();
    await page
        .getByRole("slider", { name: "Karşılaştırma saati" })
        .press("ArrowRight");
    await expect(page.locator("dd").first()).toHaveText("7,0 MWh");
});

test("the opening runs once and uses the selected country's clock", async ({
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
    await expect(axis).toHaveValue("1350");
    await page.reload();
    await expect(axis).toHaveValue("1350");
    await page.clock.runFor(650);
    await expect(axis).toHaveValue("1350");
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
        page.getByRole("link", { name: "Listede yok mu? Hesap açın" }),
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
        page.getByRole("link", { name: "Geçmiş günlerimi göster" }).first(),
    ).toBeVisible();
    expect(await accessibilityViolations(page)).toEqual([]);
    const axis = page.getByRole("slider").first();
    await axis.scrollIntoViewIfNeeded();
    const { x, y, width, height } = (await axis.boundingBox())!;
    await page.mouse.move(x + width * 0.8, y + height / 2);
    await page.mouse.down();
    await page.mouse.move(x + width / 2, y + height / 2, { steps: 6 });
    await page.mouse.up();
    await expect(page.locator("canvas[data-night]")).toHaveAttribute(
        "data-night",
        "false",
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
        "12:00, Tomorrow 0.0 MWh",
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
        /13:00–14:00, Tahmin 6,9 MWh, Gerçek üretim 2,1 MWh/,
    );
    const { width } = (await range.boundingBox())!;
    await range.hover({ position: { x: (width * 4) / 13, y: 55 } });
    await expect(range).toHaveAttribute(
        "aria-valuetext",
        /10:00–11:00, Tahmin 2,4 MWh, Gerçek üretim 2,2 MWh/,
    );
    await range.click({ position: { x: (width * 6) / 13, y: 55 } });
    await page.getByRole("button", { name: "Arızalı gün" }).click();
    await expect(range).toHaveAttribute(
        "aria-valuetext",
        /12:00–13:00, Tahmin 8,2 MWh/,
    );
    await range.press("ArrowRight");
    await expect(range).toHaveAttribute(
        "aria-valuetext",
        /13:00–14:00, Tahmin 0,0 MWh, Gerçek üretim 0,0 MWh, İlk KGÜP 7,6 MWh, Girişten önceki tahmin 8,0 MWh/,
    );
    await expect(page.getByText("Arıza girişi 14:00")).toBeVisible();
    await page.getByRole("button", { name: "Açık gün" }).click();
    await expect(page.getByText("Arıza girişi 14:00")).toHaveCount(0);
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
        page.getByRole("link", { name: "Geçmiş günlerimi göster" }).last(),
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
        await expect(page.locator("canvas").last()).toHaveCSS(
            "background-image",
            /dusk.avif/,
        );
        await expect(page.locator("main ol")).toBeVisible();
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
        await axis.tap({ position: { x: 12, y: 45 } });
        await expect(axis).toHaveAttribute(
            "aria-valuetext",
            /^06:00–07:00, Forecast 0.0 MWh/,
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
        ["/tr/", "Geçmiş günlerimi göster", "Temizle"],
        ["/", "See my plant’s history", "Clear"],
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
            const link = page.getByRole("link", { name: open }).first();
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

test("choosing a plant plays its day once, also after dark", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-12-26T19:30:00Z"));
    await page.goto("/tr/");
    const axis = page.getByRole("slider").first();
    await expect
        .poll(() => page.evaluate(() => sessionStorage.getItem("sunrise")))
        .toBe("1");
    await page.clock.runFor(2600);
    await expect(axis).toHaveValue("1350");
    await page.getByRole("combobox").first().fill(plants[0]!.eic);
    await page.getByRole("option").click();
    await page.clock.runFor(700);
    await expect(axis).not.toHaveValue("1350");
    await page.clock.runFor(1900);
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

test("nighttime first-visit sweep paused by scroll keeps canvas sky and data-night polarity in sync", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1280, height: 844 });
    // Deep night in Turkey (01:30 TRT = 22:30 UTC).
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
    const canvas = page.locator("canvas[data-night]");
    await expect(canvas).toBeVisible();

    const sampleSkyLuminance = () =>
        canvas.evaluate((el: HTMLCanvasElement) => {
            const ctx = el.getContext("2d");
            if (!ctx || el.width === 0 || el.height === 0) return null;
            const [r, g, b] = ctx.getImageData(
                Math.floor(el.width * 0.5),
                Math.floor(el.height * 0.12),
                1,
                1,
            ).data;
            return 0.2126 * r! + 0.7152 * g! + 0.0722 * b!;
        });

    // Wait until the first-visit sweep actually enters daytime (data-night="false"),
    // then scroll away so the observer pauses the sweep and snaps back to nighttime.
    await expect(canvas).toHaveAttribute("data-night", "false");
    await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));

    // Even BEFORE scrolling back to the hero, canvas polarity and painted sky must both be night.
    await expect(canvas).toHaveAttribute("data-night", "true");
    await expect.poll(sampleSkyLuminance).toBeLessThan(80);
    await page.evaluate(() => window.scrollTo(0, 0));
    await expect(canvas).toHaveAttribute("data-night", "true");
    await expect.poll(sampleSkyLuminance).toBeLessThan(80);

    // Scrubbing to solar noon switches both polarity attribute and painted sky to daylight cream.
    const slider = page.getByRole("slider").first();
    await slider.fill("750");
    await expect(canvas).toHaveAttribute("data-night", "false");
    await expect.poll(sampleSkyLuminance).toBeGreaterThan(180);
});

test("mobile 390px home keeps schedule labels, scrubber ticks, touch targets, search listbox and menu clean", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto("/");

    const scheduleLabel = page.getByText("15:30 schedule");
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

    // Scrubber thumb stays above the 03 hour tick.
    const slider = page.getByRole("slider").first();
    await slider.fill("180");
    const track = slider.locator("..");
    const tick03 = track.locator("span", { hasText: /^03$/ });
    const tickBox = (await tick03.boundingBox())!;
    const plotBox = (await track.locator("> div").first().boundingBox())!;
    expect(tickBox.y).toBeGreaterThanOrEqual(plotBox.y + plotBox.height);

    // Mobile buttons and menu toggle meet 44px height.
    for (const name of ["Now", "Fixed", "Tracker"]) {
        const box = (await page
            .getByRole("button", { name, exact: true })
            .boundingBox())!;
        expect(box.height, name).toBeGreaterThanOrEqual(44);
    }
    const menuDetails = page.locator("header details");
    const menuSummary = menuDetails.locator("summary");
    expect((await menuSummary.boundingBox())!.height).toBeGreaterThanOrEqual(
        44,
    );
    await expect(menuSummary.locator("path").first()).toBeVisible();
    await expect(menuSummary.locator("path").last()).toBeHidden();
    await menuSummary.click();
    await expect(menuDetails).toHaveAttribute("open", "");
    await expect(menuSummary.locator("path").first()).toBeHidden();
    await expect(menuSummary.locator("path").last()).toBeVisible();

    const drawerCta = menuDetails
        .locator("nav")
        .getByRole("link", { name: "Start free trial" });
    await expect(drawerCta).toHaveCSS("justify-content", "center");
    await menuSummary.click();
    await expect(menuDetails).not.toHaveAttribute("open", "");

    // Hero search listbox anchors flush beneath the combobox input.
    const input = page.getByRole("combobox").first();
    await input.fill("Konya");
    const listbox = page.getByRole("listbox").first();
    await expect(listbox).toBeVisible();
    const inputBox = (await input.boundingBox())!;
    const listBox = (await listbox.boundingBox())!;
    expect(
        Math.abs(listBox.y - (inputBox.y + inputBox.height)),
    ).toBeLessThanOrEqual(8);
});

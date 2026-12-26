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
import { SIGN_UP_PATH } from "../src/lib/chosen-plant";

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
    ])
        expect(matchPlants(entries, text)).toEqual(entries);
    expect(matchPlants(entries, "absent")).toEqual([]);
});

test("the finder carries the chosen EIC through the sign-up link", async ({
    page,
}) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.goto("/tr/");
    const input = page.getByRole("combobox", { name: "Santralinizi bulun" });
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
    const link = page.getByRole("link", { name: "Geçmiş günlerimi göster" });
    await expect(link).toHaveAttribute("href", SIGN_UP_PATH);
    await page.route("**/app/?signup=1", (route) =>
        route.fulfill({ body: "" }),
    );
    await link.click();
    await expect(page).toHaveURL(SIGN_UP_PATH);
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
    const input = page.getByRole("combobox");
    await input.focus();
    await page.getByRole("option").first().click();
    await page.getByRole("button", { name: "Clear", exact: true }).click();
    await input.fill("no match 9999");
    await expect(page.getByRole("option")).toHaveCount(0);
    await expect(
        page.getByRole("link", { name: "Not listed? Create an account" }),
    ).toHaveAttribute("href", SIGN_UP_PATH);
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
        await expect(page.locator("canvas")).toHaveAttribute(
            "data-night",
            String(night),
        );
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBe(390);
        expect(await accessibilityViolations(page)).toEqual([]);
    }
    await expect(axis).toHaveAttribute("aria-valuetext", "23:59, 0,00 MWh");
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
    await page.getByRole("combobox").focus();
    await expect(
        page.getByRole("link", { name: "Listede yok mu? Hesap açın" }),
    ).toHaveAttribute("href", SIGN_UP_PATH);
});
test("night selection and a manual drag stay usable on a phone", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.emulateMedia({ reducedMotion: "reduce", colorScheme: "dark" });
    await page.clock.setFixedTime(new Date("2026-12-26T19:30:00Z"));
    await page.goto("/tr/");
    const input = page.getByRole("combobox");
    await input.fill(plants[0]!.eic);
    await expect(page.getByRole("option")).toHaveCount(1);
    await input.press("ArrowUp");
    await input.press("Enter");
    await expect(
        page.getByRole("link", { name: "Geçmiş günlerimi göster" }),
    ).toBeVisible();
    expect(await accessibilityViolations(page)).toEqual([]);
    const axis = page.getByRole("slider").first();
    await axis.scrollIntoViewIfNeeded();
    const { x, y, width, height } = (await axis.boundingBox())!;
    await page.mouse.move(x + width * 0.8, y + height / 2);
    await page.mouse.down();
    await page.mouse.move(x + width / 2, y + height / 2, { steps: 6 });
    await page.mouse.up();
    await expect(page.locator("canvas")).toHaveAttribute("data-night", "false");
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
        "12:00, 0.00 MWh",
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
    await expect(page.getByText("12:00–13:00")).toBeInViewport({ ratio: 1 });
    await page.clock.setFixedTime(new Date("2026-12-26T09:46:00Z"));
    await page.clock.fastForward(15000);
    await expect(axis).toHaveValue("766");
});

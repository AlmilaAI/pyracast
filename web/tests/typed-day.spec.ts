import { expect, test } from "./support/test";
import {
    now,
    openPlant,
    serveProduction,
    signIn,
} from "./support/plant-screens";

test.use({ timezoneId: "Europe/Istanbul" });

for (const section of ["Forecast", "Production"])
    for (const { way, width } of [
        { way: "Enter", width: 1280 },
        { way: "leaving the field", width: 390 },
    ])
        test(`a day typed in ${section} opens on ${way}, not on its first digits`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 844 });
            await page.clock.setFixedTime(now);
            await signIn(page);
            await serveProduction(page, []);
            await openPlant(page, section);
            const day = page.getByLabel("Day", { exact: true });
            await expect(day).toBeEnabled();
            const shown = await day.inputValue();
            const address = page.url();

            await day.focus();
            await page.keyboard.press("Backspace");
            await expect(day).toHaveValue("");
            await day.blur();
            await expect(day).toHaveValue(shown);

            await day.focus();
            await page.keyboard.type("10152026", { delay: 50 });
            expect(page.url()).toBe(address);
            if (way === "Enter") await page.keyboard.press("Enter");
            else await day.blur();
            await expect(page).toHaveURL(/[?&]date=2026-10-15(&|$)/);
            await expect(day).toHaveValue("2026-10-15");
        });

test("a day picked in the calendar after typing opens at once", async ({
    page,
}) => {
    await page.clock.setFixedTime(now);
    await signIn(page);
    await serveProduction(page, []);
    await openPlant(page, "Production");
    const day = page.getByLabel("Day", { exact: true });
    await expect(day).toBeEnabled();
    await day.focus();
    await page.keyboard.press("ArrowUp");
    await page.keyboard.press("Alt+ArrowDown");
    // The browser's own calendar is out of the test's reach; it changes the field without a key.
    await day.fill("2026-10-15");
    await expect(page).toHaveURL(/[?&]date=2026-10-15(&|$)/);
});

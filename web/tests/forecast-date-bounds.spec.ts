import { expect, test } from "@playwright/test";
import { clampDate, dateBounds } from "../src/features/forecast/date-bounds";
import { shiftDay } from "../src/lib/format/time";
import { test as browserTest } from "./support/test";
import { mockPublishedForecast, plantPath } from "./support/forecast-series";

browserTest.use({ timezoneId: "America/Los_Angeles" });

const today = "2026-11-20";

test("forecast dates span a year back and two days ahead", () => {
    expect(dateBounds(today)).toEqual({
        min: "2025-11-19",
        max: "2026-11-22",
    });
});

browserTest(
    "the date input ends two days after today at the plant and later addresses make no forecast read",
    async ({ page }) => {
        await page.clock.setFixedTime(new Date("2026-11-10T22:30:00Z"));
        await mockPublishedForecast(page, "en");
        const reads: string[] = [];
        page.on("request", (request) => {
            const url = new URL(request.url());
            if (url.pathname.endsWith("/plants/21/forecast/"))
                reads.push(url.searchParams.get("date") ?? "");
        });
        await page.goto(`${plantPath}/forecast/?date=2026-11-14`);
        await expect
            .soft(page.getByLabel("Day", { exact: true }))
            .toHaveAttribute("max", "2026-11-13");
        await expect
            .soft(
                page.getByText(
                    "Choose a date within 10 Nov 2025 – 13 Nov 2026.",
                    { exact: true },
                ),
            )
            .toBeVisible();
        expect(reads).toEqual([]);
    },
);

browserTest(
    "the arrows step one day, stop at the first and last forecast day and lead back to them",
    async ({ page }) => {
        await page.clock.setFixedTime(new Date("2026-11-10T12:00:00Z"));
        await mockPublishedForecast(page, "en");
        await page.goto(`${plantPath}/forecast/`);
        const day = page.getByLabel("Day", { exact: true });
        const previous = page.getByRole("button", { name: "Previous day" });
        const next = page.getByRole("button", { name: "Next day" });
        await expect(day).toHaveValue("2026-11-11");
        await next.click();
        await expect(day).toHaveValue("2026-11-12");
        await expect(page).toHaveURL(/date=2026-11-12$/);
        await expect(next).toBeDisabled();
        await previous.click();
        await expect(day).toHaveValue("2026-11-11");
        await expect(next).toBeEnabled();

        await day.fill("2025-11-10");
        await expect(next).toBeEnabled();
        await day.fill("2025-11-09");
        await expect(previous).toBeDisabled();
        await next.click();
        await expect(day).toHaveValue("2025-11-10");
        await page.goto(`${plantPath}/forecast/?date=2026-11-13`);
        await expect(next).toBeDisabled();
        await previous.click();
        await expect(day).toHaveValue("2026-11-12");
    },
);

test("a date outside the forecast bounds moves to the nearest accepted day", () => {
    expect(clampDate("2026-11-23", dateBounds(today))).toBe("2026-11-22");
    expect(clampDate("2026-11-18", dateBounds(today))).toBe("2026-11-18");
    expect(clampDate("", dateBounds(today))).toBe("2025-11-19");
});

test("days shift across month and year boundaries", () => {
    expect(shiftDay("2026-12-31", 1)).toBe("2027-01-01");
    expect(shiftDay("2026-03-01", -1)).toBe("2026-02-28");
});

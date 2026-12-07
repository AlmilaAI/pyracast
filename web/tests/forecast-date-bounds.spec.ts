import { expect, test } from "@playwright/test";
import {
    clampDate,
    dateBounds,
    shiftDay,
} from "../src/features/forecast/date-bounds";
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
            .soft(page.getByLabel("Forecast date"))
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

test("a date outside the forecast bounds moves to the nearest accepted day", () => {
    expect(clampDate("2026-11-23", dateBounds(today))).toBe("2026-11-22");
    expect(clampDate("2026-11-18", dateBounds(today))).toBe("2026-11-18");
    expect(clampDate("", dateBounds(today))).toBe("2025-11-19");
});

test("days shift across month and year boundaries", () => {
    expect(shiftDay("2026-12-31", 1)).toBe("2027-01-01");
    expect(shiftDay("2026-03-01", -1)).toBe("2026-02-28");
});

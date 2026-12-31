import { expect, test } from "@playwright/test";
import { clampDate, dateBounds } from "../src/features/forecast/date-bounds";
import { shiftDay } from "../src/lib/format/time";
import { accessibilityViolations } from "./support/accessibility";
import { test as browserTest } from "./support/test";
import {
    mockPublishedForecast,
    plantPath,
    publishedForecast,
    routeHourlyForecast,
} from "./support/forecast-series";
import { mockApi, sessionIdentity } from "./support/workspace";

browserTest.use({ timezoneId: "America/Los_Angeles" });

const today = "2026-11-20";

test("forecast dates span a year back and two days ahead", () => {
    expect(dateBounds(today)).toEqual({
        min: "2025-11-19",
        max: "2026-11-22",
    });
});

test("forecast dates never begin after 1 January 2026", () => {
    expect(dateBounds("2027-06-01").min).toBe("2026-01-01");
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

browserTest(
    "day buttons open the plant's yesterday, today and tomorrow and keep an active update choice",
    async ({ page }) => {
        await page.clock.setFixedTime(new Date("2026-11-10T22:30:00Z"));
        const account = await mockApi(page);
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language: "en" },
            }),
        );
        const options = [
            {
                forecast_id: 11,
                fetched_at: "2026-11-09T06:15:00Z",
                slot_at: "2026-11-09T06:00:00Z",
            },
            {
                forecast_id: 12,
                fetched_at: "2026-11-09T10:15:00Z",
                slot_at: "2026-11-09T10:00:00Z",
            },
        ];
        const reads = await routeHourlyForecast(page, (query) => {
            const date = query.get("date") ?? "2026-11-12";
            const chosen = Number(query.get("forecast_id")) || 12;
            const base = publishedForecast(60);
            return {
                ...base,
                date,
                selection: {
                    mode: query.get("forecast_id") ? "manual" : "auto",
                    rule: "latest",
                    forecast_id: chosen,
                    options,
                },
            };
        });

        await page.goto(`${plantPath}/forecast/`);
        const choices = page.getByRole("group", {
            name: "Forecast day",
            exact: true,
        });
        const yesterday = choices.getByRole("button", {
            name: "Yesterday",
            exact: true,
        });
        const todayButton = choices.getByRole("button", {
            name: "Today",
            exact: true,
        });
        const tomorrow = choices.getByRole("button", {
            name: "Tomorrow",
            exact: true,
        });
        const day = page.getByLabel("Day", { exact: true });
        const previous = page.getByRole("button", { name: "Previous day" });

        // Browser is 2026-11-10 (America/Los_Angeles); plant is 2026-11-11 (Europe/Istanbul).
        await expect(day).toHaveValue("2026-11-12");
        await expect(tomorrow).toHaveAttribute("aria-pressed", "true");
        await expect(todayButton).toHaveAttribute("aria-pressed", "false");
        await expect(yesterday).toHaveAttribute("aria-pressed", "false");

        await todayButton.click();
        await expect(page).toHaveURL(/date=2026-11-11$/);
        await expect(day).toHaveValue("2026-11-11");
        await expect(todayButton).toHaveAttribute("aria-pressed", "true");
        await expect(tomorrow).toHaveAttribute("aria-pressed", "false");

        await yesterday.click();
        await expect(page).toHaveURL(/date=2026-11-10$/);
        await expect(day).toHaveValue("2026-11-10");
        await expect(yesterday).toHaveAttribute("aria-pressed", "true");
        await expect(todayButton).toHaveAttribute("aria-pressed", "false");

        const times = page.getByLabel("Forecast time");
        await times.selectOption("11");
        await expect(times).toHaveValue("11");
        const urlBefore = page.url();
        const historyBefore = await page.evaluate(() => window.history.length);
        const readsBefore = reads.length;
        await yesterday.click();
        await expect(times).toHaveValue("11");
        expect(page.url()).toBe(urlBefore);
        expect(await page.evaluate(() => window.history.length)).toBe(
            historyBefore,
        );
        expect(reads.length).toBe(readsBefore);

        await tomorrow.click();
        await expect(page).toHaveURL(/date=2026-11-12$/);
        await expect(day).toHaveValue("2026-11-12");
        await expect(tomorrow).toHaveAttribute("aria-pressed", "true");

        await previous.click();
        await expect(day).toHaveValue("2026-11-11");
        await expect(todayButton).toHaveAttribute("aria-pressed", "true");
        await expect(tomorrow).toHaveAttribute("aria-pressed", "false");

        await day.fill("2026-11-08");
        await expect(day).toHaveValue("2026-11-08");
        await expect(yesterday).toHaveAttribute("aria-pressed", "false");
        await expect(todayButton).toHaveAttribute("aria-pressed", "false");
        await expect(tomorrow).toHaveAttribute("aria-pressed", "false");
    },
);

for (const [language, width] of [
    ["en", 360],
    ["tr", 390],
    ["en", 1280],
] as const) {
    browserTest(
        `day buttons fit cleanly without overflow or accessibility violations in ${language} at ${width}px`,
        async ({ page }) => {
            await page.setViewportSize({ width, height: 850 });
            await page.clock.setFixedTime(new Date("2026-11-10T22:30:00Z"));
            await mockPublishedForecast(page, language);
            await page.goto(`${plantPath}/forecast/`);

            const choices = page.getByRole("group", {
                name: language === "en" ? "Forecast day" : "Tahmin günü",
                exact: true,
            });
            const labels =
                language === "en"
                    ? ["Yesterday", "Today", "Tomorrow"]
                    : ["Dün", "Bugün", "Yarın"];
            const buttons = labels.map((name) =>
                choices.getByRole("button", { name, exact: true }),
            );
            for (const button of buttons) await expect(button).toBeVisible();

            const boxes = await Promise.all(
                buttons.map(async (button) => (await button.boundingBox())!),
            );
            for (const box of boxes) {
                expect(box.height).toBeGreaterThanOrEqual(44);
                expect(Math.abs(box.y - boxes[0]!.y)).toBeLessThanOrEqual(1);
            }
            if (width <= 600) {
                for (const box of boxes) {
                    expect(
                        Math.abs(box.width - boxes[0]!.width),
                    ).toBeLessThanOrEqual(1);
                }
            } else {
                const navBox = (await page
                    .locator(".forecast-controls .archive-date-nav")
                    .boundingBox())!;
                expect(Math.abs(navBox.y - boxes[0]!.y)).toBeLessThanOrEqual(2);
            }

            const linesPerButton = await choices
                .getByRole("button")
                .evaluateAll((nodes) =>
                    nodes.map((node) => {
                        const range = document.createRange();
                        range.selectNodeContents(node);
                        return range.getClientRects().length;
                    }),
                );
            expect(linesPerButton).toEqual([1, 1, 1]);

            expect(
                await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth -
                        document.documentElement.clientWidth,
                ),
            ).toBe(0);
            expect(await accessibilityViolations(page)).toEqual([]);
        },
    );
}

browserTest(
    "a day button pressed while another day's forecast is still loading wins",
    async ({ page }) => {
        await page.clock.setFixedTime(new Date("2026-11-10T22:30:00Z"));
        await mockPublishedForecast(page, "en");
        const requested = Promise.withResolvers<void>();
        const release = Promise.withResolvers<void>();
        await page.route(
            (url) =>
                url.pathname.endsWith("/forecast/") &&
                url.searchParams.get("date") === "2026-11-10",
            async (route) => {
                requested.resolve();
                await release.promise;
                return route.fallback();
            },
        );
        await page.goto(`${plantPath}/forecast/`);
        const choices = page.getByRole("group", { name: "Forecast day" });
        const yesterday = choices.getByRole("button", { name: "Yesterday" });
        const tomorrow = choices.getByRole("button", { name: "Tomorrow" });
        try {
            await yesterday.click();
            await requested.promise;
            await tomorrow.click();
        } finally {
            release.resolve();
        }
        await expect(page).toHaveURL(/date=2026-11-12$/);
        await expect(tomorrow).toHaveAttribute("aria-pressed", "true");
        await expect(page.getByLabel("Day", { exact: true })).toHaveValue(
            "2026-11-12",
        );
    },
);

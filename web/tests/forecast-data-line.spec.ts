import { expect, test, type Page } from "./support/test";
import { mockApi, region } from "./support/workspace";

const collected = "2026-11-14T06:00:00Z";
const shown = "14 Nov 2026, 09:00";

async function openForecast(
    page: Page,
    state: {
        freshness: "fresh" | "stale";
        stale_reason?: "collection_overdue" | null;
    },
) {
    await mockApi(page);
    await page.route("**/plants/21/forecast/**", (route) =>
        route.fulfill({
            json: {
                date: "2026-11-14",
                timezone: region.timezone,
                freshness: state.freshness,
                stale_reason: state.stale_reason ?? null,
                issue: { slot_at: collected, issued_at: collected },
                result: {
                    complete: true,
                    energy_mwh: 8,
                    intervals: [],
                },
            },
        }),
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    return page.locator("section.panel .section-heading .fine");
}

test("a current forecast shows only its data line under the heading", async ({
    page,
}) => {
    const lines = await openForecast(page, { freshness: "fresh" });
    await expect(lines).toHaveText(["14 Nov 2026", `Forecast data: ${shown}`]);
    await expect(page.locator("section.panel .tag")).toHaveCount(0);
});

test("a forecast whose newer data did not come says so above its data line", async ({
    page,
}) => {
    const lines = await openForecast(page, {
        freshness: "stale",
        stale_reason: "collection_overdue",
    });
    await expect(lines).toHaveText([
        "14 Nov 2026",
        "Newer forecast data was not available.",
        `Forecast data: ${shown}`,
    ]);
    await expect(page.locator("section.panel .tag")).toHaveCount(0);
});

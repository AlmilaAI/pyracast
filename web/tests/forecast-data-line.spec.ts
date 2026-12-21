import { expect, test, type Page } from "./support/test";
import { mockApi, region } from "./support/workspace";

const collected = "2026-11-14T06:00:00Z";
const shown = "14 Nov, 09:00";

async function openForecast(
    page: Page,
    state: {
        date?: string;
        freshness: "fresh" | "stale";
        stale_reason?: "collection_overdue" | null;
        forecast_update?: {
            state: "updating" | "updated" | "failed";
            updated_at: string | null;
            as_issued_available: boolean;
            showing_as_issued: boolean;
        };
    },
    now = "2026-11-20T12:00:00Z",
) {
    await page.clock.setFixedTime(new Date(now));
    await mockApi(page);
    await page.route("**/plants/21/forecast/**", (route) =>
        route.fulfill({
            json: {
                date: state.date ?? "2026-11-14",
                timezone: region.timezone,
                freshness: state.freshness,
                stale_reason: state.stale_reason ?? null,
                issue: { slot_at: collected, issued_at: collected },
                forecast_update: state.forecast_update,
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

test("a current forecast shows only its forecast time under the heading", async ({
    page,
}) => {
    const lines = await openForecast(page, { freshness: "fresh" });
    await expect(lines).toHaveText([
        "Saturday 14 November",
        `Forecast made at ${shown}`,
    ]);
    await expect(page.locator("section.panel .tag")).toHaveCount(0);
});

test("a forecast whose newer data did not come shows a warning notice", async ({
    page,
}) => {
    const lines = await openForecast(page, {
        freshness: "stale",
        stale_reason: "collection_overdue",
    });
    await expect(lines).toHaveText([
        "Saturday 14 November",
        `Forecast made at ${shown}`,
    ]);
    await expect(page.locator("section.panel .notice.warning")).toHaveText([
        "No newer forecast could be made; the one shown is older.",
    ]);
    await expect(page.locator("section.panel .tag")).toHaveCount(0);
});

test("tomorrow's heading names the relative day and weekday and never duplicates the forecast time beside an update tag", async ({
    page,
}) => {
    const lines = await openForecast(
        page,
        {
            date: "2026-12-22",
            freshness: "fresh",
            forecast_update: {
                state: "updated",
                updated_at: "2026-12-21T09:15:00Z",
                as_issued_available: false,
                showing_as_issued: false,
            },
        },
        "2026-12-21T10:00:00Z",
    );
    await expect(lines).toHaveText(["Tomorrow, Tuesday 22 December"]);
    await expect(page.locator("section.panel .tag")).toHaveText([
        "Updated 12:15",
    ]);
});

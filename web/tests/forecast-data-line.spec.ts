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
        .getByRole("link", { name: /East array|Antalya solar park/ })
        .click();
    return page.locator("section.panel");
}

test("a current past forecast shows its day heading and prepared time", async ({
    page,
}) => {
    const panel = await openForecast(page, { freshness: "fresh" });
    await expect(panel.locator(".forecast-heading h2")).toHaveText(
        "Saturday 14 November",
    );
    await expect(panel.getByText(`Prepared ${shown}`)).toBeVisible();
    await expect(panel.locator(".tag")).toHaveCount(0);
});

test("a forecast whose newer data did not come shows a warning notice", async ({
    page,
}) => {
    const panel = await openForecast(page, {
        freshness: "stale",
        stale_reason: "collection_overdue",
    });
    await expect(panel.locator(".forecast-heading h2")).toHaveText(
        "Saturday 14 November",
    );
    await expect(panel.getByText(`Prepared ${shown}`)).toBeVisible();
    await expect(panel.locator(".notice.warning")).toHaveText([
        "Showing the previous forecast; it updates by itself once the new one is ready.",
    ]);
    await expect(panel.locator(".tag")).toHaveCount(0);
});

test("tomorrow's heading names the relative day and weekday and shows its update time once", async ({
    page,
}) => {
    const panel = await openForecast(
        page,
        {
            date: "2026-12-22",
            freshness: "fresh",
            forecast_update: {
                state: "updated",
                updated_at: "2026-12-21T09:15:00Z",
            },
        },
        "2026-12-21T10:00:00Z",
    );
    await expect(panel.locator(".forecast-heading h2")).toHaveText(
        "Tomorrow, Tuesday 22 December",
    );
    await expect(panel.getByText("Updated 12:15")).toBeVisible();
    await expect(panel.getByText(/^Prepared /)).toHaveCount(0);
});

import type { components } from "../src/lib/schema";
import { expect, test, type Page } from "./support/test";
import { answer, mockApi, paged, plant, region } from "./support/workspace";

type Site = components["schemas"]["SiteOutput"];

const PROBLEM = "Forecast email: Not sent";
const STOPPED = /Forecasts for this plant are stopped/;

function siteNamed(id: number, name: string, change: Partial<Site> = {}) {
    return {
        ...region,
        id,
        plant: { ...plant, id: id + 10, name },
        reminder: null,
        attention: null,
        edit_blocked_reason: null,
        ...change,
    };
}

function mailed(status: string, last_error: string | null) {
    return {
        state: "sending",
        last_delivery: {
            scheduled_for: "2026-01-01T05:00:00Z",
            status,
            last_error,
        },
    } as Site["reminder"];
}

async function serve(page: Page, sites: ReturnType<typeof siteNamed>[]) {
    await mockApi(page);
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: answer("PaginatedSiteOutputList", paged(sites)),
        }),
    );
    await page.goto("/app/w/1/");
}

test("each plant is one full-width link, and the plants that need attention come first", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await serve(page, [
        siteNamed(11, "Healthy", { reminder: mailed("sent", null) }),
        siteNamed(12, "Provisional", {
            reminder: mailed("skipped", "provisional_forecast"),
        }),
        siteNamed(13, "Mail trouble", {
            reminder: mailed("failed", "mail_rejected"),
        }),
        siteNamed(14, "Refused", {
            status: "rejected",
            attention: "review_rejected",
        }),
        siteNamed(15, "Waiting", { status: "pending" }),
        siteNamed(16, "Stopped", {
            status: "suspended",
            attention: "suspended",
        }),
        siteNamed(17, "Off", {
            attention: "forecasts_off",
            reminder: { state: "forecasts_off", last_delivery: null },
        }),
    ]);
    const rows = page.locator(".plant-row");
    await expect(rows.locator(".plant-row-name strong")).toHaveText([
        "Mail trouble",
        "Refused",
        "Stopped",
        "Off",
        "Healthy",
        "Provisional",
        "Waiting",
    ]);
    await expect(rows.locator(".plant-row-problem")).toHaveText([
        PROBLEM,
        STOPPED,
        "Forecasts off",
    ]);
    await expect(rows.nth(0)).toContainText(PROBLEM);
    await expect(rows.locator(".tag")).toHaveText([
        "Not approved",
        "Suspended",
        "In review",
    ]);
    await expect(rows.nth(2)).toHaveText(
        new RegExp(`Suspended ${STOPPED.source}`),
    );
    await expect(page.getByRole("main").getByRole("img")).toHaveCount(0);
    const [list, row] = await Promise.all([
        page.locator(".plant-list").boundingBox(),
        rows.nth(4).boundingBox(),
    ]);
    expect(row!.width).toBeGreaterThanOrEqual(list!.width - 2);
    expect(row!.height).toBeGreaterThanOrEqual(44);
    await rows.nth(4).click();
    await expect(page).toHaveURL(/\/plants\/11\//);
});

test("a workspace without a plant says what to have at hand, and deleted plants wait outside the form", async ({
    page,
}) => {
    await serve(page, []);
    await expect(
        page.getByText(
            "5 short steps. Have the location, the panel power and the licence or connection agreement at hand.",
        ),
    ).toBeVisible();
    const deleted = page.getByRole("button", { name: "Deleted plants" });
    await expect(deleted).toBeVisible();
    await page
        .getByRole("main")
        .getByRole("button", { name: "Add plant", exact: true })
        .click();
    await expect(page.getByText("Step 1 of 5")).toBeVisible();
    await expect(deleted).toHaveCount(0);
});

test("a failed read of the plants offers its retry inside the error", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            status: 503,
            json: { code: "busy", message: "The service is unavailable." },
        }),
    );
    await page.goto("/app/w/1/");
    await expect(
        page
            .locator(".notice.error")
            .getByRole("button", { name: "Try again", exact: true }),
    ).toBeVisible();
});

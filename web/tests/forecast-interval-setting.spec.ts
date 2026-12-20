import { expect, test, type Page } from "./support/test";
import {
    answer,
    firstAccount,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";

async function setupSettings(
    page: Page,
    {
        language = "en",
        role = "admin",
        initialInterval = 60,
        pending = false,
        suspended = false,
    }: {
        language?: "en" | "tr";
        role?: "admin" | "viewer";
        initialInterval?: 15 | 60;
        pending?: boolean;
        suspended?: boolean;
    } = {},
) {
    await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(firstAccount), language },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Sunfield Energy", role }),
            ]),
        }),
    );

    let currentInterval: 15 | 60 = initialInterval;
    const savedBodies: unknown[] = [];
    const forecastQueries: URLSearchParams[] = [];

    const currentPlant = () => ({
        ...plant,
        ...(pending
            ? { current_configuration: null, parameters: null }
            : {}),
        forecast_interval_minutes: currentInterval,
    });
    const currentRegion = {
        ...region,
        status: suspended ? "suspended" : pending ? "pending" : "approved",
        edit_blocked_reason: suspended ? "suspended" : null,
    };

    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                { ...currentRegion, plant: currentPlant(), reminder: null },
            ]),
        }),
    );
    await page.route(
        "**/api/tenants/1/regions/11/plants/21/forecast-interval/",
        async (route) => {
            expect(route.request().method()).toBe("PUT");
            const body = route.request().postDataJSON() as {
                forecast_interval_minutes: 15 | 60;
            };
            savedBodies.push(body);
            currentInterval = body.forecast_interval_minutes;
            await route.fulfill({ json: currentPlant() });
        },
    );
    await page.route("**/plants/21/forecast/**", (route) => {
        forecastQueries.push(new URL(route.request().url()).searchParams);
        return route.fulfill({
            json: answer("PlantForecastOutput", {
                date: "2026-11-11",
                timezone: region.timezone,
                freshness: "fresh",
                configuration_id: 31,
                result: {
                    complete: true,
                    resolution_minutes: currentInterval,
                    energy_mwh: 4,
                    coverage_fraction: 1,
                    quality_flags: [],
                    intervals: [],
                },
            }),
        });
    });

    return { savedBodies, forecastQueries };
}

test("workspace administrator saves forecast interval on active and pending plants and reloads forecast without resolution_minutes", async ({
    page,
}) => {
    const { savedBodies, forecastQueries } = await setupSettings(page, {
        language: "en",
        role: "admin",
        initialInterval: 60,
    });

    await page.goto("/app/w/1/plants/11/settings/");
    const panel = page
        .locator("section.panel")
        .filter({ has: page.getByRole("heading", { name: "Forecast interval" }) });
    await expect(panel).toBeVisible();
    // No notice or explanatory paragraph inside the panel.
    await expect(panel.locator(".notice, .field-hint")).toHaveCount(0);

    const select = panel.getByLabel("Forecast interval");
    await expect(select).toHaveValue("60");
    await expect(select.locator("option")).toHaveText(["Hourly", "15-minute"]);

    await select.selectOption("15");
    await panel.getByRole("button", { name: "Save", exact: true }).click();
    await expect(panel.locator(".form-status")).toHaveText("Saved.");
    await expect(select).toHaveValue("15");
    expect(savedBodies).toEqual([{ forecast_interval_minutes: 15 }]);

    // Switching back to Hourly works and keeps parameters_revision unchanged.
    await select.selectOption("60");
    await panel.getByRole("button", { name: "Save", exact: true }).click();
    await expect(panel.locator(".form-status")).toHaveText("Saved.");
    await expect(select).toHaveValue("60");
    expect(savedBodies).toEqual([
        { forecast_interval_minutes: 15 },
        { forecast_interval_minutes: 60 },
    ]);

    // Opening Forecast sends no resolution_minutes query parameter.
    await page.getByRole("button", { name: "Forecast", exact: true }).click();
    await expect.poll(() => forecastQueries.length).toBeGreaterThan(0);
    expect(
        forecastQueries.every((q) => q.get("resolution_minutes") === null),
    ).toBe(true);
});

test("forecast interval setting appears on pending plants without parameters in Turkish", async ({
    page,
}) => {
    const { savedBodies } = await setupSettings(page, {
        language: "tr",
        role: "admin",
        pending: true,
        initialInterval: 60,
    });

    await page.goto("/app/w/1/plants/11/settings/");
    const panel = page
        .locator("section.panel")
        .filter({ has: page.getByRole("heading", { name: "Tahmin aralığı" }) });
    await expect(panel).toBeVisible();
    const select = panel.getByLabel("Tahmin aralığı");
    await expect(select.locator("option")).toHaveText([
        "Saatlik",
        "15 dakikalık",
    ]);
    await select.selectOption("15");
    await panel.getByRole("button", { name: "Kaydet", exact: true }).click();
    await expect(panel.locator(".form-status")).toHaveText("Kaydedildi.");
    await expect(select).toHaveValue("15");
    expect(savedBodies).toEqual([{ forecast_interval_minutes: 15 }]);
});

test("viewer and suspended plant see forecast interval read-only without edit controls", async ({
    page,
}) => {
    for (const opts of [
        { role: "viewer" as const, suspended: false, language: "en" as const },
        { role: "admin" as const, suspended: true, language: "tr" as const },
    ]) {
        await setupSettings(page, { ...opts, initialInterval: 15 });
        await page.goto("/app/w/1/plants/11/settings/");
        const heading =
            opts.language === "en" ? "Forecast interval" : "Tahmin aralığı";
        const expectedValue =
            opts.language === "en" ? "15-minute" : "15 dakikalık";
        const panel = page
            .locator("section.panel")
            .filter({ has: page.getByRole("heading", { name: heading }) });
        await expect(panel).toBeVisible();
        await expect(panel.locator("select")).toHaveCount(0);
        await expect(panel.getByRole("button")).toHaveCount(0);
        await expect(panel.locator("dt")).toHaveText(heading);
        await expect(panel.locator("dd")).toHaveText(expectedValue);
    }
});

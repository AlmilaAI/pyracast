import { expect, test, type Page } from "./support/test";
import {
    accountWith,
    mockApi,
    region,
    sessionIdentity,
} from "./support/workspace";

const now = "2026-12-26T08:00:00Z";
const forecastDay = "2026-12-27";
const weatherArrival = "2026-12-26T07:35:00Z";
const issuedAt = "2026-12-26T07:38:00Z";

async function openForecast(
    page: Page,
    options: {
        view?: "warning" | "as_issued";
        locale?: "en" | "tr";
        refreshState?: "none" | "calculating" | "failed";
        outageUpdatedAt?: string | null;
        latestProductionDay?: string | null;
    } = {},
) {
    const locale = options.locale ?? "en";
    const account = accountWith({ language_preference: locale });
    await page.clock.setFixedTime(new Date(now));
    await mockApi(page, { account: { current: account } });
    if (locale === "tr") {
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account), language: "tr" },
            }),
        );
    }
    await page.route("**/api/**/plants/21/forecast/**", (route) =>
        route.fulfill({
            json: {
                plant_id: 21,
                date: forecastDay,
                timezone: region.timezone,
                freshness: "fresh",
                stale_reason: null,
                issue: {
                    slot_at: issuedAt,
                    issued_at: issuedAt,
                    weather_arrived_at: weatherArrival,
                },
                forecast_basis: {
                    panel_capacity_mwp: 12,
                    limit_mw: 10,
                    limit_kind: "export_limit",
                    measurement_basis: "net_export",
                    history_from: "2025-12-26",
                    history_through: "2026-12-25",
                    meter_days: 180,
                    simulated: false,
                    configuration_assumed: null,
                    latest_usable_production_day:
                        options.latestProductionDay ?? "2026-12-25",
                },
                forecast_update: options.outageUpdatedAt
                    ? {
                          state:
                              options.view === "warning" ? "failed" : "updated",
                          updated_at: options.outageUpdatedAt,
                          as_issued_available: true,
                          showing_as_issued: options.view === "as_issued",
                          late: false,
                      }
                    : {
                          state: "none",
                          updated_at: null,
                          as_issued_available: false,
                          showing_as_issued: false,
                          late: false,
                      },
                refresh_state: options.refreshState ?? "none",
                result: {
                    complete: options.view !== "warning",
                    energy_mwh: 42.5,
                    resolution_minutes: 60,
                    intervals: [
                        {
                            start: "2026-12-27T07:00:00Z",
                            end: "2026-12-27T08:00:00Z",
                            mean_power_mw: 8.5,
                            energy_mwh: 8.5,
                            complete: true,
                        },
                        {
                            start: "2026-12-27T08:00:00Z",
                            end: "2026-12-27T09:00:00Z",
                            mean_power_mw: 9.2,
                            energy_mwh: 9.2,
                            complete: true,
                        },
                    ],
                },
            },
        }),
    );
    await page.goto(`/app/w/1/plants/11/forecast/?date=${forecastDay}`);
    await expect(page.locator("html")).toHaveAttribute("lang", locale);
    if (options.view !== "warning")
        await expect(page.locator("section.panel .day-totals")).toBeVisible();
    return page.locator("section.panel .day-totals");
}

test("shows weather arrival and production day in English and keeps weather time unchanged after outage update", async ({
    page,
}) => {
    const totals = await openForecast(page, {
        locale: "en",
        outageUpdatedAt: "2026-12-26T07:50:00Z",
    });
    const line = totals.getByText(
        "Weather data: 26 Dec 10:35 · Production through 25 Dec",
        { exact: true },
    );
    await expect(line).toBeVisible();
    await expect(
        totals.getByText("Updated 10:50", { exact: true }),
    ).toBeVisible();
});

test("shows Turkish weather and production line while calculating and keeps figures on failure", async ({
    page,
}) => {
    const calcTotals = await openForecast(page, {
        locale: "tr",
        refreshState: "calculating",
    });
    await expect(
        calcTotals.getByText(
            "Hava verisi: 26 Ara 10:35 · Üretim verisi: 25 Ara'ya kadar",
            { exact: true },
        ),
    ).toBeVisible();
    await expect(
        calcTotals.getByText("Yeni veriyle hesaplanıyor", { exact: true }),
    ).toBeVisible();

    const failTotals = await openForecast(page, {
        locale: "tr",
        refreshState: "failed",
    });
    await expect(
        failTotals.getByText(
            "Yeni hesap başarısız; son geçerli tahmin gösteriliyor.",
            { exact: true },
        ),
    ).toBeVisible();
    await expect(failTotals.getByText("42,5")).toBeVisible();
});

for (const view of ["as_issued", "warning"] as const) {
    test(`${view} owns the forecast time without live status or empty totals`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 840 });
        const totals = await openForecast(page, {
            view,
            refreshState: "calculating",
            outageUpdatedAt: "2026-12-26T07:50:00Z",
        });
        if (view === "warning") {
            await expect(
                page.getByText(
                    "Could not update; showing the 10:50 forecast.",
                    { exact: true },
                ),
            ).toBeVisible();
            await expect(totals).toHaveCount(0);
        } else {
            await expect(
                totals.getByText("Forecast made at 10:38", { exact: true }),
            ).toBeVisible();
            await expect(totals).not.toContainText("Weather data");
            await expect(totals).not.toContainText(
                "Calculating with newer data",
            );
        }
    });
}

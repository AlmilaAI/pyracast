import type { components } from "../src/lib/schema";
import { publishedForecast } from "./support/forecast-series";
import { expect, test, type Page } from "./support/test";
import {
    accountWith,
    answer,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
} from "./support/workspace";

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
            "Search by plant name or EIC code. If your plant is not listed, you can enter its details in 5 short steps.",
        ),
    ).toBeVisible();
    const deleted = page.getByRole("button", { name: "Deleted plants" });
    await expect(deleted).toBeVisible();
    await page
        .getByRole("main")
        .getByRole("button", { name: "Add plant", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "Which plant?", exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText(
            "5 short steps. Have the location, the panel power and the licence or connection agreement at hand.",
        ),
    ).toBeVisible();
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

for (const locale of ["en", "tr"] as const) {
    test(`plant list marks impaired stations and open questions only where needed (${locale})`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        const account = await mockApi(page);
        account.current = accountWith({ language_preference: locale });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language: locale },
            }),
        );
        await page.route("**/api/tenants/1/sites/", (route) =>
            route.fulfill({
                json: answer(
                    "PaginatedSiteOutputList",
                    paged([
                        siteNamed(11, "Healthy Plant", {
                            has_open_question: false,
                        }),
                        siteNamed(12, "Boztepe 2 GES", {
                            has_open_question: true,
                        }),
                        siteNamed(13, "Stopped Plant", {
                            has_open_question: false,
                        }),
                        siteNamed(14, "Panels Reduced GES", {
                            has_open_question: false,
                        }),
                    ]),
                ),
            }),
        );
        await page.route("**/forecast/**", (route) => {
            const url = route.request().url();
            const impaired = url.includes("/regions/12/");
            const stopped = url.includes("/regions/13/");
            const panelsOnly = url.includes("/regions/14/");
            const base = publishedForecast(60);
            return route.fulfill({
                json: answer("PlantForecastOutput", {
                    ...base,
                    ...(stopped
                        ? {
                              outage_scenario: {
                                  status: "planned",
                                  result: {
                                      ...base.result!,
                                      energy_mwh: 0,
                                      complete: true,
                                      daylight: base.result!.daylight
                                          ? {
                                                ...base.result!.daylight,
                                                energy_mwh: 0,
                                                partial_energy_mwh: 0,
                                                complete: true,
                                            }
                                          : undefined,
                                  },
                              },
                          }
                        : {}),
                    assumed_state: impaired
                        ? {
                              stations_in_service: 16,
                              station_count: 20,
                              panels_mwp: 48,
                              since: "2026-01-01",
                              whole_plant: false,
                          }
                        : stopped
                          ? {
                                stations_in_service: 27,
                                station_count: 28,
                                panels_mwp: 96.43,
                                since: "2026-01-01",
                                whole_plant: false,
                            }
                          : panelsOnly
                            ? {
                                  stations_in_service: null,
                                  station_count: null,
                                  panels_mwp: 48,
                                  since: "2026-01-01",
                                  whole_plant: false,
                              }
                            : {
                                  stations_in_service: 20,
                                  station_count: 20,
                                  panels_mwp: 60,
                                  since: null,
                                  whole_plant: true,
                              },
                }),
            });
        });
        await page.goto("/app/w/1/");
        const rows = page.locator(".plant-row");
        await expect(rows).toHaveCount(4);
        const healthyRow = rows.filter({ hasText: "Healthy Plant" });
        const impairedRow = rows.filter({ hasText: "Boztepe 2 GES" });
        const stoppedRow = rows.filter({ hasText: "Stopped Plant" });
        const panelsRow = rows.filter({ hasText: "Panels Reduced GES" });
        await expect(healthyRow.locator(".plant-row-marks")).toHaveCount(0);
        await expect(stoppedRow.locator(".plant-row-marks")).toHaveCount(0);
        await expect(panelsRow.locator(".plant-row-marks")).toHaveText(
            locale === "tr" ? "48\u00a0MWp devrede" : "48\u00a0MWp in service",
        );
        await expect(impairedRow.locator(".plant-row-marks")).toHaveText(
            locale === "tr"
                ? "16/20 istasyon devrede · yanıt bekliyor"
                : "16/20 stations in service · needs reply",
        );
    });
}

for (const locale of ["en", "tr"] as const) {
    test(`administrator plant list names missing EIC code as the reader list does (${locale})`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        const account = await mockApi(page);
        account.current = accountWith({ language_preference: locale });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language: locale },
            }),
        );
        await page.route("**/api/tenants/1/sites/", (route) =>
            route.fulfill({
                json: answer(
                    "PaginatedSiteOutputList",
                    paged([siteNamed(11, "No Data GES")]),
                ),
            }),
        );
        await page.route("**/forecast/**", (route) =>
            route.fulfill({
                json: answer("PlantForecastOutput", {
                    ...publishedForecast(60),
                    result: null,
                    forecast_reasons: [
                        {
                            code: "no_production_data",
                            actor: "workspace_admin",
                            first_day: null,
                            remedy: "market_code",
                            after_approval: false,
                            progress: null,
                            missing_field: null,
                            mount_kind: null,
                        },
                    ],
                }),
            }),
        );
        await page.goto("/app/w/1/");
        const line = page.locator(".plant-row-tomorrow").first();
        await expect(line).toContainText(
            locale === "tr"
                ? "Henüz üretim verisi yok. EIC kodunu ekleyin."
                : "No production data yet. Add the EIC code.",
        );
    });
}

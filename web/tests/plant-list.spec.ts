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
        new RegExp(`Suspended No forecast for tomorrow\\. ${STOPPED.source}`),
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
            "For most licensed plants, the plant name or EIC code is enough.",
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
                            open_question: null,
                        }),
                        siteNamed(12, "Boztepe 2 GES", {
                            open_question: {
                                kind: "still_so",
                                id: 71,
                                effect: "stations_out",
                            },
                        }),
                        siteNamed(13, "Stopped Plant", {
                            open_question: null,
                        }),
                        siteNamed(14, "Panels Reduced GES", {
                            open_question: null,
                        }),
                        siteNamed(15, "Limited Plant", {
                            open_question: {
                                kind: "ran_over",
                                id: 72,
                                effect: "grid_limit",
                            },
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
        await expect(rows).toHaveCount(5);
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
                ? "16/20 istasyon devrede"
                : "16/20 stations in service",
        );
        const question = page.getByRole("link", {
            name:
                locale === "tr"
                    ? "İstasyonlar devreye girdi mi? Boztepe 2 GES"
                    : "Are the stations back in service? Boztepe 2 GES",
        });
        await expect(question).toHaveAttribute(
            "href",
            "/app/w/1/plants/12/outages/#question-71-still_so",
        );
        await expect(
            page.getByRole("link", {
                name:
                    locale === "tr"
                        ? "Şebeke sınırı kalktı mı? Limited Plant"
                        : "Has the grid limit been lifted? Limited Plant",
            }),
        ).toHaveAttribute(
            "href",
            "/app/w/1/plants/15/outages/#question-72-ran_over",
        );
        await impairedRow.focus();
        await page.keyboard.press("Tab");
        await expect(question).toBeFocused();
    });

    test(`keyboard opens the exact pending stop and a stale link explains its absence (${locale})`, async ({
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
        const tr = locale === "tr";
        await page.clock.install({ time: new Date("2026-11-10T10:00:00Z") });
        let id = 52;
        await page.route("**/api/tenants/1/sites/", (route) =>
            route.fulfill({
                json: paged([
                    siteNamed(11, "Solar", {
                        open_question: { kind: "candidate", id, effect: null },
                    }),
                ]),
            }),
        );
        const card = (id: number) => ({
            id,
            revision: 1,
            kind: "full_stop",
            status: "ongoing",
            review_status: "pending",
            priority: "red",
            starts_at: "2026-11-09T08:00:00Z",
            ends_at: null,
            observed_through: "2026-11-09T12:00:00Z",
        });
        const wait = Promise.withResolvers<void>();
        let reads = 0;
        await page.route("**/plants/21/outage-candidates/", async (route) => {
            reads++;
            await wait.promise;
            return route.fulfill({
                json: paged(id === 52 ? [card(51), card(52)] : [card(51)]),
            });
        });
        await page.route(
            "**/plants/21/outage-candidates/52/reject/",
            (route) => {
                id = 51;
                return route.fulfill({
                    json: {
                        ...card(52),
                        review_status: "rejected",
                        reviewed_at: "2026-11-10T10:02:00Z",
                        revision: 2,
                    },
                });
            },
        );
        await page.goto("/app/w/1/");
        const link = page.getByRole("link", {
            name: tr ? "Kesinti miydi? Solar" : "Was it an outage? Solar",
        });
        await link.press("Enter");
        await expect(page).toHaveURL(/outages\/#candidate-52$/);
        await expect.poll(() => reads).toBe(1);
        const gone = page.getByText(
            tr
                ? "Bu soru artık yanıt beklemiyor."
                : "This question no longer needs an answer.",
        );
        await expect(gone).toHaveCount(0);
        wait.resolve();
        await expect(page.locator("h4#candidate-52")).toBeFocused();
        expect(reads).toBe(1);
        const selected = page
            .getByRole("article")
            .filter({ has: page.locator("h4#candidate-52") });
        const running = selected.getByRole("button", {
            name: tr ? "Santral çalışıyordu" : "The plant was running",
            exact: true,
        });
        await running.focus();
        await page.clock.runFor(125_000);
        await expect.poll(() => reads).toBeGreaterThan(1);
        await expect(running).toBeFocused();
        await running.press("Enter");
        await selected
            .getByRole("button", { name: tr ? "Kaydet" : "Save", exact: true })
            .press("Enter");
        await expect(selected).toHaveCount(0);
        await page.goBack();
        await expect(link).toHaveAttribute("href", /#candidate-51$/);
        await link.press("Enter");
        await expect(page.locator("h4#candidate-51")).toBeFocused();
        id = 53;
        await page.clock.runFor(3_000);
        await page.goBack();
        await expect(link).toHaveAttribute("href", /#candidate-53$/);
        await link.press("Enter");
        await expect(gone).toBeVisible();
        await expect(
            page.getByRole("heading", {
                name: tr ? "Kesintiler" : "Outages",
                exact: true,
                level: 2,
            }),
        ).toBeFocused();
    });
}

for (const outcome of ["answered", "pending", "user moved on"]) {
    test(`a cached stop waits for the current list after Back (${outcome})`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await page.clock.install({ time: new Date("2026-11-10T10:00:00Z") });
        await serve(page, [
            siteNamed(11, "Solar", {
                open_question: { kind: "candidate", id: 52, effect: null },
            }),
        ]);
        const stop = (id: number, day: string) => ({
            id,
            revision: 1,
            kind: "full_stop",
            status: "recovered",
            review_status: "pending",
            priority: "red",
            starts_at: `${day}T08:00:00Z`,
            ends_at: `${day}T12:00:00Z`,
            observed_through: `${day}T12:00:00Z`,
        });
        const latest = stop(52, "2026-11-09");
        const earlier = stop(51, "2026-11-08");
        const refresh = Promise.withResolvers<void>();
        let reads = 0;
        await page.route("**/plants/21/outage-candidates/", async (route) => {
            if (++reads === 1)
                return route.fulfill({ json: paged([latest, earlier]) });
            await refresh.promise;
            return route.fulfill({
                json: paged([outcome === "answered" ? earlier : latest]),
            });
        });
        const link = page.getByRole("link", {
            name: "Was it an outage? Solar",
        });
        const target = page.locator("h4#candidate-52");
        const other = page.locator("h4#candidate-51");
        await link.press("Enter");
        await expect(target).toBeFocused();
        await page.goBack();
        await expect(link).toBeVisible();
        await page.clock.runFor(3_100);
        await link.press("Enter");
        await expect.poll(() => reads).toBe(2);
        await expect(target).toBeVisible();
        await expect(target).not.toBeFocused();
        const action = page
            .getByRole("article")
            .filter({ has: target })
            .getByRole("button", {
                name: "The plant was running",
                exact: true,
            });
        if (outcome === "user moved on") await action.focus();
        refresh.resolve();
        if (outcome === "answered") {
            await expect(target).toHaveCount(0);
            await expect(other).toBeVisible();
            await expect(
                page.getByText("This question no longer needs an answer."),
            ).toBeVisible();
            await expect(
                page.getByRole("heading", { name: "Outages", level: 2 }),
            ).toBeFocused();
        } else {
            await expect(other).toHaveCount(0);
            await expect(outcome === "pending" ? target : action).toBeFocused();
        }
        await expect(page).toHaveURL(/outages\/#candidate-52$/);
        expect(reads).toBe(2);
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

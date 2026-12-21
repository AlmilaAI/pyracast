import type { Page } from "@playwright/test";
import {
    isLatestUsableProductionStale,
    LATEST_USABLE_PRODUCTION_WARNING_DAYS,
} from "@/features/forecast/panel/latest-usable-production";
import { expect, test } from "./support/test";
import {
    accountWith,
    answer,
    defaultDisplayUnits,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";
import { plantPath } from "./support/forecast-series";
import { savedDatabase } from "./support/worker-database";
import { loadScript, SCOPE } from "./support/worker-script";

const WORKER = "../public/app/sw.js";
const FORECAST_DATE = "2026-12-22";
const NOW = "2026-12-21T09:00:00Z";

async function setupApp(
    page: Page,
    {
        role = "admin",
        language = "en",
        measurementBasis = "ac_generation",
        marketCode = null,
    }: {
        role?: "admin" | "viewer";
        language?: "en" | "tr";
        measurementBasis?: "ac_generation" | "net_export";
        marketCode?: { code: string; registered_name: string } | null;
    } = {},
) {
    await page.clock.setFixedTime(new Date(NOW));
    const account = await mockApi(page);
    account.current = accountWith({ language_preference: language });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([tenantRow({ id: 1, name: "Sunfield Energy", role })]),
        }),
    );
    const configuredPlant = {
        ...plant,
        market_code: marketCode,
        current_configuration: {
            ...plant.current_configuration,
            measurement_basis: measurementBasis,
        },
        parameters: {
            ...plant.parameters,
            measurement_basis: measurementBasis,
        },
    };
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: answer(
                "PaginatedSiteOutputList",
                paged([
                    {
                        ...region,
                        plant: configuredPlant,
                        reminder: null,
                    },
                ]),
            ),
        }),
    );
    await page.route(
        `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/outages/**`,
        (route) => route.fulfill({ json: paged([]) }),
    );
    return account;
}

function forecastWithLatestProduction(
    latestUsableDay: string | null,
    measurementBasis: "ac_generation" | "net_export" = "ac_generation",
) {
    return answer("PlantForecastOutput", {
        date: FORECAST_DATE,
        timezone: region.timezone,
        freshness: "fresh",
        issue: {
            slot_at: "2026-12-21T05:40:00Z",
            issued_at: "2026-12-21T05:45:00Z",
        },
        forecast_reasons: [],
        forecast_basis: {
            panel_capacity_mwp: 1.2,
            limit_mw: 1.0,
            limit_kind:
                measurementBasis === "ac_generation"
                    ? "inverter_capacity"
                    : "export_limit",
            measurement_basis: measurementBasis,
            history_from: "2026-06-01",
            history_through: "2026-12-20",
            meter_days: 150,
            simulated: false,
            configuration_assumed: null,
            latest_usable_production_day: latestUsableDay,
        },
        result: {
            complete: true,
            energy_mwh: 4.2,
            resolution_minutes: 60,
            intervals: [
                {
                    start: `${FORECAST_DATE}T08:00:00Z`,
                    end: `${FORECAST_DATE}T09:00:00Z`,
                    mean_power_mw: 2.1,
                    energy_mwh: 2.1,
                },
                {
                    start: `${FORECAST_DATE}T09:00:00Z`,
                    end: `${FORECAST_DATE}T10:00:00Z`,
                    mean_power_mw: 2.1,
                    energy_mwh: 2.1,
                },
            ],
        },
        retrospective: null,
    });
}

async function openForecast(page: Page) {
    await page.goto(`${plantPath}/forecast/?date=${FORECAST_DATE}`);
    await expect(
        page.getByRole("heading", {
            level: 2,
            name: /Generation forecast|Üretim tahmini/,
        }),
    ).toBeVisible();
}

async function savedForecastHtml(
    language: "en" | "tr",
    latestUsableDay: string | null,
) {
    const database = savedDatabase({
        records: {
            holder: {
                user: 1,
                language,
                session: "s1",
                active: true,
                confirmedAt: Date.parse(NOW),
                removal: "a".repeat(32),
                retryAt: null,
            },
            plants: [
                {
                    tenant: 1,
                    site: 10,
                    plant: 100,
                    name: "Roof Plant",
                    workspace: "Sunfield Energy",
                    timezone: region.timezone,
                    readOn: "2026-12-21",
                    displayUnits: defaultDisplayUnits,
                    openedAt: Date.parse(NOW),
                    attemptedAt: Date.parse(NOW),
                    refreshedAt: Date.parse(NOW),
                },
            ],
            days: [
                {
                    tenant: 1,
                    site: 10,
                    plant: 100,
                    kind: "forecast",
                    date: FORECAST_DATE,
                    timezone: region.timezone,
                    freshness: "fresh",
                    stale_reason: null,
                    unavailable_reason: null,
                    rule: "latest",
                    issue: {
                        slot_at: "2026-12-21T05:40:00Z",
                        issued_at: "2026-12-21T05:45:00Z",
                    },
                    updated_at: null,
                    total_mwh: 4.2,
                    partial: false,
                    affected: null,
                    assumed_state: null,
                    forecast_basis: {
                        panel_capacity_mwp: 1.2,
                        limit_mw: 1.0,
                        limit_kind: "inverter_capacity",
                        measurement_basis: "ac_generation",
                        history_from: "2026-06-01",
                        history_through: "2026-12-20",
                        meter_days: 150,
                        simulated: false,
                        configuration_assumed: null,
                        latest_usable_production_day: latestUsableDay,
                    },
                    rows: [
                        {
                            start: `${FORECAST_DATE}T08:00:00Z`,
                            end: `${FORECAST_DATE}T09:00:00Z`,
                            mwh: 2.1,
                            affected_mwh: null,
                        },
                    ],
                },
            ],
        },
    });
    const worker = loadScript(WORKER, {
        database,
        now: Date.parse(NOW),
    });
    const { answer: response } = await worker.navigate({
        url: `${SCOPE}w/1/plants/10/forecast/?date=${FORECAST_DATE}`,
    });
    expect(response).toBeDefined();
    return response!.text();
}

test("latest usable production staleness threshold is strictly greater than 5 days", () => {
    expect(LATEST_USABLE_PRODUCTION_WARNING_DAYS).toBe(5);
    expect(isLatestUsableProductionStale("2026-12-22", "2026-12-20")).toBe(
        false,
    );
    expect(isLatestUsableProductionStale("2026-12-22", "2026-12-17")).toBe(
        false,
    );
    expect(isLatestUsableProductionStale("2026-12-22", "2026-12-16")).toBe(
        true,
    );
    expect(isLatestUsableProductionStale("2026-12-22", null)).toBe(false);
    expect(isLatestUsableProductionStale("2026-12-22", "2026-02-30")).toBe(
        false,
    );
});

test("recent production shows a plain fine line in EN and TR and keeps exact 5-day boundary calm", async ({
    page,
}) => {
    for (const [language, latestDay, expectedPrefix] of [
        ["en", "2026-12-17", "Latest usable production:"],
        ["tr", "2026-12-19", "Son kullanılabilir üretim:"],
    ] as const) {
        await setupApp(page, { language });
        await page.route(
            `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/forecast/**`,
            (route) =>
                route.fulfill({
                    json: forecastWithLatestProduction(latestDay),
                }),
        );
        await openForecast(page);
        const line = page.locator('[data-latest-usable-production="current"]');
        await expect(line).toBeVisible();
        await expect(line).toContainText(expectedPrefix);
        await expect(
            page.locator('[data-latest-usable-production="warning"]'),
        ).toHaveCount(0);
    }
});

test("stale production shows warning notice with import link for file-plant admins and hides link for viewers and metered plants", async ({
    page,
}) => {
    // Workspace admin on file-upload plant (TR)
    await setupApp(page, {
        role: "admin",
        language: "tr",
        measurementBasis: "ac_generation",
        marketCode: null,
    });
    await page.route(
        `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/forecast/**`,
        (route) =>
            route.fulfill({ json: forecastWithLatestProduction("2026-12-01") }),
    );
    await page.setViewportSize({ width: 390, height: 844 });
    await openForecast(page);
    const trWarning = page.locator('[data-latest-usable-production="warning"]');
    await expect(trWarning).toBeVisible();
    await expect(trWarning).toContainText("Son kullanılabilir üretim:");
    await expect(trWarning).toContainText(
        "Yeni üretim verisi gelene kadar tahmin santralin kendi verisiyle düzeltilemiyor.",
    );
    const trLink = trWarning.getByRole("link", { name: "Dosya içe aktar" });
    await expect(trLink).toBeVisible();
    await expect(trLink).toHaveAttribute(
        "href",
        `/app/w/1/plants/${region.id}/production/#production-import`,
    );
    await expect(
        page.locator('[data-latest-usable-production="current"]'),
    ).toHaveCount(0);
    const overflow = await page.evaluate(
        () =>
            document.documentElement.scrollWidth -
            document.documentElement.clientWidth,
    );
    expect(overflow).toBeLessThanOrEqual(0);

    // Viewer on file-upload plant (EN) -> no import link
    await setupApp(page, {
        role: "viewer",
        language: "en",
        measurementBasis: "ac_generation",
        marketCode: null,
    });
    await page.route(
        `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/forecast/**`,
        (route) =>
            route.fulfill({ json: forecastWithLatestProduction("2026-12-16") }),
    );
    await openForecast(page);
    const viewerWarning = page.locator(
        '[data-latest-usable-production="warning"]',
    );
    await expect(viewerWarning).toBeVisible();
    await expect(viewerWarning).toContainText("Latest usable production:");
    await expect(viewerWarning).toContainText(
        "Until new production data arrives, the forecast cannot be corrected by the plant's own data.",
    );
    await expect(viewerWarning.getByRole("link")).toHaveCount(0);

    // Workspace admin on market-connected plant -> no import link
    await setupApp(page, {
        role: "admin",
        language: "en",
        measurementBasis: "net_export",
        marketCode: {
            code: "40W000000000001A",
            registered_name: "Sunfield SPP",
        },
    });
    await page.route(
        `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/forecast/**`,
        (route) =>
            route.fulfill({
                json: forecastWithLatestProduction("2026-12-01", "net_export"),
            }),
    );
    await openForecast(page);
    const meteredWarning = page.locator(
        '[data-latest-usable-production="warning"]',
    );
    await expect(meteredWarning).toBeVisible();
    await expect(meteredWarning.getByRole("link")).toHaveCount(0);
});

test("missing latest usable production day omits both line and notice", async ({
    page,
}) => {
    await setupApp(page, { language: "en" });
    await page.route(
        `**/api/tenants/1/regions/${region.id}/plants/${plant.id}/forecast/**`,
        (route) => route.fulfill({ json: forecastWithLatestProduction(null) }),
    );
    await openForecast(page);
    await expect(
        page.locator('[data-latest-usable-production="current"]'),
    ).toHaveCount(0);
    await expect(
        page.locator('[data-latest-usable-production="warning"]'),
    ).toHaveCount(0);
});

test("saved offline forecast renders recent line and stale warning in EN and TR", async () => {
    const enFresh = await savedForecastHtml("en", "2026-12-19");
    expect(enFresh).toContain("Latest usable production: December 19, 2026");
    expect(enFresh).not.toContain(
        "Until new production data arrives, the forecast cannot be corrected by the plant's own data.",
    );

    const enStale = await savedForecastHtml("en", "2026-12-01");
    expect(enStale).toContain("Latest usable production: December 1, 2026");
    expect(enStale).toContain(
        "Until new production data arrives, the forecast cannot be corrected by the plant's own data.",
    );

    const trStale = await savedForecastHtml("tr", "2026-12-01");
    expect(trStale).toContain("Son kullanılabilir üretim:");
    expect(trStale).toContain(
        "Yeni üretim verisi gelene kadar tahmin santralin kendi verisiyle düzeltilemiyor.",
    );

    const missing = await savedForecastHtml("en", null);
    expect(missing).not.toContain("Latest usable production:");
});

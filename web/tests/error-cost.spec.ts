import type { Page } from "@playwright/test";
import type { components } from "../src/lib/schema";
import {
    formatWholeTl,
    shiftMonth,
    wholeTl,
} from "../src/features/forecast/error-cost-format";
import { plantAddress, routes } from "../src/lib/routes";
import { plantPath } from "./support/forecast-series";
import { expect, test } from "./support/test";
import {
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";

type ErrorCostOutput = components["schemas"]["ErrorCostOutput"];
type ErrorCostDay = components["schemas"]["DayErrorCostOutput"];
type ErrorCostHour = components["schemas"]["HourErrorCostOutput"];

const errorCostUrl = `${plantPath}/production/?view=error-cost&month=2026-11`;

function makeHour(
    startHour: number,
    overrides: Partial<ErrorCostHour> = {},
): ErrorCostHour {
    const start = `2026-11-30T${String(startHour - 3).padStart(2, "0")}:00:00Z`;
    const end = `2026-11-30T${String(startHour - 2).padStart(2, "0")}:00:00Z`;
    return {
        start,
        end,
        group: "compared",
        outage: false,
        reason: null,
        actual_energy_mwh: 9,
        planned_energy_mwh: 10,
        forecast_energy_mwh: 9.5,
        ptf: "2000.00",
        smf: "2500.00",
        direction: "short",
        plan_imbalance_tl: "650.00",
        plan_kupst_tl: "25.00",
        forecast_imbalance_tl: "325.00",
        forecast_kupst_tl: "0.00",
        provisional_production: false,
        imbalance_open: false,
        ...overrides,
    };
}

function planCosts(hours: number, imbalance_tl: string, kupst_tl: string) {
    return {
        imbalance_tl,
        kupst_tl,
        imbalance_hours: hours,
        kupst_hours: hours,
        kupst_lower_bound: false,
    };
}

function makeDay(
    date: string,
    overrides: Partial<ErrorCostDay> = {},
): ErrorCostDay {
    return {
        date,
        compared_basis: "settled",
        excluded_basis: "none",
        compared_hours: 10,
        outage_hours: 0,
        no_forecast_hours: 0,
        not_calculated_hours: 0,
        not_calculated_by_reason: {},
        compared_plan: planCosts(10, "3208.00", "540.00"),
        compared_forecast: { imbalance_tl: "2322.00", kupst_tl: "410.00" },
        compared_difference: { imbalance_tl: "-886.00", kupst_tl: "-130.00" },
        no_forecast_plan: null,
        compared_plan_imbalance_open: false,
        compared_forecast_imbalance_open: false,
        no_forecast_imbalance_open: false,
        forecast_slot_at: "2026-11-29T05:40:00Z",
        forecast_calculated_afterwards: true,
        provisional_production: false,
        hours: [
            makeHour(10),
            makeHour(11, {
                actual_energy_mwh: 12,
                planned_energy_mwh: 10,
                forecast_energy_mwh: 11.2,
                ptf: "1800.00",
                smf: "1200.00",
                direction: "surplus",
                plan_imbalance_tl: "1344.00",
                plan_kupst_tl: "108.00",
                forecast_imbalance_tl: "537.60",
                forecast_kupst_tl: "0.00",
            }),
            makeHour(12, {
                outage: true,
                group: "no_forecast",
                actual_energy_mwh: 4,
                planned_energy_mwh: 10,
                forecast_energy_mwh: 4,
                plan_imbalance_tl: "3900.00",
                plan_kupst_tl: "650.00",
                forecast_imbalance_tl: null,
                forecast_kupst_tl: null,
            }),
        ],
        ...overrides,
    };
}

function baseErrorCost(
    overrides: Partial<ErrorCostOutput> = {},
): ErrorCostOutput {
    return {
        tenant_id: 1,
        workspace_name: tenantRow.name,
        region_id: region.id,
        plant_id: plant.id,
        timezone: "Europe/Istanbul",
        month: "2026-11",
        start_date: "2026-11-01",
        end_date: "2026-11-30",
        month_end: "2026-11-30",
        is_partial_month: false,
        evaluated_at: "2026-12-05T09:00:00Z",
        display_units: plant.display_units,
        quarter_hour_unsupported: false,
        rates_missing_all: false,
        plan_mode: "paired",
        kupst_plan: "first",
        production_basis: "provisional",
        compared_basis: "provisional",
        excluded_basis: "provisional",
        compared_billing: overrides.billing_segments ?? [
            {
                seller: "aggregator",
                seller_other: null,
                from_day: "2026-11-01",
                to_day: "2026-11-30",
            },
        ],
        excluded_billing: [
            {
                seller: "aggregator",
                seller_other: null,
                from_day: "2026-11-01",
                to_day: "2026-11-30",
            },
        ],
        compared_hours: 226,
        compared_days: 20,
        calculated_afterwards_days: 20,
        compared_plan: planCosts(226, "99860.00", "22972.00"),
        compared_forecast: { imbalance_tl: "79337.00", kupst_tl: "18050.00" },
        compared_difference: {
            imbalance_tl: "-20523.00",
            kupst_tl: "-4922.00",
        },
        outage_hours: 0,
        no_forecast_hours: 120,
        no_forecast_plan: planCosts(120, "86155.00", "15457.00"),
        not_calculated_hours: 0,
        not_calculated_by_reason: {},
        billing_segments: [
            {
                seller: "aggregator",
                seller_other: null,
                from_day: "2026-11-01",
                to_day: "2026-11-30",
            },
        ],
        has_fixed_support: true,
        compared_plan_imbalance_open: false,
        compared_forecast_imbalance_open: false,
        no_forecast_imbalance_open: false,
        any_rate_not_final: false,
        fault_surcharge_segments: [
            {
                threshold: 30,
                increase_percent: 60,
                from_day: "2026-11-01",
                to_day: "2026-11-30",
            },
        ],
        rates_used: [
            {
                code: "kupst.tolerance.licensed",
                title: "Licensed solar · tolerance",
                unit: "ratio",
                value: "0.08",
                from_day: "2026-11-01",
                to_day: "2026-11-30",
                decision_first_day: "2026-11-01",
                decision_title: "14907 sayılı Kurul Kararı",
                article: "Madde 2 ve 3",
                gazette_url:
                    "https://www.resmigazete.gov.tr/eskiler/2026/10/20261019-9.pdf",
                is_final: true,
            },
        ],
        days: [
            makeDay("2026-11-27", {
                compared_plan: planCosts(10, "5130.00", "820.00"),
                compared_forecast: {
                    imbalance_tl: "6813.00",
                    kupst_tl: "950.00",
                },
                compared_difference: {
                    imbalance_tl: "1683.00",
                    kupst_tl: "130.00",
                },
            }),
            makeDay("2026-11-30"),
        ],
        ...overrides,
    };
}

function licensedPlant(
    overrides: Partial<components["schemas"]["PlantOutput"]> = {},
) {
    return {
        ...plant,
        regime: {
            revision: 1,
            rows: [
                {
                    entry: 1,
                    first_day: "2025-01-01",
                    state: "current" as const,
                    licence_kind: "licensed" as const,
                    licence_power_mwe: 20,
                    connection_power_mw: null,
                    seller: "aggregator" as const,
                    seller_other: null,
                    scheme: "yekdem" as const,
                    scheme_ends_on: "2030-12-31",
                    purchase_start: null,
                    grid_level: null,
                    feeds_consumer_at_connection_point: null,
                    field_sources: {},
                    warnings: [],
                },
            ],
        },
        ...overrides,
    };
}

test("whole-TL half-up rounding, diffs, negative gains, and month routes", () => {
    expect(wholeTl("99860.49")).toBe(99860);
    expect(wholeTl("99860.50")).toBe(99861);
    expect(wholeTl("-12.50")).toBe(-13);
    expect(wholeTl("-0.10")).toBe(0);
    // Finding 6: 80.50 vs 80.49 is 0.01 TL -> rounds to 0 (Same), never 1 TL less
    expect(formatWholeTl(-650, "tr")).toBe("−650 TL");
    expect(shiftMonth("2026-01", -1)).toBe("2025-12");
    expect(shiftMonth("2026-12", 1)).toBe("2027-01");

    const url = routes.plant(1, 11, "production", {
        view: "error-cost",
        month: "2026-11",
        day: "2026-11-30",
    });
    expect(url).toBe(
        "/app/w/1/plants/11/production/?view=error-cost&day=2026-11-30&month=2026-11",
    );
    expect(
        plantAddress(
            "production",
            new URLSearchParams("view=error-cost&month=2026-11&day=2026-11-30"),
        ),
    ).toEqual({ view: "error-cost", month: "2026-11", day: "2026-11-30" });
});

async function serveMonth(
    page: Page,
    data: ErrorCostOutput,
    language: "tr" | "en" = "tr",
) {
    const plantRow = licensedPlant();
    const account = await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language },
        }),
    );
    await page.route("**/api/tenants/1/regions/11/plants/", (route) =>
        route.fulfill({ json: paged([plantRow]) }),
    );
    await page.route("**/error-cost/*", (route) =>
        route.fulfill({ json: data }),
    );
}

test("month and day views render cleanly at 390 px and 1280 px in Turkish and English", async ({
    page,
}) => {
    const data = baseErrorCost();
    await serveMonth(page, data);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(errorCostUrl);
    const estimate = page.locator(".error-cost-card");
    for (const label of [
        "Kasım 2026",
        "20 gün",
        "226 saat",
        "Geçici üretim",
        "Model tahmini.",
        "Satış yerine ilk KGÜP",
        "KÜPST · İlk KGÜP",
        "toplayıcınız",
        "20.523 TL daha az",
        "4.922 TL daha az",
    ]) {
        await expect(estimate).toContainText(label);
    }
    await expect(estimate).not.toContainText("120 saat");
    await expect(page.getByText("99.860 TL")).toBeVisible();
    await expect(page.getByText("20.523 TL daha az")).toBeVisible();
    await expect(page.getByText("4.922 TL daha az")).toBeVisible();
    await expect(
        page.getByText("Tahminsiz 120 saat için yalnız KGÜP"),
    ).toBeVisible();
    const overflowMonth = await page.evaluate(
        () => document.documentElement.scrollWidth > window.innerWidth,
    );
    expect(overflowMonth).toBe(false);

    await page.setViewportSize({ width: 1280, height: 844 });
    const lines = await page
        .locator(".error-cost-excluded-list li")
        .first()
        .locator(":scope > *")
        .evaluateAll((nodes) =>
            nodes.map((node) => node.getBoundingClientRect().toJSON()),
        );
    expect(lines).toHaveLength(3);
    for (let i = 1; i < lines.length; i++)
        expect(lines[i].top).toBeGreaterThanOrEqual(lines[i - 1].bottom);
    await page.setViewportSize({ width: 390, height: 844 });

    // Switch metric to KÜPST and open a day
    await page.getByRole("button", { name: "KÜPST" }).click();
    await expect(page.getByText("130 TL daha az")).toBeVisible();
    const open = page.getByRole("button", { name: /30 Kasım/ });
    await open.focus();
    await open.press("Enter");
    const dayHeading = page.getByRole("heading", {
        level: 2,
        name: /30 Kasım 2026/,
    });
    await expect(dayHeading).toBeVisible();
    // Coordinator item 1: month title & Excel vanish while day is open; only 1 arrow pair
    await expect(page.getByRole("button", { name: "Excel" })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Önceki ay" })).toHaveCount(
        0,
    );
    // Coordinator item 2: focused day heading has no visible outline
    const outlineStyle = await dayHeading.evaluate(
        (el) => getComputedStyle(el).outlineStyle,
    );
    expect(outlineStyle).toBe("none");
    const overflowDay = await page.evaluate(
        () => document.documentElement.scrollWidth > window.innerWidth,
    );
    expect(overflowDay).toBe(false);
    await page.getByRole("button", { name: "Aya dön" }).click();
    await expect(page.getByText("99.860 TL")).toBeVisible();
    await expect(page.getByRole("button", { name: "Excel" })).toBeVisible();
});

test("outage marks never double the plan-only charge", async ({ page }) => {
    const data = baseErrorCost({
        days: [
            {
                date: "2026-11-28",
                compared_basis: "none",
                excluded_basis: "settled",
                compared_hours: 0,
                outage_hours: 1,
                no_forecast_hours: 10,
                not_calculated_hours: 0,
                not_calculated_by_reason: {},
                compared_plan: null,
                compared_forecast: null,
                compared_difference: null,
                compared_plan_imbalance_open: false,
                compared_forecast_imbalance_open: false,
                no_forecast_imbalance_open: false,
                no_forecast_plan: planCosts(10, "6500.00", "500.00"),
                forecast_slot_at: null,
                forecast_calculated_afterwards: false,
                provisional_production: false,
                hours: [],
            },
        ],
    });
    const account = await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "tr" },
        }),
    );
    await page.route("**/api/tenants/1/regions/11/plants/", (route) =>
        route.fulfill({ json: paged([licensedPlant()]) }),
    );
    await page.route("**/error-cost/*", (route) =>
        route.fulfill({ json: data }),
    );
    await page.goto(errorCostUrl);
    await expect(
        page.getByRole("button", { name: /Kesinti.*Yalnız KGÜP.*6\.500 TL/ }),
    ).toBeVisible();
});

test("ours dearer, nothing to compare, and no plan states render without false savings", async ({
    page,
}) => {
    const plantRow = licensedPlant();
    const screensDir = process.env.ERROR_COST_SCREENS_DIR;

    const states: { name: string; data: ErrorCostOutput; openDay?: boolean }[] =
        [
            { name: "month", data: baseErrorCost() },
            { name: "day", data: baseErrorCost(), openDay: true },
            {
                name: "ours-dearer",
                data: baseErrorCost({
                    month: "2026-12",
                    start_date: "2026-12-01",
                    end_date: "2026-12-26",
                    month_end: "2026-12-31",
                    is_partial_month: true,
                    compared_hours: 286,
                    compared_days: 26,
                    calculated_afterwards_days: 0,
                    compared_plan: planCosts(286, "239129.00", "39589.00"),
                    compared_forecast: {
                        imbalance_tl: "287735.00",
                        kupst_tl: "42609.00",
                    },
                    compared_difference: {
                        imbalance_tl: "48606.00",
                        kupst_tl: "3020.00",
                    },
                    no_forecast_hours: 0,
                    no_forecast_plan: null,
                    billing_segments: [
                        {
                            seller: "self",
                            seller_other: null,
                            from_day: "2026-12-01",
                            to_day: "2026-12-26",
                        },
                    ],
                    days: [
                        makeDay("2026-12-26", {
                            compared_plan: planCosts(10, "9100.00", "1400.00"),
                            compared_forecast: {
                                imbalance_tl: "11200.00",
                                kupst_tl: "1620.00",
                            },
                            compared_difference: {
                                imbalance_tl: "2100.00",
                                kupst_tl: "220.00",
                            },
                            forecast_calculated_afterwards: false,
                        }),
                    ],
                }),
            },
            {
                name: "nothing-to-compare",
                data: baseErrorCost({
                    compared_hours: 0,
                    compared_days: 0,
                    calculated_afterwards_days: 0,
                    compared_plan: null,
                    compared_forecast: null,
                    compared_difference: null,
                    outage_hours: 330,
                    no_forecast_hours: 0,
                    no_forecast_plan: null,
                    days: [
                        makeDay("2026-11-30", {
                            compared_hours: 0,
                            outage_hours: 11,
                            compared_plan: null,
                            compared_forecast: null,
                            compared_difference: null,
                        }),
                    ],
                }),
            },
            {
                name: "no-plan",
                data: baseErrorCost({
                    plan_mode: "no_plan",
                    production_basis: "none",
                    compared_hours: 0,
                    compared_days: 0,
                    calculated_afterwards_days: 0,
                    compared_plan: null,
                    compared_forecast: null,
                    compared_difference: null,
                    outage_hours: 0,
                    no_forecast_hours: 0,
                    no_forecast_plan: null,
                    not_calculated_hours: 310,
                    not_calculated_by_reason: { missing_plan: 310 },
                    days: [],
                }),
            },
        ];

    const languages = screensDir ? (["tr", "en"] as const) : (["en"] as const);
    const widths = screensDir ? ([390, 1280] as const) : ([1280] as const);

    const account = await mockApi(page);
    await page.route("**/api/tenants/1/regions/11/plants/", (route) =>
        route.fulfill({ json: paged([plantRow]) }),
    );

    for (const language of languages) {
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language },
            }),
        );
        for (const state of states) {
            await page.route("**/error-cost/*", (route) =>
                route.fulfill({ json: state.data }),
            );
            for (const width of widths) {
                await page.setViewportSize({
                    width,
                    height: width === 390 ? 844 : 800,
                });
                const url = `${plantPath}/production/?view=error-cost&month=${state.data.month}${
                    state.openDay ? "&day=2026-11-30" : ""
                }`;
                await page.goto(url);
                if (state.name === "ours-dearer") {
                    await expect(
                        page.getByText(
                            language === "tr"
                                ? "48.606 TL daha fazla"
                                : "48,606 TL more",
                        ),
                    ).toBeVisible();
                } else if (state.name === "nothing-to-compare") {
                    await expect(
                        page.getByText(
                            language === "tr"
                                ? "Bu ayda karşılaştırılacak saat yok."
                                : "No hours to compare in this month.",
                        ),
                    ).toBeVisible();
                } else if (state.name === "no-plan") {
                    await expect(
                        page.getByText(
                            language === "tr"
                                ? "Bu ay için plan kaydı yok."
                                : "No production plan recorded for this month.",
                        ),
                    ).toBeVisible();
                    // Coordinator item 4: no-plan month shows ONLY the notice
                    await expect(
                        page.getByRole("button", { name: "Excel" }),
                    ).toHaveCount(0);
                    await expect(
                        page.getByText(
                            language === "tr"
                                ? "Hesap nasıl yapıldı"
                                : "How it was calculated",
                        ),
                    ).toHaveCount(0);
                    await expect(
                        page.getByText(
                            language === "tr"
                                ? /toplayıcınıza yazılır/
                                : /billed to your aggregator/,
                        ),
                    ).toHaveCount(0);
                } else if (state.openDay) {
                    await expect(
                        page.getByRole("heading", { level: 2, name: /2026/ }),
                    ).toBeVisible();
                    await expect(
                        page.getByRole("button", { name: "Excel" }),
                    ).toHaveCount(0);
                } else {
                    await expect(
                        page.getByText(
                            language === "tr" ? "99.860 TL" : "99,860 TL",
                        ),
                    ).toBeVisible();
                }
                const overflow = await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth >
                        window.innerWidth,
                );
                expect(overflow).toBe(false);
                if (screensDir) {
                    await page.screenshot({
                        path: `${screensDir}/${state.name}-${language}-${width}.png`,
                        fullPage: true,
                    });
                }
            }
        }
    }
});

test("error-cost view is hidden for unlicensed and storage plants", async ({
    page,
}) => {
    const unlicensed = licensedPlant({
        regime: {
            revision: 1,
            rows: [
                {
                    entry: 1,
                    first_day: "2025-01-01",
                    state: "current",
                    licence_kind: "unlicensed",
                    licence_power_mwe: null,
                    connection_power_mw: 1,
                    seller: "incumbent_supplier",
                    seller_other: null,
                    scheme: "unlicensed_purchase",
                    scheme_ends_on: null,
                    support_price: null,
                    support_price_unit: null,
                    purchase_start: "2020-01-01",
                    grid_level: "distribution",
                    feeds_consumer_at_connection_point: true,
                    field_sources: {},
                    warnings: [],
                },
            ],
        },
    });
    const account = await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "tr" },
        }),
    );
    await page.route("**/api/tenants/1/regions/11/plants/", (route) =>
        route.fulfill({ json: paged([unlicensed]) }),
    );
    await page.goto(`${plantPath}/production/`);
    await expect(
        page.getByRole("button", { name: "Hata maliyeti" }),
    ).toHaveCount(0);
});

test("excel download, month and day navigation, metric switch, and day edge hours", async ({
    page,
}) => {
    const account = await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "en" },
        }),
    );
    await page.route("**/api/tenants/1/regions/11/plants/", (route) =>
        route.fulfill({ json: paged([licensedPlant()]) }),
    );
    const seenMonths: string[] = [];
    const baseData = baseErrorCost({
        is_partial_month: true,
        calculated_afterwards_days: 1,
        not_calculated_hours: 2,
        not_calculated_by_reason: { curtailed: 1, missing_price: 1 },
        outage_hours: 1,
        days: [
            makeDay("2026-11-28", {
                compared_hours: 1,
                compared_plan: planCosts(1, "80.50", "20.00"),
                compared_forecast: { imbalance_tl: "80.49", kupst_tl: "20.00" },
                compared_difference: {
                    imbalance_tl: "-0.01",
                    kupst_tl: "0.00",
                },
                forecast_calculated_afterwards: false,
                hours: [],
            }),
            makeDay("2026-11-29", {
                compared_hours: 0,
                outage_hours: 1,
                compared_plan: null,
                compared_forecast: null,
                compared_difference: null,
                forecast_calculated_afterwards: false,
                hours: [
                    makeHour(10, {
                        outage: true,
                        group: "no_forecast",
                        forecast_imbalance_tl: null,
                        forecast_kupst_tl: null,
                    }),
                ],
            }),
            makeDay("2026-11-30", {
                compared_hours: 1,
                outage_hours: 1,
                no_forecast_hours: 1,
                not_calculated_hours: 2,
                not_calculated_by_reason: { curtailed: 1, missing_price: 1 },
                compared_plan: planCosts(1, "650.00", "25.00"),
                compared_forecast: { imbalance_tl: "325.00", kupst_tl: "0.00" },
                compared_difference: {
                    imbalance_tl: "-325.00",
                    kupst_tl: "-25.00",
                },
                no_forecast_plan: planCosts(1, "500.00", "50.00"),
                hours: [
                    makeHour(10),
                    makeHour(11, {
                        outage: true,
                        group: "no_forecast",
                        actual_energy_mwh: 4,
                        forecast_energy_mwh: null,
                        direction: "balanced",
                        plan_imbalance_tl: "1000.00",
                        plan_kupst_tl: "100.00",
                        forecast_imbalance_tl: null,
                        forecast_kupst_tl: null,
                    }),
                    makeHour(12, {
                        group: "no_forecast",
                        actual_energy_mwh: 8,
                        forecast_energy_mwh: null,
                        direction: "surplus",
                        plan_imbalance_tl: "500.00",
                        plan_kupst_tl: "50.00",
                        forecast_imbalance_tl: null,
                        forecast_kupst_tl: null,
                    }),
                    makeHour(13, {
                        group: "not_calculated",
                        reason: "curtailed",
                        actual_energy_mwh: 3,
                        plan_imbalance_tl: null,
                        plan_kupst_tl: null,
                        forecast_imbalance_tl: null,
                        forecast_kupst_tl: null,
                    }),
                    makeHour(14, {
                        group: "not_calculated",
                        reason: null,
                        actual_energy_mwh: null,
                        planned_energy_mwh: null,
                        forecast_energy_mwh: null,
                        ptf: null,
                        smf: null,
                        direction: null,
                        plan_imbalance_tl: null,
                        plan_kupst_tl: null,
                        forecast_imbalance_tl: null,
                        forecast_kupst_tl: null,
                    }),
                ],
            }),
        ],
    });
    await page.route(
        (url) => url.pathname.endsWith("/plants/21/error-cost/"),
        (route) => {
            const month =
                new URL(route.request().url()).searchParams.get("month") ??
                "2026-11";
            seenMonths.push(month);
            if (month === "2026-10") {
                return route.fulfill({
                    status: 400,
                    json: {
                        code: "invalid_input",
                        message: "Invalid month",
                        fields: { month: "Invalid month" },
                    },
                });
            }
            return route.fulfill({ json: baseData });
        },
    );
    let exportCalls = 0;
    await page.route("**/plants/21/error-cost/export/**", (route) => {
        exportCalls += 1;
        if (exportCalls === 1) {
            return route.fulfill({
                status: 200,
                headers: {
                    "content-type":
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    "content-disposition":
                        'attachment; filename="east-array-2026-11-error-cost.xlsx"',
                },
                body: Buffer.from("PK\x03\x04"),
            });
        }
        return route.fulfill({
            status: 500,
            json: { code: "internal_error", detail: "Export unavailable" },
        });
    });

    await page.setViewportSize({ width: 1280, height: 800 });
    await page.goto(`${plantPath}/production/?view=error-cost&month=2026-11`);
    await expect(page.getByText("Same")).toBeVisible();
    await expect(page.locator(".error-cost-card")).toContainText(
        "Model forecast on 1 day, KGÜP forecast on the rest.",
    );
    await page.locator(".error-cost-how summary").click();
    await expect(page.locator(".error-cost-how")).toContainText(
        "Model forecast: What would our model have forecast that day? Calculated with the previous day's weather forecasts.",
    );
    await expect(page.getByText("Curtailed in 1 hours")).toBeVisible();

    await page.getByRole("button", { name: "Excel" }).click();
    await expect(page.getByRole("status")).toContainText(/started/i);
    await page.getByRole("button", { name: "Excel" }).click();
    await expect(page.locator(".error-cost-export-error")).toBeVisible();

    await page.getByRole("button", { name: "KÜPST", exact: true }).click();
    await expect(
        page.getByRole("button", { name: "KÜPST", exact: true }),
    ).toHaveAttribute("aria-pressed", "true");
    await page.getByRole("button", { name: "Imbalance", exact: true }).click();

    await page.getByRole("button", { name: /November 30/ }).click();
    await expect(page.getByRole("heading", { name: /30, 2026/ })).toBeVisible();
    await expect(
        page
            .getByRole("table")
            .getByText("No forecast", { exact: true })
            .first(),
    ).toBeVisible();
    await expect(
        page.getByRole("table").getByText("Curtailed", { exact: true }),
    ).toBeVisible();
    await page.getByRole("button", { name: /Previous day/i }).click();
    await expect(page.getByRole("heading", { name: /29, 2026/ })).toBeVisible();
    await page.getByRole("button", { name: /Next day/i }).click();
    await expect(page.getByRole("heading", { name: /30, 2026/ })).toBeVisible();
    await page.getByRole("button", { name: "Back to month" }).click();
    await expect(page.getByRole("button", { name: "Excel" })).toBeVisible();

    await page.getByRole("button", { name: /Previous month/i }).click();
    await expect.poll(() => seenMonths.includes("2026-10")).toBe(true);
    await expect(page).not.toHaveURL(/month=2026-10/);
});

test("error-cost renders unsupported, missing-rate, billing, and multi-rate states", async ({
    page,
}) => {
    const account = await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "en" },
        }),
    );
    await page.route("**/api/tenants/1/regions/11/plants/", (route) =>
        route.fulfill({ json: paged([licensedPlant()]) }),
    );
    const byMonth: Record<string, ErrorCostOutput> = {
        "2026-11": baseErrorCost({
            month: "2026-11",
            quarter_hour_unsupported: true,
        }),
        "2026-10": baseErrorCost({
            month: "2026-10",
            rates_missing_all: true,
        }),
        "2026-09": baseErrorCost({
            month: "2026-09",
            start_date: "2026-09-01",
            end_date: "2026-09-30",
            production_basis: "settled",
            plan_mode: "unpublished_2027",
            compared_plan_imbalance_open: false,
            compared_forecast_imbalance_open: true,
            compared_plan: null,
            compared_difference: null,
            excluded_basis: "none",
            excluded_billing: [],
            no_forecast_hours: 0,
            no_forecast_plan: null,
            has_fixed_support: true,
            fault_surcharge_segments: [
                {
                    threshold: 4,
                    increase_percent: 60,
                    from_day: "2026-09-01",
                    to_day: "2026-09-19",
                },
                {
                    threshold: 4,
                    increase_percent: 33,
                    from_day: "2026-09-20",
                    to_day: "2026-09-30",
                },
            ],
            billing_segments: [
                {
                    seller: "self",
                    seller_other: null,
                    from_day: "2026-09-01",
                    to_day: "2026-09-15",
                },
                {
                    seller: "other",
                    seller_other: "Partner Co",
                    from_day: "2026-09-16",
                    to_day: "2026-09-30",
                },
            ],
            rates_used: [
                {
                    code: "imbalance.formula",
                    title: "Formula",
                    value: "stepped",
                    unit: "choice",
                    from_day: "2026-09-01",
                    to_day: "2026-09-15",
                    decision_first_day: "2026-09-01",
                    decision_title: "Decision A",
                    gazette_url: "https://example.com/a",
                    article: "",
                    is_final: false,
                },
                {
                    code: "imbalance.formula",
                    title: "Formula plain",
                    value: "plain",
                    unit: "choice",
                    from_day: "2026-09-16",
                    to_day: "2026-09-30",
                    decision_first_day: "2026-09-16",
                    decision_title: "Decision B",
                    gazette_url: "https://example.com/b",
                    article: "Art 2",
                    is_final: true,
                },
                {
                    code: "kupst.priceFloor",
                    title: "Floor",
                    value: "750",
                    unit: "TL/MWh",
                    from_day: "2026-09-01",
                    to_day: "2026-09-30",
                    decision_first_day: "2026-09-01",
                    decision_title: "Decision A",
                    gazette_url: "https://example.com/a",
                    article: "Art 3",
                    is_final: true,
                },
                {
                    code: "kupst.manyFaults",
                    title: "Fault threshold",
                    value: "4",
                    unit: "count",
                    from_day: "2026-09-01",
                    to_day: "2026-09-30",
                    decision_first_day: "2026-09-01",
                    decision_title: "Decision A",
                    gazette_url: "https://example.com/a",
                    article: "Art 4",
                    is_final: true,
                },
                {
                    code: "kupst.tolerance.licensed",
                    title: "Tolerance",
                    value: "0.08",
                    unit: "ratio",
                    from_day: "2026-09-01",
                    to_day: "2026-09-30",
                    decision_first_day: "2026-09-01",
                    decision_title: "Decision A",
                    gazette_url: "https://example.com/a",
                    article: "Art 5",
                    is_final: true,
                },
            ],
            days: [
                makeDay("2026-09-10"),
                makeDay("2026-09-11", {
                    compared_hours: 0,
                    not_calculated_hours: 1,
                    not_calculated_by_reason: { curtailed: 1 },
                    compared_plan: null,
                    compared_forecast: null,
                    compared_difference: null,
                    forecast_calculated_afterwards: false,
                    hours: [
                        makeHour(10, {
                            group: "not_calculated",
                            reason: "curtailed",
                            actual_energy_mwh: 3,
                            planned_energy_mwh: null,
                            plan_imbalance_tl: null,
                            plan_kupst_tl: null,
                            forecast_imbalance_tl: null,
                            forecast_kupst_tl: null,
                        }),
                    ],
                }),
            ],
        }),
        "2026-08": baseErrorCost({
            month: "2026-08",
            billing_segments: [
                {
                    seller: "self",
                    seller_other: null,
                    from_day: "2026-08-01",
                    to_day: "2026-08-31",
                },
            ],
        }),
        "2026-07": baseErrorCost({
            month: "2026-07",
            billing_segments: [
                {
                    seller: "other",
                    seller_other: null,
                    from_day: "2026-07-01",
                    to_day: "2026-07-31",
                },
            ],
        }),
        "2026-06": baseErrorCost({
            month: "2026-06",
            billing_segments: [
                {
                    seller: "self",
                    seller_other: null,
                    from_day: "2026-06-01",
                    to_day: "2026-06-10",
                },
                {
                    seller: "aggregator",
                    seller_other: null,
                    from_day: "2026-06-11",
                    to_day: "2026-06-20",
                },
                {
                    seller: "other",
                    seller_other: null,
                    from_day: "2026-06-21",
                    to_day: "2026-06-21",
                },
            ],
        }),
    };
    await page.route(
        (url) => url.pathname.endsWith("/plants/21/error-cost/"),
        (route) => {
            const month =
                new URL(route.request().url()).searchParams.get("month") ??
                "2026-11";
            return route.fulfill({
                json: byMonth[month] ?? byMonth["2026-11"],
            });
        },
    );

    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(`${plantPath}/production/?view=error-cost&month=2026-11`);
    await expect(
        page.getByText("Calculations for this period are not available yet."),
    ).toBeVisible();
    await expect(page.getByRole("button", { name: "Excel" })).toHaveCount(0);

    await page.getByRole("button", { name: "Previous month" }).click();
    await expect(
        page.getByText(
            "Market rates for this period have not been announced yet.",
        ),
    ).toBeVisible();

    await page.getByRole("button", { name: "Previous month" }).click();
    await expect(page.getByText(/Partner Co/)).toBeVisible();
    await page.getByText("How it was calculated").click();
    await expect(page.getByText("750 TL/MWh")).toBeVisible();
    await expect(page.getByText("8%")).toBeVisible();
    await expect(page.getByText(/60%/)).toBeVisible();
    await expect(page.getByText(/33%/)).toBeVisible();

    await page.getByRole("button", { name: "Previous month" }).click();
    await expect(page.getByText(/balancing group/i)).toBeVisible();

    await page.getByRole("button", { name: "Previous month" }).click();
    await expect(
        page.locator(".error-cost-card").getByText(/depends on your contract/i),
    ).toBeVisible();

    await page.getByRole("button", { name: "Previous month" }).click();
    await expect(page.getByText(/June 10/)).toBeVisible();

    await expect(page.locator(".error-cost-card")).toContainText(
        "June 21: your counterparty",
    );
    await expect(page.locator(".error-cost-card")).not.toContainText(
        "June 21–June 21",
    );

    // Also exercise Next month button
    await page.getByRole("button", { name: "Next month" }).click();
    await expect(
        page.locator(".error-cost-card").getByText(/depends on your contract/i),
    ).toBeVisible();
});

test("a January open hour keeps the published prices and marks its amounts", async ({
    page,
}) => {
    const day = "2027-01-01";
    const price = {
        direction: "surplus" as const,
        ptf: "7500.00",
        smf: "6000.00",
        forecast_energy_mwh: 8,
        plan_kupst_tl: "75.00",
    };
    const hours = [
        makeHour(12, {
            ...price,
            imbalance_open: true,
            plan_imbalance_tl: "611.25",
            forecast_imbalance_tl: "1860.00",
            forecast_kupst_tl: "135.00",
        }),
        makeHour(13, {
            ...price,
            actual_energy_mwh: 11,
            plan_imbalance_tl: "1860.00",
            forecast_imbalance_tl: "5580.00",
            forecast_kupst_tl: "885.00",
        }),
    ].map((hour) => ({
        ...hour,
        start: hour.start.replace("2026-11-30", day),
        end: hour.end.replace("2026-11-30", day),
    }));
    const totals = {
        compared_hours: 2,
        compared_plan_imbalance_open: false,
        compared_forecast_imbalance_open: true,
        compared_plan: planCosts(2, "1860.00", "75.00"),
        compared_forecast: { imbalance_tl: "5580.00", kupst_tl: "885.00" },
        compared_difference: { imbalance_tl: "3720.00", kupst_tl: "810.00" },
    };
    const data = baseErrorCost({
        ...totals,
        month: "2027-01",
        start_date: day,
        end_date: day,
        month_end: "2027-01-31",
        compared_days: 1,
        is_partial_month: true,
        days: [makeDay(day, { ...totals, hours })],
    });
    await serveMonth(page, data);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(errorCostUrl.replace("2026-11", "2027-01"));
    await page
        .getByRole("button", { name: /1 Ocak/ })
        .first()
        .click();
    const reason = "kesinleşmedi";
    const card = page.locator("details").filter({ hasText: reason }).last();
    await card.locator("summary").click();
    for (const text of ["7.500,00", "6.000,00", "75", "135"])
        await expect(card).toContainText(text);
    await expect(page.locator(".error-cost-mobile-hours")).toContainText(
        "1.860",
    );
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBe(390);
    await page.setViewportSize({ width: 1280, height: 900 });
    const row = page.getByRole("row").filter({ hasText: reason });
    await expect(row).toBeVisible();
    for (const text of ["7.500,00", "6.000,00", "75", "135"])
        await expect(row).toContainText(text);
    await expect(page.locator(".error-cost-desktop-hours")).toContainText(
        "1.860",
    );
});

test("one plan-only hour is counted in the singular", async ({ page }) => {
    await serveMonth(page, baseErrorCost({ no_forecast_hours: 1 }), "en");
    await page.goto(errorCostUrl);
    await expect(page.locator(".error-cost-excluded-list")).toContainText(
        "Plan only for 1 hour without a forecast",
    );
});

for (const language of ["en", "tr"] as const) {
    test(`unpublished plan keeps unpriced hours separate in ${language}`, async ({
        page,
    }) => {
        const tr = language === "tr";
        const first = "2027-01-01";
        const second = "2027-01-02";
        const seller = {
            seller: "self" as const,
            seller_other: null,
            from_day: first,
            to_day: first,
        };
        const forecast = { imbalance_tl: "3575.00", kupst_tl: "0.00" };
        const noPlan = {
            compared_plan: null,
            compared_difference: null,
            no_forecast_plan: null,
            excluded_basis: "none" as const,
            forecast_calculated_afterwards: false,
        };
        const hours = (day: string) =>
            Array.from({ length: 11 }, (_, index) => {
                const compared = day === first;
                const hour = makeHour(index + 7, {
                    group: compared ? "compared" : "no_forecast",
                    planned_energy_mwh: null,
                    plan_imbalance_tl: null,
                    plan_kupst_tl: null,
                    forecast_energy_mwh: compared ? 9.5 : null,
                    forecast_imbalance_tl: compared ? "325.00" : null,
                    forecast_kupst_tl: compared ? "0.00" : null,
                    provisional_production: true,
                });
                return {
                    ...hour,
                    start: hour.start.replace("2026-11-30", day),
                    end: hour.end.replace("2026-11-30", day),
                };
            });
        await serveMonth(
            page,
            baseErrorCost({
                ...noPlan,
                month: "2027-01",
                start_date: first,
                end_date: "2027-01-03",
                month_end: "2027-01-31",
                evaluated_at: "2027-01-04T10:00:00Z",
                is_partial_month: true,
                plan_mode: "unpublished_2027",
                billing_segments: [{ ...seller, to_day: "2027-01-03" }],
                compared_billing: [seller],
                excluded_billing: [],
                rates_used: [],
                fault_surcharge_segments: [],
                compared_days: 1,
                compared_hours: 11,
                compared_forecast: forecast,
                calculated_afterwards_days: 0,
                no_forecast_hours: 11,
                days: [
                    makeDay(first, {
                        ...noPlan,
                        compared_basis: "provisional",
                        compared_hours: 11,
                        compared_forecast: forecast,
                        forecast_slot_at: "2026-12-31T05:40:00Z",
                        hours: hours(first),
                    }),
                    makeDay(second, {
                        ...noPlan,
                        compared_basis: "none",
                        compared_hours: 0,
                        compared_forecast: null,
                        no_forecast_hours: 11,
                        forecast_slot_at: null,
                        hours: hours(second),
                    }),
                ],
            }),
            language,
        );
        await page.goto(errorCostUrl.replace("2026-11", "2027-01"));
        const warning = tr
            ? "Bu dönem için ilk plan yayımlanmıyor."
            : "First plans are not published for this period.";
        const excluded = page.locator(".error-cost-excluded-list");
        const check = async () => {
            await expect(
                page.getByText(warning, { exact: false }),
            ).toBeVisible();
            await expect
                .soft(excluded)
                .toHaveText(
                    tr ? "Tahminsiz 11 saat" : "11 hours without a forecast",
                );
        };
        await expect(page.locator(".error-cost-card")).toContainText(
            tr ? "3.575 TL" : "3,575 TL",
        );
        await check();
        await page
            .getByRole("button", { name: tr ? /2 Ocak/ : /January 2/ })
            .click();
        await expect(page.locator(".error-cost-card")).toHaveCount(0);
        await check();
    });
}

for (const lang of ["tr", "en"] as const) {
    test(`last KGÜP shows partial hours and pooled charges in ${lang}`, async ({
        page,
    }) => {
        const tr = lang === "tr";
        const data = baseErrorCost({
            kupst_plan: "last",
            compared_plan: {
                ...planCosts(226, "99860.00", "22972.00"),
                kupst_hours: 94,
                kupst_lower_bound: true,
            },
            compared_difference: { imbalance_tl: "-20523.00", kupst_tl: null },
            no_forecast_plan: {
                ...planCosts(120, "86155.00", "0.00"),
                kupst_hours: 0,
                kupst_tl: null,
            },
            days: [
                makeDay("2026-11-30", {
                    compared_plan: {
                        ...planCosts(10, "3208.00", "540.00"),
                        kupst_lower_bound: true,
                    },
                    compared_difference: {
                        imbalance_tl: "-886.00",
                        kupst_tl: null,
                    },
                    hours: [makeHour(10, { final_plan_mwh: 0 })],
                }),
            ],
        });
        await serveMonth(page, data, lang);
        await page.goto(errorCostUrl);
        for (const width of [1280, 390]) {
            await page.setViewportSize({ width, height: 844 });
            const card = page
                .locator(".error-cost-figures")
                .filter({ hasText: "KÜPST" });
            await expect(card).toContainText(tr ? "Son KGÜP" : "Last KGÜP");
            await expect(card).toContainText(
                tr ? "94 / 226 saat" : "94 / 226 hours",
            );
            await expect(card).toContainText(
                tr ? "En az 22.972 TL" : "At least 22,972 TL",
            );
            await expect(card.locator(".error-cost-row-diff")).toHaveCount(0);
            await expect(
                page.locator(".error-cost-excluded-list"),
            ).not.toContainText(/\b0 TL/);
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBe(width);
        }
        await page.getByRole("button", { name: "KÜPST", exact: true }).click();
        const day = page.locator(".error-cost-day-row");
        await expect(day).toContainText(
            tr ? "En az 540 TL" : "At least 540 TL",
        );
        await day.click();
        await page.locator(".error-cost-hour-summary").click();
        await expect(page.locator(".error-cost-hour-details")).toContainText(
            tr ? "Son KGÜP" : "Last KGÜP",
        );
    });
}

test("a first plan alone keeps imbalance while last KGÜP is pending", async ({
    page,
}) => {
    const priced = {
        compared_hours: 10,
        compared_plan_imbalance_open: true,
        compared_plan: {
            ...planCosts(10, "3208", "0"),
            kupst_tl: null,
            kupst_hours: 0,
        },
        compared_forecast: { imbalance_tl: "2322", kupst_tl: null },
        compared_difference: { imbalance_tl: "-886", kupst_tl: null },
        no_forecast_hours: 1,
        no_forecast_imbalance_open: true,
        no_forecast_plan: {
            ...planCosts(1, "611", "0"),
            kupst_tl: null,
            kupst_hours: 0,
        },
    };
    await serveMonth(
        page,
        baseErrorCost({
            ...priced,
            month: "2027-01",
            start_date: "2027-01-01",
            end_date: "2027-01-02",
            month_end: "2027-01-31",
            is_partial_month: true,
            kupst_plan: "last",
            compared_days: 1,
            calculated_afterwards_days: 1,
            days: [makeDay("2027-01-02", { ...priced, hours: [] })],
        }),
        "en",
    );
    await page.goto(errorCostUrl.replace("2026-11", "2027-01"));
    await expect(
        page.locator(".error-cost-day-coverage .error-cost-open"),
    ).toBeVisible();
    await expect(
        page.locator(".error-cost-excluded .error-cost-open"),
    ).toBeVisible();
    const card = page
        .locator(".error-cost-figures")
        .filter({ hasText: "KÜPST" });
    await expect(card).toContainText("0 / 10 hours");
    await expect(card).not.toContainText("TL");
    await expect(page.locator(".error-cost-card")).toContainText("3,208 TL");
    await page.getByRole("button", { name: "KÜPST", exact: true }).click();
    await expect(page.locator(".error-cost-day-row")).toContainText(
        "0 compared hours",
    );
    await expect(page.locator(".error-cost-day-status")).toHaveText(
        "Not calculated",
    );
});

function supportedMonth(loss: components["schemas"]["SupportLossOutput"]) {
    const day = makeDay("2026-11-30", {
        compared_hours: 1,
        forecast_calculated_afterwards: false,
        forecast_slot_at: "2026-11-29T12:15:00Z",
        compared_plan: planCosts(1, "1212", "14"),
        compared_forecast: { imbalance_tl: "1212", kupst_tl: "54" },
        compared_difference: { imbalance_tl: "0", kupst_tl: "40" },
        support_loss: loss,
        hours: [
            makeHour(12, {
                actual_energy_mwh: 9,
                planned_energy_mwh: 7,
                final_plan_mwh: loss.not_calculated_by_reason.missing_final
                    ? null
                    : 8,
                forecast_energy_mwh: 7,
                ptf: "500.00",
                smf: "0.00",
                direction: "surplus",
                plan_imbalance_tl: "1212",
                forecast_imbalance_tl: "1212",
                plan_kupst_tl: "14",
                forecast_kupst_tl: "54",
                support_loss: loss,
            }),
        ],
    });
    return baseErrorCost({
        kupst_plan: "last",
        compared_hours: 1,
        compared_days: 1,
        calculated_afterwards_days: 0,
        no_forecast_hours: 0,
        no_forecast_plan: null,
        compared_basis: "settled",
        compared_plan: day.compared_plan,
        compared_forecast: day.compared_forecast,
        compared_difference: day.compared_difference,
        support_billing: baseErrorCost().compared_billing,
        support_loss: loss,
        days: [day],
    });
}

const loss = {
    total_tl: "5510",
    priced_hours: 1,
    hours: 1,
    plan_tl: "5510",
    forecast_tl: "11020",
    difference_tl: "5510",
    plan_only_hours: 0,
    plan_only_tl: null,
    plan_mwh: 1,
    candidate_mwh: null,
    lower_bound: false,
    provisional: false,
    not_calculated_by_reason: {},
};

for (const language of ["tr", "en"] as const) {
    test(`lost support keeps the larger forecast at both widths in ${language}`, async ({
        page,
    }) => {
        const tr = language === "tr";
        const label = tr ? "Kaybedilen destek" : "Lost support";
        const more = tr ? "5.510 TL daha fazla" : "5,510 TL more";
        await serveMonth(page, supportedMonth(loss), language);
        await page.goto(errorCostUrl);
        for (const width of [1280, 390]) {
            await page.setViewportSize({ width, height: 900 });
            const amounts = page
                .locator(".error-cost-figures")
                .filter({ hasText: label });
            await expect(amounts).toContainText(more);
            await expect(amounts).toContainText(tr ? "11.020 TL" : "11,020 TL");
            await page
                .getByRole("button", { name: label, exact: true })
                .click();
            const row = page.getByRole("button", {
                name: tr ? /30 Kasım/ : /November 30/,
            });
            await expect(row).toContainText(more);
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBe(width);
            await row.click();
            await expect(
                page.getByRole("heading", { level: 2, name: /2026/ }),
            ).toBeVisible();
            await expect(amounts).toContainText(more);
            const hours = page.locator(
                width === 390
                    ? ".error-cost-mobile-hours"
                    : ".error-cost-desktop-hours",
            );
            await expect(hours).toContainText(more);
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBe(width);
            await page
                .getByRole("button", { name: tr ? "Aya dön" : "Back to month" })
                .click();
        }
    });
}

test("an editor can enter the price for potential excess", async ({ page }) => {
    await serveMonth(
        page,
        supportedMonth({
            ...loss,
            hours: 0,
            total_tl: null,
            priced_hours: 0,
            plan_tl: null,
            forecast_tl: null,
            difference_tl: null,
            plan_mwh: null,
            candidate_mwh: 1.5,
            not_calculated_by_reason: { missing_support_price: 1 },
        }),
    );
    await page.goto(errorCostUrl);
    await expect(
        page.getByRole("link", { name: "Destek fiyatını girin" }),
    ).toHaveAttribute("href", /settings.*sales/);
    await expect(page.getByText(/1,5 MWh/)).toBeVisible();
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Workspace", role: "viewer" }),
            ]),
        }),
    );
    await page.reload();
    await expect(page.getByText(/1,5 MWh/)).toBeVisible();
    await expect(
        page.getByRole("link", { name: "Destek fiyatını girin" }),
    ).toHaveCount(0);
});

test("pooled support shows only the lower bound in Turkish", async ({
    page,
}) => {
    const data = supportedMonth({
        ...loss,
        lower_bound: true,
        forecast_tl: null,
        difference_tl: null,
    });
    await serveMonth(page, data);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(errorCostUrl);
    const support = page.locator(".error-cost-support");
    await expect(support).toContainText("En az 5.510 TL");
    await expect(support).not.toContainText("Tahmini fark");
    await expect(support).not.toContainText("15.30 tahmini");
    await page.getByRole("button", { name: "Kaybedilen destek" }).click();
    await expect(page.getByRole("button", { name: /30 Kasım/ })).toContainText(
        "En az 5.510 TL",
    );
});

test("the first plan never prices missing final hours", async ({ page }) => {
    const data = supportedMonth({
        ...loss,
        hours: 0,
        total_tl: null,
        priced_hours: 0,
        plan_tl: null,
        forecast_tl: null,
        difference_tl: null,
        plan_mwh: null,
        not_calculated_by_reason: { missing_final: 1 },
    });
    data.kupst_plan = "first";
    await serveMonth(page, data);
    await page.goto(errorCostUrl);
    const support = page.locator(".error-cost-support");
    await expect(support).toContainText("Hesaplanmadı");
    await expect(support).toContainText("Son KGÜP eksik · 1 saat");
    await expect(support).not.toContainText(" TL");
});

function mixedCoverage(priced: boolean) {
    const unknown = {
        ...loss,
        hours: 0,
        priced_hours: 0,
        total_tl: null,
        plan_tl: null,
        forecast_tl: null,
        difference_tl: null,
        plan_mwh: null,
        candidate_mwh: 1,
        not_calculated_by_reason: { missing_support_price: 1 },
    };
    const data = supportedMonth(priced ? loss : unknown);
    const day = data.days[0];
    if (!day) throw new Error("Expected one day");
    const zero = {
        ...loss,
        plan_tl: "0",
        forecast_tl: "0",
        difference_tl: "0",
        total_tl: "0",
        plan_mwh: 0,
    };
    day.hours.push(
        makeHour(13, {
            planned_energy_mwh: 9,
            final_plan_mwh: 9,
            forecast_energy_mwh: 9,
            plan_imbalance_tl: "0",
            plan_kupst_tl: "0",
            forecast_imbalance_tl: "0",
            forecast_kupst_tl: "0",
            support_loss: priced ? zero : { ...unknown, candidate_mwh: 0 },
        }),
    );
    day.compared_hours = data.compared_hours = 2;
    day.compared_plan = data.compared_plan = planCosts(2, "1212", "14");
    day.support_loss = priced
        ? { ...loss, hours: 2, priced_hours: 2 }
        : {
              ...unknown,
              not_calculated_by_reason: { missing_support_price: 2 },
          };
    const alone = priced
        ? {
              ...loss,
              hours: 0,
              priced_hours: 1,
              plan_only_hours: 1,
              plan_only_tl: "16530",
              total_tl: "16530",
              plan_mwh: 3,
              plan_tl: null,
              forecast_tl: null,
              difference_tl: null,
          }
        : { ...unknown, candidate_mwh: 3 };
    data.days.unshift(
        makeDay("2026-11-12", { support_pending: true }),
        makeDay("2026-11-13", {
            compared_hours: 0,
            compared_plan: null,
            compared_forecast: null,
            compared_difference: null,
            no_forecast_hours: 1,
            no_forecast_plan: planCosts(1, "365", "54"),
            excluded_basis: "settled",
            support_loss: alone,
            hours: [
                makeHour(12, {
                    start: "2026-11-13T09:00:00Z",
                    end: "2026-11-13T10:00:00Z",
                    group: "no_forecast",
                    final_plan_mwh: 6,
                    forecast_energy_mwh: null,
                    forecast_kupst_tl: null,
                    forecast_imbalance_tl: null,
                    support_loss: alone,
                    ptf: "500",
                    smf: "0",
                    direction: "surplus",
                }),
            ],
        }),
    );
    data.support_loss = priced
        ? {
              ...loss,
              hours: 2,
              priced_hours: 3,
              plan_only_hours: 1,
              plan_only_tl: "16530",
              total_tl: "22040",
              plan_mwh: 4,
          }
        : {
              ...unknown,
              candidate_mwh: 4,
              not_calculated_by_reason: { missing_support_price: 3 },
          };
    data.no_forecast_hours = 1;
    data.no_forecast_plan = planCosts(1, "365", "54");
    data.excluded_basis = "settled";
    return data;
}

for (const priced of [true, false]) {
    test(`support totals and daily coverage with price ${priced}`, async ({
        page,
    }) => {
        await serveMonth(page, mixedCoverage(priced));
        await page.goto(errorCostUrl);
        const card = page.locator(".error-cost-support");
        await expect(card).toBeVisible();
        await page.getByRole("button", { name: "Kaybedilen destek" }).click();
        for (const width of [1280, 390]) {
            await page.setViewportSize({ width, height: 900 });
            await expect(card.getByRole("heading").first()).toContainText(
                /13.*30 Kasım/,
            );
            await expect(page.getByText(/toplayıcınız/)).toHaveCount(1);
            await expect(page.getByText(/Uzlaştırma üretimiyle/)).toHaveCount(
                1,
            );
            await expect(
                page.getByRole("button", { name: /12 Kasım/ }),
            ).toHaveCount(0);
            const alone = page.getByRole("button", { name: /13 Kasım/ });
            await expect(alone).not.toContainText(
                /Tahmin yok|Karşılaştırılan 0 saat/,
            );
            if (priced) {
                await expect(
                    card.locator(".error-cost-support-total"),
                ).toContainText(/22.040 TL.*4 MWh.*3 saat/);
                await expect(card).toContainText(
                    /Karşılaştırılan 2 saat.*5.510 TL.*Tahmin.*11.020 TL/,
                );
                await expect(card).not.toContainText(/15.30|16.530 TL/);
                await expect(
                    alone.locator(".error-cost-day-val"),
                ).toContainText("16.530 TL");
            } else {
                await expect(card).toContainText(
                    "Desteği kesilen üretim · 4 MWh",
                );
                await expect(
                    card.getByRole("link", { name: "Destek fiyatını girin" }),
                ).toBeVisible();
                await expect(
                    page.locator(".error-cost-days-header"),
                ).not.toContainText("Tahmini fark");
                await expect(alone).toContainText("3 MWh");
            }
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBe(width);
            await page.getByRole("button", { name: /30 Kasım/ }).click();
            const hours = page.locator(
                width === 390
                    ? ".error-cost-mobile-hours"
                    : ".error-cost-desktop-hours",
            );
            await expect(hours).toContainText("Desteği kesilen · 1 MWh");
            await expect(
                page.getByText("30 Kasım 2026", { exact: true }),
            ).toHaveCount(1);
            if (priced) {
                await expect(
                    hours.locator(".error-cost-hour-support").last(),
                ).toHaveText("0 TL");
            }
            await page.getByRole("button", { name: "Aya dön" }).click();
        }
    });
}

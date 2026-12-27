import type { components } from "../src/lib/schema";
import {
    formatWholeTl,
    shiftMonth,
    sumWholeTl,
    wholeTl,
    wholeTlDiff,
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
        ...overrides,
    };
}

function makeDay(
    date: string,
    overrides: Partial<ErrorCostDay> = {},
): ErrorCostDay {
    return {
        date,
        compared_hours: 10,
        outage_hours: 0,
        no_forecast_hours: 0,
        not_calculated_hours: 0,
        not_calculated_by_reason: {},
        compared_plan: { imbalance_tl: "3208.00", kupst_tl: "540.00" },
        compared_forecast: { imbalance_tl: "2322.00", kupst_tl: "410.00" },
        compared_difference: { imbalance_tl: "-886.00", kupst_tl: "-130.00" },
        outage_plan: null,
        no_forecast_plan: null,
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
                group: "outage",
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
        production_basis: "provisional",
        compared_hours: 226,
        compared_days: 20,
        calculated_afterwards_days: 20,
        compared_plan: { imbalance_tl: "99860.00", kupst_tl: "22972.00" },
        compared_forecast: { imbalance_tl: "79337.00", kupst_tl: "18050.00" },
        compared_difference: {
            imbalance_tl: "-20523.00",
            kupst_tl: "-4922.00",
        },
        outage_hours: 0,
        outage_plan: null,
        no_forecast_hours: 120,
        no_forecast_plan: { imbalance_tl: "86155.00", kupst_tl: "15457.00" },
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
        imbalance_not_final_year: null,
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
                compared_plan: { imbalance_tl: "5130.00", kupst_tl: "820.00" },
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
    expect(wholeTlDiff("99860.00", "79337.00")).toBe(-20523);
    expect(wholeTlDiff("239129.00", "287735.00")).toBe(48606);
    // Finding 6: 80.50 vs 80.49 is 0.01 TL -> rounds to 0 (Same), never 1 TL less
    expect(wholeTlDiff("80.50", "80.49")).toBe(0);
    expect(wholeTlDiff("80.50", "80.49", "-0.01")).toBe(0);
    expect(sumWholeTl(["6500.00", "6500.00"])).toBe(13000);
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

test("month and day views render cleanly at 390 px and 1280 px in Turkish and English", async ({
    page,
}) => {
    const data = baseErrorCost();
    const plantRow = licensedPlant();
    const account = await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "tr" },
        }),
    );
    await page.route("**/api/tenants/1/regions/11/plants/", (route) =>
        route.fulfill({ json: paged([plantRow]) }),
    );
    await page.route("**/error-cost/*", (route) =>
        route.fulfill({ json: data }),
    );

    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(errorCostUrl);
    await expect(page.getByText("99.860 TL")).toBeVisible();
    await expect(page.getByText("20.523 TL daha az")).toBeVisible();
    await expect(page.getByText("4.922 TL daha az")).toBeVisible();
    await expect(page.getByText("Tahmini olmayan 120 saat")).toBeVisible();
    const overflowMonth = await page.evaluate(
        () => document.documentElement.scrollWidth > window.innerWidth,
    );
    expect(overflowMonth).toBe(false);

    // Switch metric to KÜPST and open a day
    await page.getByRole("button", { name: "KÜPST" }).click();
    await expect(page.getByText("130 TL daha az")).toBeVisible();
    await page.getByRole("button", { name: /30 Kasım/ }).click();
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

test("mixed non-compared day sums both outage and no-forecast charges", async ({
    page,
}) => {
    const data = baseErrorCost({
        days: [
            {
                date: "2026-11-28",
                compared_hours: 0,
                outage_hours: 1,
                no_forecast_hours: 10,
                not_calculated_hours: 0,
                not_calculated_by_reason: {},
                compared_plan: null,
                compared_forecast: null,
                compared_difference: null,
                outage_plan: { imbalance_tl: "6500.00", kupst_tl: "500.00" },
                no_forecast_plan: {
                    imbalance_tl: "6500.00",
                    kupst_tl: "500.00",
                },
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
        page.getByText(/Kesinti ve tahmin yok.*13\.000 TL/),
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
                    compared_plan: {
                        imbalance_tl: "239129.00",
                        kupst_tl: "39589.00",
                    },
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
                            compared_plan: {
                                imbalance_tl: "9100.00",
                                kupst_tl: "1400.00",
                            },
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
                    outage_plan: {
                        imbalance_tl: "2583309.00",
                        kupst_tl: "391225.00",
                    },
                    no_forecast_hours: 0,
                    no_forecast_plan: null,
                    days: [
                        makeDay("2026-11-30", {
                            compared_hours: 0,
                            outage_hours: 11,
                            compared_plan: null,
                            compared_forecast: null,
                            compared_difference: null,
                            outage_plan: {
                                imbalance_tl: "86110.00",
                                kupst_tl: "13040.00",
                            },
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
                    outage_plan: null,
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

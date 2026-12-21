import { serveImport } from "./support/plant-screens";
import { readFile } from "node:fs/promises";
import Papa from "papaparse";
import type { components } from "../src/lib/schema";
import { errorBody } from "./support/errors";
import { forecastIssue } from "./support/forecast-series";
import { nativeProductionHistory } from "./support/native-production";
import { expect, instant, test, type Page } from "./support/test";
import {
    accountWith,
    answer,
    defaultRowLayout,
    licensed100MwUnits,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
    unlicensed30KwUnits,
    unlicensed800KwUnits,
    type Mock,
} from "./support/workspace";

type Schemas = components["schemas"];
type Language = "en" | "tr";

const ROOF_800_PLANT: Mock<Schemas["PlantOutput"]> = {
    ...plant,
    id: 21,
    name: "Roof 800 kW",
    display_units: unlicensed800KwUnits,
    parameters: {
        inverter_capacity_mw: 0.7,
        measurement_basis: "ac_generation",
        mounting_type: "fixed",
        forecast_reasons: [],
        production_start: "2026-01-01",
    },
    capacity: {
        revision: 2,
        rows: [
            {
                ...defaultRowLayout,
                entry: 1,
                first_day: "2026-01-01",
                state: "current",
                dc_capacity_mw: 0.8,
                export_limit_mw: 0.6,
                inverter_capacity_mw: 0.7,
                inverter_station_count: null,
            },
        ],
    },
    regime: {
        revision: 1,
        rows: [
            {
                entry: 1,
                first_day: "2026-01-01",
                state: "current",
                licence_kind: "unlicensed",
                licence_power_mwe: null,
                licence_power_mwm: null,
                connection_power_mw: 0.6,
                seller: "incumbent_supplier",
                aggregator_name: null,
                aggregator_code: null,
                seller_other: null,
                imbalance_cost_share_pct: null,
                seller_fee_per_mwh: null,
                seller_fee_currency: null,
                scheme: "unlicensed_purchase",
                scheme_other: null,
                scheme_version: null,
                has_scheme_addition: null,
                scheme_addition: null,
                scheme_ends_on: null,
                call_letter_reference: null,
                call_letter_date: null,
                connection_agreement_date: null,
                acceptance_date: null,
                purchase_start: "2026-01-01",
                grid_level: "distribution",
                feeds_consumer_at_connection_point: true,
                consumption_sites: [],
                field_sources: { grid_level: "assumed" },
                warnings: [],
            },
        ],
    },
};

const ROOF_30_PLANT: Mock<Schemas["PlantOutput"]> = {
    ...ROOF_800_PLANT,
    id: 22,
    name: "Roof 30 kW",
    display_units: unlicensed30KwUnits,
    parameters: {
        ...ROOF_800_PLANT.parameters!,
        inverter_capacity_mw: 0.025,
    },
    capacity: {
        revision: 2,
        rows: [
            {
                ...defaultRowLayout,
                entry: 1,
                first_day: "2026-01-01",
                state: "current",
                dc_capacity_mw: 0.03,
                export_limit_mw: 0.025,
                inverter_capacity_mw: 0.025,
                inverter_station_count: null,
            },
        ],
    },
};

function makeForecastPayload(
    date: string,
    totalMwh: number,
    peakPowerMw: number,
    affected?: { totalMwh: number; peakPowerMw: number },
) {
    return {
        ...answer("PlantForecastOutput", {
            date,
            timezone: "Europe/Istanbul",
            freshness: "fresh",
            issue: forecastIssue,
            selection: {
                mode: "auto",
                rule: "latest",
                forecast_id: 1,
                options: [
                    {
                        forecast_id: 1,
                        fetched_at: forecastIssue.issued_at,
                        slot_at: forecastIssue.slot_at,
                    },
                ],
            },
            result: {
                complete: true,
                energy_mwh: totalMwh,
                resolution_minutes: 60,
                intervals: [
                    {
                        start: `${date}T08:00:00Z`,
                        end: `${date}T09:00:00Z`,
                        energy_mwh: peakPowerMw,
                        mean_power_mw: peakPowerMw,
                    },
                    {
                        start: `${date}T09:00:00Z`,
                        end: `${date}T10:00:00Z`,
                        energy_mwh: peakPowerMw * 0.5,
                        mean_power_mw: peakPowerMw * 0.5,
                    },
                ],
            },
            outage_scenario: affected
                ? {
                      status: "estimated",
                      result: {
                          complete: true,
                          energy_mwh: affected.totalMwh,
                          resolution_minutes: 60,
                          intervals: [
                              {
                                  start: `${date}T08:00:00Z`,
                                  end: `${date}T09:00:00Z`,
                                  energy_mwh: affected.peakPowerMw,
                                  mean_power_mw: affected.peakPowerMw,
                              },
                              {
                                  start: `${date}T09:00:00Z`,
                                  end: `${date}T10:00:00Z`,
                                  energy_mwh: affected.peakPowerMw * 0.5,
                                  mean_power_mw: affected.peakPowerMw * 0.5,
                              },
                          ],
                      },
                  }
                : null,
        }),
        retrospective: null,
    };
}

async function setupPlantApi(
    page: Page,
    {
        currentPlant = ROOF_800_PLANT,
        language = "en",
        role = "admin",
        getPlant,
    }: {
        currentPlant?: Mock<Schemas["PlantOutput"]>;
        language?: Language;
        role?: "admin" | "viewer";
        getPlant?: () => Mock<Schemas["PlantOutput"]>;
    } = {},
) {
    let sitesReads = 0;
    await page.addInitScript((lang) => {
        document.cookie = `pyracast_lang=${lang}; path=/`;
    }, language);
    await mockApi(page, {
        account: { current: accountWith({ email: "operator@example.test" }) },
    });
    const resolvePlant = () => (getPlant ? getPlant() : currentPlant);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: {
                ...sessionIdentity({
                    user: accountWith({ email: "operator@example.test" }).user,
                    tag: "tag-a",
                }),
                language,
            },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([tenantRow({ id: 1, name: "Sunfield Energy", role })]),
        }),
    );
    await page.route("**/api/tenants/1/sites/", (route) => {
        sitesReads += 1;
        const p = resolvePlant();
        return route.fulfill({
            json: answer(
                "PaginatedSiteOutputList",
                paged([
                    {
                        ...region,
                        id: 11,
                        name: p.name,
                        status: "approved",
                        plant: p,
                        reminder: null,
                    },
                ]),
            ),
        });
    });
    await page.route("**/api/tenants/1/regions/11/plants/", (route) => {
        const p = resolvePlant();
        return route.fulfill({
            json: answer("PaginatedPlantOutputList", paged([p])),
        });
    });
    return {
        sitesReads: () => sitesReads,
    };
}

async function triggerPoll(page: Page, getCount: () => number) {
    const before = getCount();
    await page.clock.fastForward(60_000);
    await page.evaluate(() => {
        window.dispatchEvent(new Event("visibilitychange"));
    });
    await expect.poll(getCount).toBeGreaterThan(before);
}

const MATRIX = [
    { language: "en", width: 1280, height: 800 },
    { language: "en", width: 390, height: 844 },
    { language: "tr", width: 1280, height: 800 },
    { language: "tr", width: 390, height: 844 },
] as const;

async function expectNoHorizontalOverflow(page: Page) {
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        ),
    ).toBe(true);
}

for (const { language, width, height } of MATRIX) {
    const tr = language === "tr";

    test(`P7 portfolio, forecast and CSV download render 800 kW unlicensed plant in kWp/kWh/kW (${language}, ${width}px)`, async ({
        page,
    }) => {
        await page.setViewportSize({ width, height });
        await setupPlantApi(page, { language });
        await page.route("**/api/**/forecast/**", (route) =>
            route.fulfill({
                json: makeForecastPayload("2026-11-11", 3.4567, 0.6424),
            }),
        );

        await page.goto("/app/w/1/");
        await expect(page.getByText("800\u00a0kWp")).toBeVisible();
        await expectNoHorizontalOverflow(page);
        await page.getByRole("button", { name: /Roof 800 kW/ }).click();

        await expect(
            page.getByText(tr ? "3.457\u00a0kWh" : "3,457\u00a0kWh"),
        ).toBeVisible();
        await expect(
            page.getByText(tr ? "Ortalama güç (kW)" : "Average power (kW)"),
        ).toBeVisible();
        const table = page.getByRole("table", {
            name: tr ? "Saatlik değerler" : "Hourly values",
        });
        await expect(table).toContainText("kWh");
        await expect(table).toContainText("642");
        await expect(table).not.toContainText("MWh");
        await expectNoHorizontalOverflow(page);

        const [download] = await Promise.all([
            page.waitForEvent("download"),
            page
                .getByRole("button", {
                    name: tr ? "CSV indir" : "Download CSV",
                })
                .click(),
        ]);
        const csv = Papa.parse<string[]>(
            await readFile(await download.path(), "utf8"),
            { skipEmptyLines: true },
        ).data;
        expect(csv[0]).toContain(tr ? "Tahmin (kWh)" : "Forecast (kWh)");
        expect(csv[0]).toContain(
            tr ? "Ortalama güç (kW)" : "Average power (kW)",
        );
        expect(csv[1]).toContain("642.4");
    });
}

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";

    test(`P7 30 kW unlicensed roof at 390 px renders peak chart bars at full height for normal and outage scenarios (${language}, D11)`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await setupPlantApi(page, { currentPlant: ROOF_30_PLANT, language });

        let scenario = false;
        await page.route("**/api/**/forecast/**", (route) => {
            const url = new URL(route.request().url());
            const date = url.searchParams.get("date") ?? "2026-11-11";
            return route.fulfill({
                json: scenario
                    ? makeForecastPayload(date, 0.13684, 0.02436, {
                          totalMwh: 0.06842,
                          peakPowerMw: 0.01218,
                      })
                    : makeForecastPayload(date, 0.13684, 0.02436),
            });
        });

        await page.goto("/app/w/1/plants/11/forecast/?date=2026-11-11");
        await expect(
            page.getByText(tr ? "136,8\u00a0kWh" : "136.8\u00a0kWh"),
        ).toBeVisible();
        await expect(
            page.getByText(tr ? "Ortalama güç (kW)" : "Average power (kW)"),
        ).toBeVisible();
        await expectNoHorizontalOverflow(page);
        const normalMaxHeight = await page.evaluate(() => {
            const bars = Array.from(
                document.querySelectorAll<HTMLElement>(".chart-column > div"),
            );
            return Math.max(
                ...bars.map((bar) =>
                    Number.parseFloat(bar.style.height || "0"),
                ),
            );
        });
        expect(normalMaxHeight).toBe(100);

        scenario = true;
        await page.goto("/app/w/1/plants/11/forecast/?date=2026-11-12");
        await expect(
            page.getByText(tr ? "68,4\u00a0kWh" : "68.4\u00a0kWh"),
        ).toBeVisible();
        const scenarioMaxHeight = await page.evaluate(() => {
            const bars = Array.from(
                document.querySelectorAll<HTMLElement>(".chart-column > div"),
            );
            return Math.max(
                ...bars.map((bar) =>
                    Number.parseFloat(bar.style.height || "0"),
                ),
            );
        });
        expect(scenarioMaxHeight).toBe(100);
    });
}

for (const { language, width, height } of MATRIX) {
    const tr = language === "tr";

    test(`P7 comparison distinguishes 4 kWh diffs (0.454/0.450 & 0.456/0.452) and multi-day 0.001 vs 0.004 MWh MAE (${language}, ${width}px, D3, D7)`, async ({
        page,
    }) => {
        await page.setViewportSize({ width, height });
        await setupPlantApi(page, { language });
        await page.route("**/api/**/performance/**", (route) =>
            route.fulfill({
                json: answer("PerformanceOutput", {
                    display_units: unlicensed800KwUnits,
                    plant_id: 21,
                    configuration_id: 31,
                    timezone: "Europe/Istanbul",
                    start_date: "2026-11-08",
                    end_date: "2026-11-09",
                    evaluated_at: "2026-11-10T10:00:00Z",
                    forecast_times: [],
                    forecast_time: null,
                    comparison_interval_minutes: 60,
                    requested_days: 2,
                    matched_days: 2,
                    daily_mae_mwh: 0.004,
                    matched_intervals: 4,
                    interval_mae_mw: 0.004,
                    plan_comparison: {
                        mode: "automatic",
                        source: "first_kgup",
                        availability: "available",
                        live_forecast_days: 2,
                        historical_forecast_days: 0,
                        historical_assumed_days: 0,
                        incompatible_plan_days: 0,
                        matched_hours: 4,
                        planned_hours: 4,
                        provisional_hours: 0,
                        compared_hour_days: 2,
                        forecast_closer_days: 2,
                        plan_closer_days: 0,
                        equal_days: 0,
                        compared_plan_days: 2,
                        forecast_hourly_mae_mwh: 0.004,
                        plan_hourly_mae_mwh: 0.008,
                        forecast_hourly_error_sum_mwh: 0.016,
                        plan_hourly_error_sum_mwh: 0.032,
                        forecast_daily_mae_mwh: 0.001,
                        plan_daily_mae_mwh: 0.004,
                        hourly_verdict: {
                            closer: "forecast",
                            margin_mwh: 0.004,
                            error_reduction_percent: 50,
                        },
                        hourly_total_verdict: {
                            closer: "forecast",
                            margin_mwh: 0.016,
                            error_reduction_percent: 50,
                        },
                        daily_verdict: {
                            closer: "forecast",
                            margin_mwh: 0.003,
                            error_reduction_percent: 75,
                        },
                        financial_scenario: null,
                    },
                    days: [
                        {
                            date: "2026-11-08",
                            status: "matched",
                            reason: null,
                            issue: forecastIssue,
                            forecast_slot_at: forecastIssue.slot_at,
                            comparison_interval_minutes: 60,
                            measured_energy_mwh: 0.454,
                            predicted_energy_mwh: 0.45,
                            error_mwh: -0.004,
                            provisional_production: "none",
                            matched_intervals: 2,
                            interval_mae_mw: 0.004,
                            plan_comparison: {
                                source: "first_kgup",
                                measurement_basis: "ac_generation",
                                measurement_basis_matches: true,
                                decision_at: forecastIssue.issued_at,
                                comparison_cutoff_at: forecastIssue.issued_at,
                                forecast_slot_at: forecastIssue.slot_at,
                                forecast_issued_at: forecastIssue.issued_at,
                                forecast_calculated_at: forecastIssue.issued_at,
                                forecast_configuration_assumed: false,
                                planned_hours: 2,
                                matched_hours: 2,
                                forecast_hourly_mae_mwh: 0.004,
                                plan_hourly_mae_mwh: 0.008,
                                planned_energy_mwh: 0.462,
                                plan_error_mwh: 0.008,
                                hourly_verdict: {
                                    closer: "forecast",
                                    margin_mwh: 0.004,
                                    error_reduction_percent: 50,
                                },
                                daily_verdict: {
                                    closer: "forecast",
                                    margin_mwh: 0.004,
                                    error_reduction_percent: 50,
                                },
                                hours: [
                                    {
                                        start: "2026-11-08T08:00:00Z",
                                        end: "2026-11-08T09:00:00Z",
                                        actual_energy_mwh: 0.454,
                                        forecast_energy_mwh: 0.45,
                                        planned_energy_mwh: 0.462,
                                        forecast_error_mwh: -0.004,
                                        plan_error_mwh: 0.008,
                                        closer: "forecast",
                                    },
                                ],
                            },
                            hours: [
                                {
                                    start: "2026-11-08T08:00:00Z",
                                    end: "2026-11-08T09:00:00Z",
                                    measured_energy_mwh: 0.454,
                                    predicted_energy_mwh: 0.45,
                                    error_mwh: -0.004,
                                    provisional_production: false,
                                },
                            ],
                        },
                        {
                            date: "2026-11-09",
                            status: "matched",
                            reason: null,
                            issue: forecastIssue,
                            forecast_slot_at: forecastIssue.slot_at,
                            comparison_interval_minutes: 60,
                            measured_energy_mwh: 0.456,
                            predicted_energy_mwh: 0.452,
                            error_mwh: -0.004,
                            provisional_production: "none",
                            matched_intervals: 2,
                            interval_mae_mw: 0.004,
                            plan_comparison: {
                                source: "first_kgup",
                                measurement_basis: "ac_generation",
                                measurement_basis_matches: true,
                                decision_at: forecastIssue.issued_at,
                                comparison_cutoff_at: forecastIssue.issued_at,
                                forecast_slot_at: forecastIssue.slot_at,
                                forecast_issued_at: forecastIssue.issued_at,
                                forecast_calculated_at: forecastIssue.issued_at,
                                forecast_configuration_assumed: false,
                                planned_hours: 2,
                                matched_hours: 2,
                                forecast_hourly_mae_mwh: 0.004,
                                plan_hourly_mae_mwh: 0.008,
                                planned_energy_mwh: 0.464,
                                plan_error_mwh: 0.008,
                                hourly_verdict: {
                                    closer: "forecast",
                                    margin_mwh: 0.004,
                                    error_reduction_percent: 50,
                                },
                                daily_verdict: {
                                    closer: "forecast",
                                    margin_mwh: 0.004,
                                    error_reduction_percent: 50,
                                },
                                hours: [
                                    {
                                        start: "2026-11-09T08:00:00Z",
                                        end: "2026-11-09T09:00:00Z",
                                        actual_energy_mwh: 0.456,
                                        forecast_energy_mwh: 0.452,
                                        planned_energy_mwh: 0.464,
                                        forecast_error_mwh: -0.004,
                                        plan_error_mwh: 0.008,
                                        closer: "forecast",
                                    },
                                ],
                            },
                            hours: [
                                {
                                    start: "2026-11-09T08:00:00Z",
                                    end: "2026-11-09T09:00:00Z",
                                    measured_energy_mwh: 0.456,
                                    predicted_energy_mwh: 0.452,
                                    error_mwh: -0.004,
                                    provisional_production: false,
                                },
                            ],
                        },
                    ],
                }),
            }),
        );

        await page.goto(
            "/app/w/1/plants/11/production/?view=comparison&range=7d",
        );
        await expect(
            page.getByText(
                tr
                    ? /günde ortalama 3\u00a0kWh daha yakındı/
                    : /3\u00a0kWh a day closer/,
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Pyracast gerçekleşene ortalamada 4\u00a0kW daha yakındı."
                    : "Pyracast was 4\u00a0kW closer to actual on average.",
            ),
        ).toBeVisible();
        const dailySection = page.locator("section.comparison-list");
        await expect(dailySection).toContainText(
            tr
                ? "Daha yakın · saatlik ort. (kW)"
                : "Closer · average hour (kW)",
        );
        await expect(dailySection).toContainText(
            tr ? "Daha yakın · gün toplamı (kWh)" : "Closer · day total (kWh)",
        );
        await expect(dailySection).toContainText(
            tr ? "Pyracast 4 farkla" : "Pyracast by 4",
        );
        await expect(dailySection).not.toContainText("MWh");
        await expectNoHorizontalOverflow(page);

        await dailySection
            .getByRole("button", { name: tr ? "8 Kas" : "8 Nov" })
            .click();
        await expect(page.getByText("454").first()).toBeVisible();
        await expect(page.getByText("450").first()).toBeVisible();
        await expect(page.getByText("−4").first()).toBeVisible();

        const backButton = page.getByRole("button", {
            name: tr ? "Günlere dön" : "Back to days",
        });
        if (await backButton.isVisible()) await backButton.click();

        await dailySection
            .getByRole("button", { name: tr ? "9 Kas" : "9 Nov" })
            .click();
        await expect(page.getByText("456").first()).toBeVisible();
        await expect(page.getByText("452").first()).toBeVisible();
        await expect(page.getByText("−4").first()).toBeVisible();
    });
}

for (const { language, width, height } of MATRIX) {
    const tr = language === "tr";

    test(`P7 production editor handles kWh display, separator confirmation, quality-only save, CSV export and import preview (${language}, ${width}px)`, async ({
        page,
    }) => {
        await page.setViewportSize({ width, height });
        await setupPlantApi(page, { language });
        const submittedBodies: unknown[] = [];

        await page.route("**/api/**/production/?*", (route) =>
            route.fulfill({
                json: nativeProductionHistory("2026-11-09", "Europe/Istanbul", [
                    {
                        starts_at: "2026-11-09T08:00:00Z",
                        ends_at: "2026-11-09T09:00:00Z",
                        can_edit: true,
                        can_revert: true,
                        revision_id: 10,
                        effective: {
                            energy_mwh: 0.123456,
                            quality: "valid",
                            source: "manual",
                            source_kind: "manual",
                            provisional: false,
                            aggregated: false,
                        },
                        observation: {
                            id: 10,
                            configuration_id: 31,
                            measurement_basis: "ac_generation",
                            starts_at: "2026-11-09T08:00:00Z",
                            ends_at: "2026-11-09T09:00:00Z",
                            energy_mwh: 0.123456,
                            quality: "valid",
                            source: "manual",
                            created_at: "2026-11-09T10:00:00Z",
                            supersedes_id: null,
                            is_reverted: false,
                        },
                        provider_originals: [
                            {
                                starts_at: "2026-11-09T08:00:00Z",
                                ends_at: "2026-11-09T09:00:00Z",
                                energy_mwh: 0.12,
                                quality: "valid",
                                source_kind: "settlement_injection",
                                provisional: false,
                            },
                        ],
                        revert_effective: {
                            intervals: [
                                {
                                    starts_at: "2026-11-09T08:00:00Z",
                                    ends_at: "2026-11-09T09:00:00Z",
                                    energy_mwh: 0.12,
                                    quality: "valid",
                                    source_kind: "meter",
                                    provisional: false,
                                },
                            ],
                            token: "tok-1",
                        },
                    },
                ]),
            }),
        );
        await page.route("**/api/**/production/changes/", (route) => {
            submittedBodies.push(route.request().postDataJSON());
            return route.fulfill({ json: { saved: 1 } });
        });

        await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
        await expect(
            page.getByText(
                tr
                    ? "Günlük toplam: 123\u00a0kWh"
                    : "Daily total: 123\u00a0kWh",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(tr ? "Gerçekleşen (kWh)" : "Actual (kWh)"),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Sayaç değeri: 120\u00a0kWh"
                    : "Meter reading: 120\u00a0kWh",
            ),
        ).toBeVisible();
        await expectNoHorizontalOverflow(page);

        const [download] = await Promise.all([
            page.waitForEvent("download"),
            page
                .getByRole("button", {
                    name: tr ? "CSV indir" : "Download CSV",
                })
                .click(),
        ]);
        const csv = Papa.parse<string[]>(
            await readFile(await download.path(), "utf8"),
            { skipEmptyLines: true },
        ).data;
        expect(csv[0]).toContain(tr ? "Gerçekleşen (kWh)" : "Actual (kWh)");
        expect(csv[1]).toContain("123.456");

        const editBtn = page.getByRole("button", {
            name: tr ? /11:00.*düzenle/i : /^Edit 11:00/,
        });
        const saveBtn = page.getByRole("button", {
            name: tr ? "Kaydet" : "Save",
            exact: true,
        });
        const reloadBtn = page.getByRole("button", {
            name: tr ? "Güncel değerleri yükle" : "Reload current values",
        });

        await editBtn.click();
        const energyInput = page.getByLabel(
            tr
                ? /gerçekleşen üretim \(kWh\)/i
                : /Actual production for .* \(kWh\)/,
        );
        await expect(energyInput).toHaveValue(tr ? "123,456" : "123.456");
        await expect(
            page.getByText(tr ? "= 0,123456\u00a0MWh" : "= 0.123456\u00a0MWh"),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? /sayaç değeri geçerli olur: 120\u00a0kWh/
                    : /meter reading applies: 120\u00a0kWh/,
            ),
        ).toBeVisible();

        // Quality-only save on pre-filled 123 preserves exact 0.123456 MWh without D4 prompt
        await page
            .getByLabel(tr ? "Durum" : "Status")
            .selectOption("curtailed");
        await saveBtn.click();
        await expect.poll(() => submittedBodies.length).toBe(1);
        expect(submittedBodies[0]).toMatchObject({
            unit: "MWh",
            changes: [
                expect.objectContaining({
                    energy: 0.123456,
                    quality: "curtailed",
                }),
            ],
        });

        // Reopen and verify whole-only separator guards and excess-decimal refusal on 800 kW
        await editBtn.click();
        await energyInput.fill("1.200");
        await saveBtn.click();
        await expect(page.locator(".field-dot-warning")).toContainText(
            tr
                ? "1.200 içindeki noktayı kontrol edin: 1200 kWh için noktayı kaldırın."
                : "Check the dot in 1.200: remove it for 1200 kWh.",
        );
        const warningButtons = page.locator(".field-dot-warning button");
        await expect(warningButtons).toHaveCount(1);
        await expect(warningButtons.nth(0)).toHaveText(
            tr ? "1200 kWh kullan" : "Use 1200 kWh",
        );
        await expect(reloadBtn).toHaveCount(0);
        expect(submittedBodies).toHaveLength(1);

        if (tr) {
            await warningButtons.nth(0).click();
            await expect(energyInput).toHaveValue("1200");
            await energyInput.fill("123,457");
            await saveBtn.click();
            await expect(
                page.getByText("Tam sayı girin.", {
                    exact: true,
                }),
            ).toBeVisible();
            await energyInput.fill("124");
            await saveBtn.click();
        } else {
            await energyInput.fill("1,200");
            await saveBtn.click();
            await expect(
                page.getByText(
                    /Check the comma in 1,200: remove it for 1200 kWh\./,
                ),
            ).toBeVisible();
            await expect(reloadBtn).toHaveCount(0);
            await page.getByRole("button", { name: "Use 1200 kWh" }).click();
            await expect(energyInput).toHaveValue("1200");

            await energyInput.fill("123.45");
            await saveBtn.click();
            await expect(
                page.getByText("Enter a whole number.", {
                    exact: true,
                }),
            ).toBeVisible();
            await energyInput.fill("124");
            await saveBtn.click();
        }
        await expect.poll(() => submittedBodies.length).toBe(2);
        expect(submittedBodies[1]).toMatchObject({
            unit: "kWh",
            changes: [expect.objectContaining({ energy: 124 })],
        });
        await expect(
            page.getByText(tr ? "Kaydedildi." : "Saved.", { exact: true }),
        ).toBeVisible();

        await serveImport(page, undefined, { units: unlicensed800KwUnits });
        await page
            .getByRole("button", {
                name: tr ? "Dosya içe aktar" : "Import a file",
            })
            .click();
        await page.locator('input[type="file"]').setInputFiles({
            name: "meter.csv",
            mimeType: "text/csv",
            buffer: Buffer.from(
                tr
                    ? "Başlangıç,Bitiş,Gerçekleşen (kWh),Durum,Kaynak\n2026-11-09T11:00:00+03:00,2026-11-09T12:00:00+03:00,250,Normal,Girilen\n"
                    : "Start,End,Actual (kWh),Status,Source\n2026-11-09T11:00:00+03:00,2026-11-09T12:00:00+03:00,250,Normal,Entered\n",
            ),
        });
        await expect(page.locator(".import-review")).toContainText("250 kWh");
        await expect(page.locator(".import-review")).not.toContainText("MWh");
        await expectNoHorizontalOverflow(page);
    });
}

test("production editor in Turkish sends 1200 kWh after choosing the whole-number option for 1.200", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await setupPlantApi(page, { language: "tr" });
    const submittedBodies: unknown[] = [];

    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: nativeProductionHistory("2026-11-09", "Europe/Istanbul", [
                {
                    starts_at: "2026-11-09T08:00:00Z",
                    ends_at: "2026-11-09T09:00:00Z",
                    can_edit: true,
                    revision_id: 10,
                    effective: {
                        energy_mwh: 0.123456,
                        quality: "valid",
                        source: "manual",
                        source_kind: "manual",
                        provisional: false,
                        aggregated: false,
                    },
                    observation: {
                        id: 10,
                        configuration_id: 31,
                        measurement_basis: "ac_generation",
                        starts_at: "2026-11-09T08:00:00Z",
                        ends_at: "2026-11-09T09:00:00Z",
                        energy_mwh: 0.123456,
                        quality: "valid",
                        source: "manual",
                        created_at: "2026-11-09T10:00:00Z",
                        supersedes_id: null,
                        is_reverted: false,
                    },
                },
            ]),
        }),
    );
    await page.route("**/api/**/production/changes/", (route) => {
        submittedBodies.push(route.request().postDataJSON());
        return route.fulfill({ json: { saved: 1 } });
    });

    await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
    await page.getByRole("button", { name: /11:00.*düzenle/i }).click();
    const energyInput = page.getByLabel(/gerçekleşen üretim \(kWh\)/i);
    await expect(energyInput).toHaveValue("123,456");

    await energyInput.fill("1.200");
    await page.getByRole("button", { name: "Kaydet", exact: true }).click();
    await expect(
        page.getByText(
            "1.200 içindeki noktayı kontrol edin: 1200 kWh için noktayı kaldırın.",
            { exact: true },
        ),
    ).toBeVisible();
    const warningButtons = page.locator(".field-dot-warning button");
    await expect(warningButtons).toHaveCount(1);
    await expect(warningButtons.nth(0)).toHaveText("1200 kWh kullan");
    await expect(
        page.getByRole("button", { name: "Güncel değerleri yükle" }),
    ).toHaveCount(0);
    expect(submittedBodies).toHaveLength(0);

    await warningButtons.nth(0).click();
    await expect(energyInput).toHaveValue("1200");
    await page.getByRole("button", { name: "Kaydet", exact: true }).click();
    await expect(page.getByText("Kaydedildi.", { exact: true })).toBeVisible();
    expect(submittedBodies).toHaveLength(1);
    expect(submittedBodies[0]).toMatchObject({
        unit: "kWh",
        changes: [expect.objectContaining({ energy: 1200 })],
    });
});

for (const { language, width, height } of MATRIX) {
    const tr = language === "tr";

    test(`P7 outages and outage candidates render in kWh/kWp, refuse ambiguous 1.200 and land on saved outage (${language}, ${width}px)`, async ({
        page,
    }) => {
        await page.setViewportSize({ width, height });
        await setupPlantApi(page, { language });
        const outagePayloads: unknown[] = [];
        const outages: Mock<Schemas["IncidentPage"]["results"][number]>[] = [
            {
                id: 50,
                kind: "panels",
                title: "Half roof off",
                notes: "",
                starts_at: "2026-11-08T00:00:00+03:00",
                ends_at: null,
                effect: "reduced_capacity",
                stations_out: [],
                available_dc_mw: 0.4,
                status: "active",
                revision: 1,
                pending_request_id: null,
                pending_return_request_id: null,
                open_loss_question: "still_so",
                open_loss_next_ask_on: null,
                open_loss_answer_id: null,
            },
        ];

        await page.route("**/api/**/outages/", (route) => {
            if (route.request().method() === "POST") {
                const body = route.request().postDataJSON();
                outagePayloads.push(body);
                const created: Mock<
                    Schemas["IncidentPage"]["results"][number]
                > = {
                    id: 99,
                    kind: "panels",
                    title: body.title,
                    notes: "",
                    starts_at: "2026-11-09T00:00:00+03:00",
                    ends_at: null,
                    effect: "reduced_capacity",
                    stations_out: [],
                    available_dc_mw: body.available_dc_mw,
                    status: "active",
                    revision: 1,
                    pending_request_id: null,
                    pending_return_request_id: null,
                    open_loss_question: "still_so",
                    open_loss_next_ask_on: null,
                    open_loss_answer_id: null,
                };
                outages.push(created);
                return route.fulfill({ status: 201, json: created });
            }
            return route.fulfill({
                json: answer("IncidentPage", {
                    ...paged(outages),
                    can_propose: false,
                    proposal_unavailable_reason: "admin_edits_directly",
                }),
            });
        });
        await page.route("**/api/**/outage-candidates/", (route) =>
            route.fulfill({
                json: answer("OutageCandidatePage", {
                    ...paged([
                        {
                            id: 7,
                            revision: 1,
                            kind: "short_stop",
                            status: "ongoing",
                            review_status: "pending",
                            priority: "red",
                            starts_at: "2026-11-09T08:00:00Z",
                            ends_at: null,
                            observed_through: "2026-11-09T11:00:00Z",
                            actual_mwh: 0.1,
                            expected_mwh: 1.5,
                            severity: 0.9,
                            evidence_start: "2026-11-09T08:00:00Z",
                            evidence_end: "2026-11-09T11:00:00Z",
                            evaluated_at: "2026-11-09T12:00:00Z",
                            meter_sources: ["manual"],
                            comparison_start: "2026-11-09T08:00:00Z",
                            comparison_end: "2026-11-09T11:00:00Z",
                            compared_hours: 3,
                            expected_lower_mwh: 1.2,
                            incident_id: null,
                            reviewed_at: null,
                            reviewed_by: null,
                            decision_reason: "",
                            provisional: false,
                        },
                    ]),
                    data_status: "available",
                    evaluated_at: "2026-11-09T12:00:00Z",
                    last_usable_at: "2026-11-09T11:00:00Z",
                    processed_through: "2026-11-09T11:00:00Z",
                }),
            }),
        );

        await page.goto("/app/w/1/plants/11/outages/");
        await expect(
            page.getByText(
                tr
                    ? "Devrede kalan panel gücü: 400\u00a0kWp"
                    : "Panel capacity in service: 400\u00a0kWp",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(page.getByText("100\u00a0kWh")).toBeVisible();
        await expect(
            page.getByText(tr ? "1.500\u00a0kWh" : "1,500\u00a0kWh"),
        ).toBeVisible();
        await expectNoHorizontalOverflow(page);

        await page
            .getByRole("button", {
                name: tr ? "Kesinti bildir" : "Report outage",
            })
            .click();
        await page.getByLabel(tr ? "Başlık" : "Title").fill("String trip");
        await page
            .getByLabel(tr ? "Etki" : "Effect")
            .selectOption("reduced_capacity");
        await expect(
            page.getByText(tr ? "Kurulu: 800 kWp" : "Installed: 800 kWp", {
                exact: true,
            }),
        ).toBeVisible();
        const panelsInput = page.getByLabel(
            tr
                ? "Devrede kalan panel gücü (kWp)"
                : "Panel capacity still in service (kWp)",
        );
        await panelsInput.fill("1.200");
        await page
            .getByRole("button", { name: tr ? "Kaydet" : "Save", exact: true })
            .click();
        await expect(page.locator(".field-dot-warning")).toContainText(
            tr
                ? /1\.200 içindeki noktayı kontrol edin/
                : /Check the dot in 1\.200/,
        );
        expect(outagePayloads).toHaveLength(0);

        await panelsInput.fill("350");
        await expect(
            page.getByText(tr ? "= 0,35\u00a0MWp" : "= 0.35\u00a0MWp"),
        ).toBeVisible();
        await page
            .getByRole("button", { name: tr ? "Kaydet" : "Save", exact: true })
            .click();
        const saved = page.getByRole("article").filter({
            has: page.getByRole("heading", {
                name: "String trip",
                exact: true,
            }),
        });
        await expect(
            saved.getByText("String trip", { exact: true }),
        ).toBeVisible();
        await expect(
            saved.getByText(
                tr
                    ? "Devrede kalan panel gücü: 350\u00a0kWp"
                    : "Panel capacity in service: 350\u00a0kWp",
                { exact: true },
            ),
        ).toBeVisible();
        expect(outagePayloads).toEqual([
            expect.objectContaining({ available_dc_mw: 0.35 }),
        ]);
    });

    test(`P7 Settings technical details renders kW AC, refuses ambiguous 1.200 and lands on saved AC value (${language}, ${width}px)`, async ({
        page,
    }) => {
        await page.setViewportSize({ width, height });
        let livePlant: Mock<Schemas["PlantOutput"]> = ROOF_800_PLANT;
        await setupPlantApi(page, { language, getPlant: () => livePlant });
        const paramPayloads: unknown[] = [];

        await page.route("**/api/**/plants/21/", (route) => {
            if (route.request().method() === "PUT") {
                const body = route.request().postDataJSON();
                paramPayloads.push(body);
                livePlant = {
                    ...livePlant,
                    parameters_revision: 2,
                    parameters: {
                        ...livePlant.parameters!,
                        inverter_capacity_mw: body.inverter_capacity_mw,
                    },
                    capacity: {
                        ...livePlant.capacity!,
                        revision: 3,
                        rows: [
                            {
                                ...livePlant.capacity!.rows![0]!,
                                inverter_capacity_mw: body.inverter_capacity_mw,
                            },
                        ],
                    },
                };
                return route.fulfill({ json: livePlant });
            }
            return route.fallback();
        });

        await page.goto("/app/w/1/plants/11/settings/");
        await expect(page.getByText("700\u00a0kW AC")).toBeVisible();
        const invInput = page.getByLabel(
            tr
                ? "İnverter gücü (kW AC, isteğe bağlı)"
                : "Inverter capacity (kW AC, optional)",
        );
        await expect(invInput).toHaveValue("700");
        await expect(
            page.getByText(tr ? "= 0,7\u00a0MW AC" : "= 0.7\u00a0MW AC"),
        ).toBeVisible();
        await expectNoHorizontalOverflow(page);

        await invInput.fill("1.200");
        await page
            .getByRole("button", {
                name: tr ? "Teknik bilgileri kaydet" : "Save technical details",
            })
            .click();
        await expect(page.locator(".field-dot-warning")).toContainText(
            tr
                ? /1\.200 içindeki noktayı kontrol edin/
                : /Check the dot in 1\.200: remove it for 1200 kW AC/,
        );
        expect(paramPayloads).toHaveLength(0);

        await invInput.fill("750");
        await page
            .getByRole("button", {
                name: tr ? "Teknik bilgileri kaydet" : "Save technical details",
            })
            .click();
        await expect(
            page.getByText(tr ? "Kaydedildi." : "Saved.", { exact: true }),
        ).toBeVisible();
        await expect(page.getByText("750\u00a0kW AC")).toBeVisible();
        expect(paramPayloads).toEqual([
            expect.objectContaining({ inverter_capacity_mw: 0.75 }),
        ]);
    });

    test(`P7 Settings capacity guards V3 cross-check and separator rules and lands on updated panel capacity (${language}, ${width}px)`, async ({
        page,
    }) => {
        await page.setViewportSize({ width, height });
        let livePlant: Mock<Schemas["PlantOutput"]> = ROOF_800_PLANT;
        await setupPlantApi(page, { language, getPlant: () => livePlant });
        const capacityPayloads: unknown[] = [];

        await page.route("**/api/**/capacity/", (route) => {
            const body = route.request().postDataJSON();
            capacityPayloads.push(body);
            livePlant = {
                ...livePlant,
                capacity: {
                    revision: 3,
                    rows: [
                        {
                            ...livePlant.capacity!.rows![0]!,
                            dc_capacity_mw: body.dc_capacity_mw,
                            export_limit_mw: body.export_limit_mw,
                        },
                    ],
                },
            };
            return route.fulfill({ json: livePlant });
        });

        await page.goto("/app/w/1/plants/11/settings/");
        await page
            .getByRole("button", {
                name: tr
                    ? /Veriş sınırı 600 kW · Panel gücü 800 kWp/
                    : /Export limit 600 kW · Panel capacity 800 kWp/,
            })
            .click();
        const dcInput = page.getByLabel(
            tr ? "Panel kurulu gücü (kWp)" : "Panel capacity (kWp)",
        );
        await expect(
            page.getByLabel(
                tr ? "Şebekeye veriş sınırı (kW)" : "Grid export limit (kW)",
            ),
        ).toHaveValue("600");
        await expect(dcInput).toHaveValue("800");
        await expect(
            page.getByText(tr ? "= 0,8\u00a0MWp" : "= 0.8\u00a0MWp"),
        ).toBeVisible();
        await expectNoHorizontalOverflow(page);

        const capacityPanel = page.locator("section").filter({
            has: page.getByRole("heading", {
                name: tr ? "Kurulu güç" : "Capacity",
                exact: true,
            }),
        });
        const saveBtn = capacityPanel.getByRole("button", {
            name: tr ? "Kaydet" : "Save",
            exact: true,
        });
        const crossCheckText = tr
            ? "Veriş sınırı panel gücünü aşıyor. İki değeri kontrol edin."
            : "Export limit exceeds panel capacity. Check both values.";

        // V3: pending 1.200 must not trigger contradictory limit-above-panels warning
        await dcInput.fill("1.200");
        await expect(page.getByText(crossCheckText)).toHaveCount(0);
        await saveBtn.click();
        await expect(page.locator(".field-dot-warning")).toContainText(
            tr
                ? /1\.200 içindeki noktayı kontrol edin/
                : /Check the dot in 1\.200: remove it for 1200 kWp/,
        );
        expect(capacityPayloads).toHaveLength(0);

        if (tr) {
            await dcInput.fill("1.000");
            await expect(page.getByText(crossCheckText)).toHaveCount(0);
            await saveBtn.click();
            await page
                .getByRole("button", { name: "1.000 kWp kullan" })
                .click();
            await expect(dcInput).toHaveValue("1000");
        } else {
            // V1: English thousands comma 1,000 must be refused (never silently saved as 0.001 MW)
            await dcInput.fill("1,000");
            await expect(page.getByText(crossCheckText)).toHaveCount(0);
            await saveBtn.click();
            await expect(page.locator(".field-dot-warning")).toContainText(
                /Check the comma in 1,000: remove it for 1000 kWp/,
            );
            expect(capacityPayloads).toHaveLength(0);
            await page.getByRole("button", { name: "Use 1,000 kWp" }).click();
            await expect(dcInput).toHaveValue("1000");
        }

        await saveBtn.click();
        await expect(
            page.getByText(
                tr
                    ? "Veriş sınırı 600\u00a0kW · Panel gücü 1.000\u00a0kWp"
                    : "Export limit 600\u00a0kW · Panel capacity 1,000\u00a0kWp",
            ),
        ).toBeVisible();
        expect(capacityPayloads).toEqual([
            expect.objectContaining({
                dc_capacity_mw: 1,
                export_limit_mw: 0.6,
            }),
        ]);
    });

    test(`P7 Settings licence and sales refuses ambiguous 1.200 and renders conflict diff in kW (${language}, ${width}px, D10)`, async ({
        page,
    }) => {
        await page.setViewportSize({ width, height });
        let livePlant: Mock<Schemas["PlantOutput"]> = ROOF_800_PLANT;
        await setupPlantApi(page, { language, getPlant: () => livePlant });
        let regimeCalls = 0;

        await page.route("**/api/**/regime/", (route) => {
            regimeCalls += 1;
            if (regimeCalls === 1) {
                livePlant = {
                    ...ROOF_800_PLANT,
                    regime: {
                        revision: 2,
                        rows: [
                            {
                                ...ROOF_800_PLANT.regime!.rows![0]!,
                                connection_power_mw: 0.8,
                            },
                        ],
                    },
                };
                return route.fulfill({
                    status: 409,
                    json: {
                        ...errorBody("regime_entry_changed", "Regime changed."),
                        current: livePlant,
                    },
                });
            }
            return route.fulfill({ json: livePlant });
        });

        await page.goto("/app/w/1/plants/11/settings/?view=sales");
        await expect(
            page.getByText(tr ? "Bağlantı gücü (kW)" : "Connection power (kW)"),
        ).toBeVisible();
        await expect(page.getByText("600\u00a0kW")).toBeVisible();
        await expectNoHorizontalOverflow(page);

        await page
            .getByRole("button", {
                name: tr ? "Bu kaydı düzelt" : "Fix this entry",
            })
            .click();
        const connInput = page.getByLabel(
            tr ? "Bağlantı gücü (kW)" : "Connection power (kW)",
        );
        await expect(connInput).toHaveValue("600");
        await expect(
            page.getByText(tr ? "= 0,6\u00a0MW" : "= 0.6\u00a0MW"),
        ).toBeVisible();

        const saveBtn = page.getByRole("button", {
            name: tr
                ? "Lisans ve satış bilgilerini kaydet"
                : "Save licence and sales",
        });
        await connInput.fill("1.200");
        await saveBtn.click();
        await expect(page.locator(".field-dot-warning")).toContainText(
            tr
                ? /1\.200 içindeki noktayı kontrol edin/
                : /Check the dot in 1\.200: remove it for 1200 kW/,
        );
        expect(regimeCalls).toBe(0);

        await connInput.fill("650");
        await saveBtn.click();
        await expect(
            page.getByText(
                tr
                    ? "Bağlantı gücü (kW): 600 → 800"
                    : "Connection power (kW): 600 → 800",
            ),
        ).toBeVisible();
    });
}

test("P9 operational inbox renders production and reduced-capacity outage proposals in request.display_units", async ({
    page,
}) => {
    await setupPlantApi(page, { language: "en" });
    const prodRequest = answer("ChangeRequestOutput", {
        id: 101,
        kind: "production",
        status: "pending",
        plant_id: 21,
        region_id: 11,
        plant_name: "Roof 800 kW",
        configuration_id: 31,
        timezone: "Europe/Istanbul",
        item_count: 1,
        period_start: "2026-11-09T08:00:00+03:00",
        period_end: "2026-11-09T09:00:00+03:00",
        incident_action: null,
        incident_title: null,
        proposed_by: { name: "Member" },
        created_at: "2026-11-09T12:00:00Z",
        reason: "Roof meter check",
        reviewed_by: null,
        closed_at: null,
        decision_reason: "",
        former_member: false,
        can_review: true,
        can_withdraw: false,
        unread: true,
        conflict: null,
        review_fingerprint: "fp-1",
        incident: null,
        display_units: unlicensed800KwUnits,
        production_items: [
            {
                id: 1,
                starts_at: "2026-11-09T05:00:00Z",
                ends_at: "2026-11-09T06:00:00Z",
                action: "set",
                energy_mwh: 0.456,
                quality: "valid",
                source: "manual",
                expected_revision_id: 10,
                baseline_energy_mwh: 0.4,
                baseline_source_kind: "manual",
                current: {
                    energy_mwh: 0.4,
                    quality: "valid",
                    source: "manual",
                    source_kind: "manual",
                    provisional: false,
                    aggregated: false,
                },
                automatic: null,
                proposed: {
                    energy_mwh: 0.456,
                    quality: "valid",
                    source: "manual",
                    source_kind: "manual",
                    provisional: false,
                    aggregated: false,
                },
                warnings: [],
                provider_intervals: [
                    {
                        starts_at: "2026-11-09T05:00:00Z",
                        ends_at: "2026-11-09T06:00:00Z",
                        energy_mwh: 0.38,
                        quality: "valid",
                        source_kind: "settlement_injection",
                    },
                ],
                revert_effective: null,
                applied_observation_id: null,
            },
            {
                id: 2,
                starts_at: "2026-11-09T06:00:00Z",
                ends_at: "2026-11-09T07:00:00Z",
                action: "revert",
                energy_mwh: null,
                quality: "valid",
                source: "operator",
                expected_revision_id: 11,
                baseline_energy_mwh: 0.5,
                baseline_source_kind: "manual",
                current: {
                    energy_mwh: 0.5,
                    quality: "valid",
                    source: "manual",
                    source_kind: "manual",
                    provisional: false,
                    aggregated: false,
                },
                automatic: null,
                proposed: null,
                warnings: [],
                provider_intervals: [],
                revert_effective: {
                    intervals: [
                        {
                            starts_at: "2026-11-09T06:00:00Z",
                            ends_at: "2026-11-09T07:00:00Z",
                            energy_mwh: 0.42,
                            quality: "valid",
                            source_kind: "meter",
                            provisional: false,
                        },
                    ],
                    token: "rev-tok-1",
                },
                applied_observation_id: null,
            },
        ],
    });
    const outageRequest = answer("ChangeRequestOutput", {
        ...prodRequest,
        id: 102,
        kind: "incident",
        incident_action: "create",
        incident_title: "Inverter string fault",
        production_items: [],
        incident: {
            action: "create",
            incident_id: null,
            expected_revision: null,
            values: {
                kind: "panels",
                title: "Inverter string fault",
                notes: "",
                starts_at: "2026-11-09T00:00:00+03:00",
                ends_at: null,
                effect: "reduced_capacity",
                stations_out: [],
                available_dc_mw: 0.4,
            },
            ends_at: null,
            before: null,
            applied_revision_id: null,
        },
    });
    await page.route("**/api/tenants/1/change-requests/?*", (route) =>
        route.fulfill({ json: paged([prodRequest, outageRequest]) }),
    );
    await page.route("**/api/tenants/1/change-requests/101/", (route) =>
        route.fulfill({ json: prodRequest }),
    );
    await page.route("**/api/tenants/1/change-requests/102/", (route) =>
        route.fulfill({ json: outageRequest }),
    );

    await page.goto("/app/w/1/inbox/");
    await page.getByRole("button", { name: "Review details" }).first().click();
    await expect(page.getByText("456\u00a0kWh", { exact: true })).toBeVisible();
    await expect(page.getByText("400\u00a0kWh", { exact: true })).toBeVisible();
    await expect(page.getByText("Value when sent: 400\u00a0kWh")).toBeVisible();
    await expect(
        page.getByText(/meter reading applies: 420\u00a0kWh/),
    ).toBeVisible();
    await page.getByText("Meter readings", { exact: true }).click();
    await expect(page.getByText(/380\u00a0kWh/)).toBeVisible();
    await page.getByRole("button", { name: "Close" }).click();

    await page.getByRole("button", { name: "Review details" }).nth(1).click();
    await expect(
        page.getByText("Panel capacity still in service (kWp)"),
    ).toBeVisible();
    await expect(page.getByText("Requested value: 400")).toBeVisible();
});

test("P11b mid-edit regime switch keeps open production editor bound to MWh including UnconfirmedError retry (D1)", async ({
    page,
}) => {
    await page.clock.install({ time: instant });
    let livePlant: Mock<Schemas["PlantOutput"]> = {
        ...ROOF_800_PLANT,
        display_units: licensed100MwUnits,
    };
    const apiMock = await setupPlantApi(page, {
        language: "en",
        getPlant: () => livePlant,
    });
    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: nativeProductionHistory("2026-11-09", "Europe/Istanbul", [
                {
                    starts_at: "2026-11-09T08:00:00Z",
                    ends_at: "2026-11-09T09:00:00Z",
                    can_edit: true,
                    revision_id: 10,
                    effective: {
                        energy_mwh: 0.5,
                        quality: "valid",
                        source: "manual",
                        source_kind: "manual",
                        provisional: false,
                        aggregated: false,
                    },
                    observation: {
                        id: 10,
                        configuration_id: 31,
                        measurement_basis: "ac_generation",
                        starts_at: "2026-11-09T08:00:00Z",
                        ends_at: "2026-11-09T09:00:00Z",
                        energy_mwh: 0.5,
                        quality: "valid",
                        source: "manual",
                        created_at: "2026-11-09T10:00:00Z",
                        supersedes_id: null,
                        is_reverted: false,
                    },
                },
            ]),
        }),
    );

    const payloads: unknown[] = [];
    let attempt = 0;
    await page.route("**/api/**/production/changes/", (route) => {
        attempt += 1;
        payloads.push(route.request().postDataJSON());
        if (attempt === 1) return route.abort("failed");
        return route.fulfill({ json: { saved: 1 } });
    });

    await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
    await page.getByRole("button", { name: /^Edit 11:00/ }).click();
    await page.getByLabel(/Actual production for .* \(MWh\)/).fill("0.456");

    // Flip server plant regime to unlicensed while editor is open and trigger refetch
    livePlant = {
        ...ROOF_800_PLANT,
        display_units: unlicensed800KwUnits,
        regime: { ...ROOF_800_PLANT.regime!, revision: 9 },
    };
    await triggerPoll(page, apiMock.sitesReads);

    await expect(
        page.getByText(
            "This plant's display unit changed to kWh. Values in this open form are still in MWh.",
        ),
    ).toBeVisible();

    // First save fails with network drop (UnconfirmedError); retry must still send unit: "MWh", energy: 0.456
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(page.getByText("Outcome unknown")).toBeVisible();
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => payloads.length).toBe(2);
    expect(payloads[0]).toMatchObject({
        unit: "MWh",
        changes: [expect.objectContaining({ energy: 0.456 })],
    });
    expect(payloads[1]).toMatchObject({
        unit: "MWh",
        changes: [expect.objectContaining({ energy: 0.456 })],
    });
});

test("P11b mid-edit regime switch keeps open Settings power edit bound to MW (D1)", async ({
    page,
}) => {
    await page.clock.install({ time: instant });
    let livePlant: Mock<Schemas["PlantOutput"]> = {
        ...ROOF_800_PLANT,
        display_units: licensed100MwUnits,
    };
    const apiMock = await setupPlantApi(page, {
        language: "en",
        getPlant: () => livePlant,
    });
    const putPayloads: unknown[] = [];
    await page.route("**/api/**/plants/21/", (route) => {
        if (route.request().method() === "PUT") {
            putPayloads.push(route.request().postDataJSON());
            return route.fulfill({
                json: { ...livePlant, parameters_revision: 2 },
            });
        }
        return route.fallback();
    });

    await page.goto("/app/w/1/plants/11/settings/");
    const invInput = page.getByLabel("Inverter capacity (MW AC, optional)");
    await invInput.fill("0.8");

    livePlant = {
        ...ROOF_800_PLANT,
        display_units: unlicensed800KwUnits,
        regime: { ...ROOF_800_PLANT.regime!, revision: 9 },
    };
    await triggerPoll(page, apiMock.sitesReads);

    await expect(
        page.getByText(
            "This plant's display unit changed to kW AC. Values in this open form are still in MW AC.",
        ),
    ).toBeVisible();
    await page.getByRole("button", { name: "Save technical details" }).click();
    await expect.poll(() => putPayloads.length).toBe(1);
    expect(putPayloads[0]).toMatchObject({ inverter_capacity_mw: 0.8 });
});

test("P11c live Comparison precision transition suppresses stale rounded figures and refreshes or fails cleanly (D2)", async ({
    page,
}) => {
    await page.clock.install({ time: instant });
    let livePlant: Mock<Schemas["PlantOutput"]> = {
        ...ROOF_800_PLANT,
        display_units: licensed100MwUnits,
    };
    const apiMock = await setupPlantApi(page, {
        language: "en",
        getPlant: () => livePlant,
    });

    let perfCall = 0;
    let releaseRefresh!: () => void;
    let failNext = false;
    const basePerf = {
        plant_id: 21,
        configuration_id: 31,
        timezone: "Europe/Istanbul",
        start_date: "2026-11-09",
        end_date: "2026-11-09",
        evaluated_at: "2026-11-10T10:00:00Z",
        forecast_times: [],
        forecast_time: null,
        comparison_interval_minutes: 60 as const,
        requested_days: 1,
        matched_days: 1,
        matched_intervals: 1,
        plan_comparison: {
            mode: "automatic" as const,
            source: "first_kgup" as const,
            availability: "not_applicable" as const,
            live_forecast_days: 1,
            historical_forecast_days: 0,
            historical_assumed_days: 0,
            incompatible_plan_days: 0,
            matched_hours: 0,
            planned_hours: 0,
            provisional_hours: 0,
            compared_hour_days: 0,
            forecast_closer_days: 0,
            plan_closer_days: 0,
            equal_days: 0,
            compared_plan_days: 0,
            forecast_hourly_mae_mwh: null,
            plan_hourly_mae_mwh: null,
            forecast_hourly_error_sum_mwh: null,
            plan_hourly_error_sum_mwh: null,
            forecast_daily_mae_mwh: null,
            plan_daily_mae_mwh: null,
            hourly_verdict: null,
            hourly_total_verdict: null,
            daily_verdict: null,
            financial_scenario: null,
        },
    };
    await page.route("**/performance/**", async (route) => {
        perfCall += 1;
        if (perfCall === 1) {
            return route.fulfill({
                json: answer("PerformanceOutput", {
                    ...basePerf,
                    display_units: licensed100MwUnits,
                    daily_mae_mwh: 0.01,
                    interval_mae_mw: 0.01,
                    days: [
                        {
                            date: "2026-11-09",
                            status: "matched",
                            reason: null,
                            issue: forecastIssue,
                            forecast_slot_at: forecastIssue.slot_at,
                            comparison_interval_minutes: 60,
                            measured_energy_mwh: 0.46,
                            predicted_energy_mwh: 0.45,
                            error_mwh: -0.01,
                            provisional_production: "none",
                            matched_intervals: 1,
                            interval_mae_mw: 0.01,
                            plan_comparison: null,
                            hours: [
                                {
                                    start: "2026-11-09T08:00:00Z",
                                    end: "2026-11-09T09:00:00Z",
                                    measured_energy_mwh: 0.46,
                                    predicted_energy_mwh: 0.45,
                                    error_mwh: -0.01,
                                    provisional_production: false,
                                },
                            ],
                        },
                    ],
                }),
            });
        }
        await new Promise<void>((resolve) => {
            releaseRefresh = resolve;
        });
        if (failNext) {
            return route.fulfill({
                status: 500,
                json: errorBody("server_error", "Comparison failed."),
            });
        }
        return route.fulfill({
            json: answer("PerformanceOutput", {
                ...basePerf,
                display_units: unlicensed800KwUnits,
                daily_mae_mwh: 0.004,
                interval_mae_mw: 0.004,
                days: [
                    {
                        date: "2026-11-09",
                        status: "matched",
                        reason: null,
                        issue: forecastIssue,
                        forecast_slot_at: forecastIssue.slot_at,
                        comparison_interval_minutes: 60,
                        measured_energy_mwh: 0.456,
                        predicted_energy_mwh: 0.452,
                        error_mwh: -0.004,
                        provisional_production: "none",
                        matched_intervals: 1,
                        interval_mae_mw: 0.004,
                        plan_comparison: null,
                        hours: [
                            {
                                start: "2026-11-09T08:00:00Z",
                                end: "2026-11-09T09:00:00Z",
                                measured_energy_mwh: 0.456,
                                predicted_energy_mwh: 0.452,
                                error_mwh: -0.004,
                                provisional_production: false,
                            },
                        ],
                    },
                ],
            }),
        });
    });

    await page.goto("/app/w/1/plants/11/production/?view=comparison");
    await expect(page.getByText("0.46").first()).toBeVisible();
    await expect(page.getByText("0.45").first()).toBeVisible();

    // Switch plant to 800 kW unlicensed while refresh is held in flight
    livePlant = {
        ...ROOF_800_PLANT,
        display_units: unlicensed800KwUnits,
        regime: { ...ROOF_800_PLANT.regime!, revision: 2 },
    };
    await triggerPoll(page, apiMock.sitesReads);

    await expect(page.getByText("Loading…")).toBeVisible();
    await expect(page.getByText("460")).toHaveCount(0);
    await expect(page.getByText("450")).toHaveCount(0);

    // Release with fresh 800 kW precision
    releaseRefresh();
    await expect(page.getByText("456").first()).toBeVisible();
    await expect(page.getByText("452").first()).toBeVisible();
    await expect(page.getByText("−4").first()).toBeVisible();

    // Switch again and fail refresh: must show failure with zero stale figures
    failNext = true;
    livePlant = {
        ...ROOF_30_PLANT,
        id: 21,
        display_units: unlicensed30KwUnits,
        capacity: { ...ROOF_30_PLANT.capacity!, revision: 5 },
    };
    await triggerPoll(page, apiMock.sitesReads);
    await expect(page.getByText("Loading…")).toBeVisible();
    releaseRefresh();
    await expect(page.getByText("Comparison failed.")).toBeVisible();
    await expect(page.getByText("456")).toHaveCount(0);
});

test("R1 capacity duplicate-date correction preserves bound MW input units across a mid-edit regime switch", async ({
    page,
}) => {
    await page.clock.install({ time: instant });
    let livePlant: Mock<Schemas["PlantOutput"]> = {
        ...ROOF_800_PLANT,
        display_units: licensed100MwUnits,
    };
    const apiMock = await setupPlantApi(page, {
        language: "en",
        getPlant: () => livePlant,
    });
    const capacityPayloads: unknown[] = [];
    await page.route("**/api/**/capacity/", (route) => {
        const body = route.request().postDataJSON();
        capacityPayloads.push(body);
        livePlant = {
            ...livePlant,
            capacity: {
                revision: 3,
                rows: [
                    {
                        ...livePlant.capacity!.rows![0]!,
                        dc_capacity_mw: body.dc_capacity_mw,
                        export_limit_mw: body.export_limit_mw,
                    },
                ],
            },
        };
        return route.fulfill({ json: livePlant });
    });

    await page.goto("/app/w/1/plants/11/settings/");
    await page.getByRole("button", { name: "Add a change" }).click();
    await page.getByLabel("Grid export limit (MW)").fill("0.55");
    await page.getByLabel("Applies from").fill("2026-01-01");

    // Background poll switches plant to unlicensed (kW/kWp)
    livePlant = {
        ...ROOF_800_PLANT,
        display_units: unlicensed800KwUnits,
        regime: { ...ROOF_800_PLANT.regime!, revision: 9 },
    };
    await triggerPoll(page, apiMock.sitesReads);

    await page
        .getByRole("button", { name: "Correct this day's change" })
        .click();
    await expect(
        page.getByText(
            "This plant's display unit changed to kW. Values in this open form are still in MW.",
        ),
    ).toBeVisible();
    await expect(page.getByLabel("Grid export limit (MW)")).toHaveValue("0.55");

    const capacityPanel = page.locator("section").filter({
        has: page.getByRole("heading", { name: "Capacity", exact: true }),
    });
    await capacityPanel
        .getByRole("button", { name: "Save", exact: true })
        .click();
    await expect(page.getByText("Saved.", { exact: true })).toBeVisible();
    expect(capacityPayloads).toEqual([
        expect.objectContaining({
            operation: "correct",
            export_limit_mw: 0.55,
            dc_capacity_mw: 0.8,
        }),
    ]);
});

test("R2 in-force layout formats derived array capacities at server policy precision for small MWh plants", async ({
    page,
}) => {
    const smallNoRegimeUnits: Schemas["DisplayUnitsOutput"] = {
        regime: "not_recorded",
        energy: "MWh",
        power: "MW",
        dc_power: "MWp",
        ac_power: "MW AC",
        scale: 1,
        summary_step: 0.0001,
        hourly_step: 0.0001,
        summary_decimals: 4,
        hourly_decimals: 4,
    };
    const microNoRegimeUnits: Schemas["DisplayUnitsOutput"] = {
        ...smallNoRegimeUnits,
        summary_step: 0.00001,
        hourly_step: 0.00001,
        summary_decimals: 5,
        hourly_decimals: 5,
    };
    const twoArrays = [
        { ...defaultRowLayout.arrays[0]!, position: 1, dc_share: "0.250000" },
        { ...defaultRowLayout.arrays[0]!, position: 2, dc_share: "0.750000" },
    ];
    let livePlant: Mock<Schemas["PlantOutput"]> = {
        ...ROOF_30_PLANT,
        id: 21,
        display_units: smallNoRegimeUnits,
        capacity: {
            revision: 2,
            rows: [
                {
                    ...ROOF_30_PLANT.capacity!.rows![0]!,
                    dc_capacity_mw: 0.03,
                    arrays: twoArrays,
                },
            ],
        },
        regime: null,
    };
    await setupPlantApi(page, { language: "en", getPlant: () => livePlant });

    await page.goto("/app/w/1/plants/11/settings/");
    await expect(page.getByText(/0\.0075\u00a0MWp/)).toBeVisible();
    await expect(page.getByText(/0\.0225\u00a0MWp/)).toBeVisible();
    await expect(page.getByText(/0\.008\u00a0MWp/)).toHaveCount(0);

    livePlant = {
        ...livePlant,
        display_units: microNoRegimeUnits,
        capacity: {
            revision: 3,
            rows: [
                {
                    ...livePlant.capacity!.rows![0]!,
                    dc_capacity_mw: 0.005,
                    arrays: twoArrays,
                },
            ],
        },
    };
    await page.reload();
    await expect(page.getByText(/0\.00125\u00a0MWp/)).toBeVisible();
    await expect(page.getByText(/0\.00375\u00a0MWp/)).toBeVisible();
});

test("R3/V2 comparison bounds mismatch recovery when /sites/ lags behind /performance/ and recovers on Try again", async ({
    page,
}) => {
    let livePlant: Mock<Schemas["PlantOutput"]> = {
        ...ROOF_800_PLANT,
        display_units: licensed100MwUnits,
    };
    await setupPlantApi(page, { language: "en", getPlant: () => livePlant });
    let perfRequests = 0;

    await page.route("**/performance/**", (route) => {
        perfRequests += 1;
        return route.fulfill({
            json: answer("PerformanceOutput", {
                plant_id: 21,
                configuration_id: 31,
                timezone: "Europe/Istanbul",
                start_date: "2026-11-09",
                end_date: "2026-11-09",
                evaluated_at: "2026-11-10T10:00:00Z",
                forecast_times: [],
                forecast_time: null,
                comparison_interval_minutes: 60,
                requested_days: 1,
                matched_days: 1,
                matched_intervals: 1,
                display_units: unlicensed800KwUnits,
                daily_mae_mwh: 0.004,
                interval_mae_mw: 0.004,
                plan_comparison: {
                    mode: "automatic",
                    source: "first_kgup",
                    availability: "not_applicable",
                    live_forecast_days: 1,
                    historical_forecast_days: 0,
                    historical_assumed_days: 0,
                    incompatible_plan_days: 0,
                    matched_hours: 0,
                    planned_hours: 0,
                    provisional_hours: 0,
                    compared_hour_days: 0,
                    forecast_closer_days: 0,
                    plan_closer_days: 0,
                    equal_days: 0,
                    compared_plan_days: 0,
                    forecast_hourly_mae_mwh: null,
                    plan_hourly_mae_mwh: null,
                    forecast_hourly_error_sum_mwh: null,
                    plan_hourly_error_sum_mwh: null,
                    forecast_daily_mae_mwh: null,
                    plan_daily_mae_mwh: null,
                    hourly_verdict: null,
                    hourly_total_verdict: null,
                    daily_verdict: null,
                    financial_scenario: null,
                },
                days: [
                    {
                        date: "2026-11-09",
                        status: "matched",
                        reason: null,
                        issue: forecastIssue,
                        forecast_slot_at: forecastIssue.slot_at,
                        comparison_interval_minutes: 60,
                        measured_energy_mwh: 0.456,
                        predicted_energy_mwh: 0.452,
                        error_mwh: -0.004,
                        provisional_production: "none",
                        matched_intervals: 1,
                        interval_mae_mw: 0.004,
                        plan_comparison: null,
                        hours: [
                            {
                                start: "2026-11-09T08:00:00Z",
                                end: "2026-11-09T09:00:00Z",
                                measured_energy_mwh: 0.456,
                                predicted_energy_mwh: 0.452,
                                error_mwh: -0.004,
                                provisional_production: false,
                            },
                        ],
                    },
                ],
            }),
        });
    });

    await page.goto("/app/w/1/plants/11/production/?view=comparison");
    await expect(
        page.getByText(
            "This plant's display unit changed while loading. Try again.",
        ),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Download Excel" }),
    ).toHaveCount(0);
    await expect(page.getByText("456")).toHaveCount(0);
    expect(perfRequests).toBeLessThanOrEqual(3);

    // Once /sites/ catches up, Try again resolves cleanly
    livePlant = {
        ...ROOF_800_PLANT,
        display_units: unlicensed800KwUnits,
        regime: { ...ROOF_800_PLANT.regime!, revision: 2 },
    };
    await page.getByRole("button", { name: "Try again" }).click();
    await expect(page.getByText("456").first()).toBeVisible();
    await expect(page.getByText("452").first()).toBeVisible();
});

test("P11b staged member production proposal stays bound to MWh across a mid-edit regime switch", async ({
    page,
}) => {
    await page.clock.install({ time: instant });
    let livePlant: Mock<Schemas["PlantOutput"]> = {
        ...ROOF_800_PLANT,
        display_units: licensed100MwUnits,
    };
    const apiMock = await setupPlantApi(page, {
        language: "en",
        role: "viewer",
        getPlant: () => livePlant,
    });
    const proposalPayloads: unknown[] = [];

    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: nativeProductionHistory("2026-11-09", "Europe/Istanbul", [
                {
                    starts_at: "2026-11-09T08:00:00Z",
                    ends_at: "2026-11-09T09:00:00Z",
                    can_edit: false,
                    can_propose: true,
                    revision_id: 10,
                    effective: {
                        energy_mwh: 0.5,
                        quality: "valid",
                        source: "manual",
                        source_kind: "manual",
                        provisional: false,
                        aggregated: false,
                    },
                    observation: {
                        id: 10,
                        configuration_id: 31,
                        measurement_basis: "ac_generation",
                        starts_at: "2026-11-09T08:00:00Z",
                        ends_at: "2026-11-09T09:00:00Z",
                        energy_mwh: 0.5,
                        quality: "valid",
                        source: "manual",
                        created_at: "2026-11-09T10:00:00Z",
                        supersedes_id: null,
                        is_reverted: false,
                    },
                },
            ]),
        }),
    );
    await page.route("**/api/**/change-requests/production/", (route) => {
        proposalPayloads.push(route.request().postDataJSON());
        return route.fulfill({
            status: 201,
            json: answer("ChangeRequestOutput", {
                id: 501,
                kind: "production",
                status: "pending",
                plant_id: 21,
                region_id: 11,
                plant_name: "Roof 800 kW",
                configuration_id: 31,
                timezone: "Europe/Istanbul",
                item_count: 1,
                period_start: "2026-11-09T08:00:00Z",
                period_end: "2026-11-09T09:00:00Z",
                incident_action: null,
                incident_title: null,
                proposed_by: { name: "Viewer" },
                created_at: "2026-11-09T12:00:00Z",
                reason: "Checked meter",
                reviewed_by: null,
                closed_at: null,
                decision_reason: "",
                former_member: false,
                can_review: false,
                can_withdraw: true,
                unread: false,
                display_units: licensed100MwUnits,
                conflict: null,
                review_fingerprint: null,
                incident: null,
                production_items: [],
            }),
        });
    });

    await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
    await page.getByRole("button", { name: /^Edit 11:00/ }).click();
    await page.getByLabel(/Actual production for .* \(MWh\)/).fill("0.456");
    await page.getByRole("button", { name: "Add to change request" }).click();
    await expect(page.getByText(/0\.456\u00a0MWh/)).toBeVisible();

    // Background poll switches plant to unlicensed (kWh) after staging
    livePlant = {
        ...ROOF_800_PLANT,
        display_units: unlicensed800KwUnits,
        regime: { ...ROOF_800_PLANT.regime!, revision: 9 },
    };
    await triggerPoll(page, apiMock.sitesReads);

    await expect(
        page.getByText(
            "This plant's display unit changed to kWh. Values in this open form are still in MWh.",
        ),
    ).toBeVisible();
    await expect(page.getByText(/0\.456\u00a0MWh/)).toBeVisible();

    await page.getByLabel("Reason").fill("Checked meter");
    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect(page.getByText(/Sent for approval/i)).toBeVisible();
    expect(proposalPayloads).toEqual([
        expect.objectContaining({
            unit: "MWh",
            changes: [expect.objectContaining({ energy: 0.456 })],
        }),
    ]);
});

test("N1 production editor hides Reload current values while an unconfirmed retry is in flight", async ({
    page,
}) => {
    await setupPlantApi(page, { language: "en" });
    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: nativeProductionHistory("2026-11-09", "Europe/Istanbul", [
                {
                    starts_at: "2026-11-09T08:00:00Z",
                    ends_at: "2026-11-09T09:00:00Z",
                    can_edit: true,
                    revision_id: 10,
                    effective: {
                        energy_mwh: 0.2,
                        quality: "valid",
                        source: "manual",
                        source_kind: "manual",
                        provisional: false,
                        aggregated: false,
                    },
                    observation: {
                        id: 10,
                        configuration_id: 31,
                        measurement_basis: "ac_generation",
                        starts_at: "2026-11-09T08:00:00Z",
                        ends_at: "2026-11-09T09:00:00Z",
                        energy_mwh: 0.2,
                        quality: "valid",
                        source: "manual",
                        created_at: "2026-11-09T10:00:00Z",
                        supersedes_id: null,
                        is_reverted: false,
                    },
                },
            ]),
        }),
    );

    let writeAttempts = 0;
    const retryStarted = Promise.withResolvers<void>();
    const releaseRetry = Promise.withResolvers<void>();
    await page.route("**/api/**/production/changes/", async (route) => {
        writeAttempts += 1;
        if (writeAttempts === 1) return route.abort("failed");
        retryStarted.resolve();
        await releaseRetry.promise;
        return route.fulfill({
            status: 500,
            json: errorBody("server_error", "Retry failed."),
        });
    });

    await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
    await page.getByRole("button", { name: /^Edit 11:00/ }).click();
    await page.getByLabel(/Actual production for .* \(kWh\)/).fill("250");
    await page.getByRole("button", { name: "Save", exact: true }).click();

    await expect(page.getByText("Outcome unknown")).toBeVisible();
    const reload = page.getByRole("button", {
        name: "Reload current values",
        exact: true,
    });
    await expect(reload).toBeVisible();

    await page.getByRole("button", { name: "Save", exact: true }).click();
    await retryStarted.promise;
    await expect(reload).toHaveCount(0);

    releaseRetry.resolve();
    await expect(page.getByText("Retry failed.")).toBeVisible();
    await expect(reload).toBeVisible();
    await expect(reload).toBeEnabled();
});

test("N1 production editor hides Reload current values while reloading after an unconfirmed write", async ({
    page,
}) => {
    await setupPlantApi(page, { language: "en" });
    let holdReload = false;
    const reloadStarted = Promise.withResolvers<void>();
    const releaseReload = Promise.withResolvers<void>();
    await page.route("**/api/**/production/?*", async (route) => {
        if (holdReload) {
            holdReload = false;
            reloadStarted.resolve();
            await releaseReload.promise;
        }
        return route.fulfill({
            json: nativeProductionHistory("2026-11-09", "Europe/Istanbul", [
                {
                    starts_at: "2026-11-09T08:00:00Z",
                    ends_at: "2026-11-09T09:00:00Z",
                    can_edit: true,
                    revision_id: 10,
                    effective: {
                        energy_mwh: 0.2,
                        quality: "valid",
                        source: "manual",
                        source_kind: "manual",
                        provisional: false,
                        aggregated: false,
                    },
                    observation: {
                        id: 10,
                        configuration_id: 31,
                        measurement_basis: "ac_generation",
                        starts_at: "2026-11-09T08:00:00Z",
                        ends_at: "2026-11-09T09:00:00Z",
                        energy_mwh: 0.2,
                        quality: "valid",
                        source: "manual",
                        created_at: "2026-11-09T10:00:00Z",
                        supersedes_id: null,
                        is_reverted: false,
                    },
                },
            ]),
        });
    });

    await page.route("**/api/**/production/changes/", (route) =>
        route.abort("failed"),
    );

    await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
    await page.getByRole("button", { name: /^Edit 11:00/ }).click();
    await page.getByLabel(/Actual production for .* \(kWh\)/).fill("250");
    const rereadAfterDrop = page.waitForResponse((response) =>
        response.url().includes("/production/?"),
    );
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await rereadAfterDrop;

    await expect(page.getByText("Outcome unknown")).toBeVisible();
    const reload = page.getByRole("button", {
        name: "Reload current values",
        exact: true,
    });
    await expect(reload).toBeVisible();

    holdReload = true;
    await reload.click();
    await reloadStarted.promise;
    await expect(reload).toHaveCount(0);

    releaseReload.resolve();
    await expect(reload).toBeVisible();
    await expect(reload).toBeEnabled();
});

for (const language of ["en", "tr"] as const) {
    test(`production table, originals and revert outcome show fixed hourly decimals in ${language}`, async ({
        page,
    }) => {
        const tr = language === "tr";
        await setupPlantApi(page, { language, currentPlant: ROOF_800_PLANT });
        await page.route("**/api/**/production/?*", (route) =>
            route.fulfill({
                json: nativeProductionHistory(
                    "2026-11-09",
                    "Europe/Istanbul",
                    [
                        0.0317925, 0.6316575, 2.75734, 3.6470474999999998,
                        2.4063225, 1.67008,
                    ].map((energy, index) => {
                        const startHour = 6 + index;
                        const start = `2026-11-09T${String(startHour).padStart(2, "0")}:00:00Z`;
                        const end = `2026-11-09T${String(startHour + 1).padStart(2, "0")}:00:00Z`;
                        return {
                            starts_at: start,
                            ends_at: end,
                            can_edit: true,
                            can_revert: index === 0,
                            revision_id: index + 1,
                            effective: {
                                energy_mwh: energy,
                                quality: "valid",
                                source: "manual",
                                source_kind: "manual",
                                provisional: false,
                                aggregated: false,
                            },
                            observation: {
                                id: index + 1,
                                configuration_id: 31,
                                measurement_basis: "ac_generation",
                                starts_at: start,
                                ends_at: end,
                                energy_mwh: energy,
                                quality: "valid",
                                source: "manual",
                                created_at: "2026-11-09T12:00:00Z",
                                supersedes_id: null,
                                is_reverted: false,
                            },
                            provider_originals:
                                index === 0
                                    ? [
                                          {
                                              starts_at: start,
                                              ends_at: end,
                                              energy_mwh: 0.1234,
                                              quality: "valid",
                                              source_kind:
                                                  "settlement_injection",
                                              provisional: false,
                                          },
                                      ]
                                    : [],
                            revert_effective:
                                index === 0
                                    ? {
                                          intervals: [
                                              {
                                                  starts_at: start,
                                                  ends_at: end,
                                                  energy_mwh: 0.1234,
                                                  quality: "valid",
                                                  source_kind: "meter",
                                                  provisional: false,
                                              },
                                          ],
                                          token: "v1:meter-123",
                                      }
                                    : null,
                        };
                    }),
                ),
            }),
        );

        await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
        const values = page.locator(".production-value");
        const expected = tr
            ? ["32", "632", "2.757", "3.647", "2.406", "1.670"]
            : ["32", "632", "2,757", "3,647", "2,406", "1,670"];
        for (const [index, text] of expected.entries()) {
            await expect(values.nth(index)).toContainText(text);
        }
        await expect(page.locator(".production-table")).not.toContainText(
            "3.647,047",
        );
        await expect(page.locator(".production-table")).not.toContainText(
            "3,647.047",
        );
        await expect(page.locator(".production-original")).toContainText(
            "123\u00a0kWh",
        );
        await expect(page.locator(".production-original")).not.toContainText(
            "123.4",
        );
        await expect(page.locator(".production-original")).not.toContainText(
            "123,4",
        );
    });
}

test("production editor preserves exact MWh on quality-only direct save and viewer proposal across reopen and mixed batch", async ({
    page,
}) => {
    const small5KwUnits: Schemas["DisplayUnitsOutput"] = {
        ...unlicensed800KwUnits,
        summary_step: 0.01,
        hourly_step: 0.01,
        summary_decimals: 2,
        hourly_decimals: 2,
    };
    const small5KwPlant: Mock<Schemas["PlantOutput"]> = {
        ...ROOF_800_PLANT,
        id: 23,
        name: "Roof 5 kW",
        display_units: small5KwUnits,
    };
    const exactEnergy = 0.0010049999999999998;
    const directBodies: unknown[] = [];

    await setupPlantApi(page, { language: "en", currentPlant: small5KwPlant });
    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: nativeProductionHistory("2026-11-09", "Europe/Istanbul", [
                {
                    starts_at: "2026-11-09T08:00:00Z",
                    ends_at: "2026-11-09T09:00:00Z",
                    can_edit: true,
                    revision_id: 10,
                    effective: {
                        energy_mwh: exactEnergy,
                        quality: "valid",
                        source: "manual",
                        source_kind: "manual",
                        provisional: false,
                        aggregated: false,
                    },
                    observation: {
                        id: 10,
                        configuration_id: 31,
                        measurement_basis: "ac_generation",
                        starts_at: "2026-11-09T08:00:00Z",
                        ends_at: "2026-11-09T09:00:00Z",
                        energy_mwh: exactEnergy,
                        quality: "valid",
                        source: "manual",
                        created_at: "2026-11-09T10:00:00Z",
                        supersedes_id: null,
                        is_reverted: false,
                    },
                },
            ]),
        }),
    );
    await page.route("**/api/**/production/changes/", (route) => {
        directBodies.push(route.request().postDataJSON());
        return route.fulfill({ json: { created: 1, ids: [11] } });
    });

    await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
    await page.getByRole("button", { name: /^Edit 11:00/ }).click();
    const input = page.getByLabel(/Actual production for .* \(kWh\)/);
    await expect(input).toHaveValue("1.005");
    await expect(page.getByText("= 0.001005\u00a0MWh")).toBeVisible();
    await page.getByLabel("Status").selectOption("curtailed");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => directBodies.length).toBe(1);
    expect(directBodies[0]).toMatchObject({
        unit: "MWh",
        changes: [
            expect.objectContaining({
                energy: exactEnergy,
                quality: "curtailed",
            }),
        ],
    });

    const proposalBodies: unknown[] = [];
    await setupPlantApi(page, {
        language: "en",
        role: "viewer",
        currentPlant: small5KwPlant,
    });
    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: nativeProductionHistory("2026-11-09", "Europe/Istanbul", [
                {
                    starts_at: "2026-11-09T08:00:00Z",
                    ends_at: "2026-11-09T09:00:00Z",
                    can_edit: false,
                    can_propose: true,
                    revision_id: 10,
                    effective: {
                        energy_mwh: exactEnergy,
                        quality: "valid",
                        source: "manual",
                        source_kind: "manual",
                        provisional: false,
                        aggregated: false,
                    },
                    observation: {
                        id: 10,
                        configuration_id: 31,
                        measurement_basis: "ac_generation",
                        starts_at: "2026-11-09T08:00:00Z",
                        ends_at: "2026-11-09T09:00:00Z",
                        energy_mwh: exactEnergy,
                        quality: "valid",
                        source: "manual",
                        created_at: "2026-11-09T10:00:00Z",
                        supersedes_id: null,
                        is_reverted: false,
                    },
                },
                {
                    starts_at: "2026-11-09T09:00:00Z",
                    ends_at: "2026-11-09T10:00:00Z",
                    can_edit: false,
                    can_propose: true,
                    revision_id: 11,
                    effective: {
                        energy_mwh: 0.02,
                        quality: "valid",
                        source: "manual",
                        source_kind: "manual",
                        provisional: false,
                        aggregated: false,
                    },
                    observation: {
                        id: 11,
                        configuration_id: 31,
                        measurement_basis: "ac_generation",
                        starts_at: "2026-11-09T09:00:00Z",
                        ends_at: "2026-11-09T10:00:00Z",
                        energy_mwh: 0.02,
                        quality: "valid",
                        source: "manual",
                        created_at: "2026-11-09T10:00:00Z",
                        supersedes_id: null,
                        is_reverted: false,
                    },
                },
            ]),
        }),
    );
    await page.route("**/api/**/change-requests/production/", (route) => {
        proposalBodies.push(route.request().postDataJSON());
        return route.fulfill({
            status: 201,
            json: answer("ChangeRequestOutput", {
                id: 601,
                kind: "production",
                status: "pending",
                plant_id: 23,
                region_id: 11,
                plant_name: "Roof 5 kW",
                configuration_id: 31,
                timezone: "Europe/Istanbul",
                item_count: 2,
                period_start: "2026-11-09T08:00:00Z",
                period_end: "2026-11-09T10:00:00Z",
                incident_action: null,
                incident_title: null,
                proposed_by: { name: "Viewer" },
                created_at: "2026-11-09T12:00:00Z",
                reason: "Mixed batch",
                reviewed_by: null,
                closed_at: null,
                decision_reason: "",
                former_member: false,
                can_review: false,
                can_withdraw: true,
                unread: false,
                display_units: small5KwUnits,
                conflict: null,
                review_fingerprint: null,
                incident: null,
                production_items: [],
            }),
        });
    });

    await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
    await page.getByRole("button", { name: /^Edit 11:00/ }).click();
    await expect(
        page.getByLabel(/Actual production for .* \(kWh\)/),
    ).toHaveValue("1.005");
    await page.getByLabel("Status").selectOption("curtailed");
    await page.getByRole("button", { name: "Add to change request" }).click();

    await page
        .getByRole("button", { name: /Edit the correction for 11:00/ })
        .click();
    await expect(
        page.getByLabel(/Actual production for .* \(kWh\)/),
    ).toHaveValue("1.005");
    await page.getByLabel("Status").selectOption("outage");
    await page
        .getByRole("button", { name: "Update in change request" })
        .click();

    await page.getByRole("button", { name: /^Edit 12:00/ }).click();
    await page.getByLabel(/Actual production for .* \(kWh\)/).fill("24.45");
    await page.getByRole("button", { name: "Add to change request" }).click();

    await page.getByLabel(/Reason/i).fill("Mixed batch");
    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect.poll(() => proposalBodies.length).toBe(1);
    expect(proposalBodies[0]).toMatchObject({
        unit: "MWh",
        changes: [
            expect.objectContaining({
                energy: exactEnergy,
                quality: "outage",
            }),
            expect.objectContaining({
                energy: 0.02445,
                quality: "valid",
            }),
        ],
    });
});

test("production editor reformats untouched energy on same-unit tier change and enforces browser hourly step", async ({
    page,
}) => {
    await page.clock.install({ time: instant });
    let livePlant: Mock<Schemas["PlantOutput"]> = ROOF_800_PLANT;
    const submitted: unknown[] = [];
    const apiMock = await setupPlantApi(page, {
        language: "en",
        getPlant: () => livePlant,
    });
    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: nativeProductionHistory("2026-11-09", "Europe/Istanbul", [
                {
                    starts_at: "2026-11-09T08:00:00Z",
                    ends_at: "2026-11-09T09:00:00Z",
                    can_edit: true,
                    revision_id: 10,
                    effective: {
                        energy_mwh: 0.123456,
                        quality: "valid",
                        source: "manual",
                        source_kind: "manual",
                        provisional: false,
                        aggregated: false,
                    },
                    observation: {
                        id: 10,
                        configuration_id: 31,
                        measurement_basis: "ac_generation",
                        starts_at: "2026-11-09T08:00:00Z",
                        ends_at: "2026-11-09T09:00:00Z",
                        energy_mwh: 0.123456,
                        quality: "valid",
                        source: "manual",
                        created_at: "2026-11-09T10:00:00Z",
                        supersedes_id: null,
                        is_reverted: false,
                    },
                },
            ]),
        }),
    );
    await page.route("**/api/**/production/changes/", (route) => {
        submitted.push(route.request().postDataJSON());
        return route.fulfill({ json: { created: 1, ids: [12] } });
    });

    await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
    await page.getByRole("button", { name: /^Edit 11:00/ }).click();
    const input = page.getByLabel(/Actual production for .* \(kWh\)/);
    await expect(input).toHaveValue("123.456");
    await expect(page.getByText("= 0.123456\u00a0MWh")).toBeVisible();

    // Background plant poll changes tier from 800 kW (0 dec) to 30 kW (1 dec) within kWh
    livePlant = { ...ROOF_800_PLANT, display_units: unlicensed30KwUnits };
    await triggerPoll(page, apiMock.sitesReads);
    await expect(input).toHaveValue("123.456");
    await page.getByLabel("Status").selectOption("curtailed");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => submitted.length).toBe(1);
    expect(submitted[0]).toMatchObject({
        unit: "MWh",
        changes: [
            expect.objectContaining({
                energy: 0.123456,
                quality: "curtailed",
            }),
        ],
    });

    // Browser step check on 800 kW (whole kWh only)
    livePlant = ROOF_800_PLANT;
    await triggerPoll(page, apiMock.sitesReads);
    await page.getByRole("button", { name: /^Edit 11:00/ }).click();
    await input.fill("123.45");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.getByText("Enter a whole number.", { exact: true }),
    ).toBeVisible();
    expect(submitted).toHaveLength(1);

    await input.fill("1.200");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.getByText("Check the dot in 1.200: remove it for 1200 kWh.", {
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Use 1200 kWh", exact: true }),
    ).toBeVisible();
    await expect(page.getByRole("button", { name: /Use 1\.2/ })).toHaveCount(0);

    // Browser step check on 30 kW (1 decimal)
    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    livePlant = { ...ROOF_800_PLANT, display_units: unlicensed30KwUnits };
    await triggerPoll(page, apiMock.sitesReads);
    await page.getByRole("button", { name: /^Edit 11:00/ }).click();
    await input.fill("24.45");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.getByText("Enter up to 1 decimal place.", {
            exact: true,
        }),
    ).toBeVisible();
    expect(submitted).toHaveLength(1);

    await input.fill("24.4");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => submitted.length).toBe(2);
    expect(submitted[1]).toMatchObject({
        unit: "kWh",
        changes: [expect.objectContaining({ energy: 24.4 })],
    });
});

test("separator prompts format both choices with fixed decimals on 30 kW TR and licensed MWh EN", async ({
    page,
}) => {
    const submittedTr: unknown[] = [];
    await setupPlantApi(page, { language: "tr", currentPlant: ROOF_30_PLANT });
    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: nativeProductionHistory("2026-11-09", "Europe/Istanbul", [
                {
                    starts_at: "2026-11-09T08:00:00Z",
                    ends_at: "2026-11-09T09:00:00Z",
                    can_edit: true,
                    revision_id: 10,
                    effective: {
                        energy_mwh: 0.024,
                        quality: "valid",
                        source: "manual",
                        source_kind: "manual",
                        provisional: false,
                        aggregated: false,
                    },
                    observation: null,
                },
            ]),
        }),
    );
    await page.route("**/api/**/production/changes/", (route) => {
        submittedTr.push(route.request().postDataJSON());
        return route.fulfill({ json: { created: 1, ids: [13] } });
    });

    await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
    await page.getByRole("button", { name: /11:00.*düzenle/i }).click();
    const inputTr = page.getByLabel(/gerçekleşen üretim \(kWh\)/i);
    await expect(inputTr).toHaveValue("24,0");
    await inputTr.fill("24,45");
    await page.getByRole("button", { name: "Kaydet", exact: true }).click();
    await expect(
        page.getByText("En fazla 1 ondalık basamak girin.", {
            exact: true,
        }),
    ).toBeVisible();
    await inputTr.fill("1.200");
    await page.getByRole("button", { name: "Kaydet", exact: true }).click();
    await expect(
        page.getByText(
            "1.200 içindeki noktayı kontrol edin: 1200,0 kWh için noktayı kaldırın ya da 1,2 kWh olarak onaylayın.",
            { exact: true },
        ),
    ).toBeVisible();
    const trButtons = page.locator(".field-dot-warning button");
    await expect(trButtons.nth(0)).toHaveText("1200,0 kWh kullan");
    await expect(trButtons.nth(1)).toHaveText("1,2 kWh kullan");
    await trButtons.nth(1).click();
    await page.getByRole("button", { name: "Kaydet", exact: true }).click();
    await expect.poll(() => submittedTr.length).toBe(1);
    expect(submittedTr[0]).toMatchObject({
        unit: "kWh",
        changes: [expect.objectContaining({ energy: 1.2 })],
    });

    const submittedEn: unknown[] = [];
    const licensedPlant: Mock<Schemas["PlantOutput"]> = {
        ...ROOF_800_PLANT,
        name: "Licensed 12 MW",
        display_units: licensed100MwUnits,
    };
    await page.unrouteAll({ behavior: "ignoreErrors" });
    await setupPlantApi(page, { language: "en", currentPlant: licensedPlant });
    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: nativeProductionHistory("2026-11-09", "Europe/Istanbul", [
                {
                    starts_at: "2026-11-09T08:00:00Z",
                    ends_at: "2026-11-09T09:00:00Z",
                    can_edit: true,
                    revision_id: 10,
                    effective: {
                        energy_mwh: 1.5,
                        quality: "valid",
                        source: "manual",
                        source_kind: "manual",
                        provisional: false,
                        aggregated: false,
                    },
                    observation: null,
                },
            ]),
        }),
    );
    await page.route("**/api/**/production/changes/", (route) => {
        submittedEn.push(route.request().postDataJSON());
        return route.fulfill({ json: { created: 1, ids: [14] } });
    });

    await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
    await page.getByRole("button", { name: /^Edit 11:00/ }).click();
    const inputEn = page.getByLabel(/Actual production for .* \(MWh\)/);
    await expect(inputEn).toHaveValue("1.500");
    await inputEn.fill("1.2345");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.getByText("Enter up to 3 decimal places.", {
            exact: true,
        }),
    ).toBeVisible();
    await inputEn.fill("1,500");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.getByText(
            "Check the comma in 1,500: remove it for 1500.000 MWh, or confirm 1.500 MWh.",
            { exact: true },
        ),
    ).toBeVisible();
    const enButtons = page.locator(".field-dot-warning button");
    await expect(enButtons.nth(0)).toHaveText("Use 1500.000 MWh");
    await expect(enButtons.nth(1)).toHaveText("Use 1.500 MWh");
    await inputEn.fill("1.234");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => submittedEn.length).toBe(1);
    expect(submittedEn[0]).toMatchObject({
        unit: "MWh",
        changes: [expect.objectContaining({ energy: 1.234 })],
    });
});

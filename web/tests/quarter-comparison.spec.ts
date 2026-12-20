import { accessibilityViolations } from "./support/accessibility";
import {
    hourlyComparison,
    methodDate,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { withFont } from "./support/font";
import { expect, test } from "./support/test";
import { defaultDisplayUnits, paged, plant, region } from "./support/workspace";

const comparison = `${plantPath}/production/?view=comparison`;
const kwhUnits = {
    ...defaultDisplayUnits,
    regime: "unlicensed" as const,
    energy: "kWh" as const,
    power: "kW" as const,
    dc_power: "kWp" as const,
    ac_power: "kW AC" as const,
    scale: 1000 as const,
    summary_decimals: 0,
    summary_step: 1,
    hourly_decimals: 2,
    hourly_step: 0.01,
};

async function routeQuarterPlant(
    page: Parameters<typeof mockHourlyComparison>[0],
    units: typeof defaultDisplayUnits | typeof kwhUnits = defaultDisplayUnits,
) {
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    plant: {
                        ...plant,
                        forecast_interval_minutes: 15,
                        display_units: units,
                    },
                },
            ]),
        }),
    );
}

function quarterDayData(
    date: string,
    {
        withPlan = false,
        verdict = {
            closer: "forecast" as const,
            margin_mwh: 0.01,
            error_reduction_percent: 71,
        },
        hourlyMae = { forecast: 0, plan: 0.01 },
        units = defaultDisplayUnits,
    }: {
        withPlan?: boolean;
        verdict?: {
            closer: "forecast" | "plan" | "equal";
            margin_mwh: number;
            error_reduction_percent: number | null;
        };
        hourlyMae?: { forecast: number; plan: number };
        units?: typeof defaultDisplayUnits | typeof kwhUnits;
    } = {},
) {
    const slot = "2026-11-10T06:50:00Z";
    const quarterRows = [
        {
            start: `${date}T09:00:00+03:00`,
            end: `${date}T09:15:00+03:00`,
            measured_energy_mwh: 0.309,
            predicted_energy_mwh: 0.309,
            error_mwh: 0.001,
            provisional_production: false,
            scored: true,
        },
        {
            start: `${date}T09:15:00+03:00`,
            end: `${date}T09:30:00+03:00`,
            measured_energy_mwh: 0.308,
            predicted_energy_mwh: 0.309,
            error_mwh: 0.001,
            provisional_production: false,
            scored: true,
        },
        {
            start: `${date}T09:30:00+03:00`,
            end: `${date}T09:45:00+03:00`,
            measured_energy_mwh: 0.309,
            predicted_energy_mwh: 0.309,
            error_mwh: 0,
            provisional_production: false,
            scored: true,
        },
        {
            start: `${date}T09:45:00+03:00`,
            end: `${date}T10:00:00+03:00`,
            measured_energy_mwh: 0.308,
            predicted_energy_mwh: 0.309,
            error_mwh: 0.001,
            provisional_production: false,
            scored: true,
        },
    ];
    const planComparison = withPlan
        ? {
              source: "first_kgup" as const,
              measurement_basis: "net_export" as const,
              measurement_basis_matches: true,
              decision_at: null,
              comparison_cutoff_at: "2026-11-10T11:00:00Z",
              forecast_basis: null,
              forecast_slot_at: slot,
              forecast_issued_at: "2026-11-10T06:15:00Z",
              forecast_calculated_at: null,
              forecast_configuration_assumed: false,
              planned_hours: 1,
              matched_hours: 1,
              planned_energy_mwh: 1.23,
              plan_error_mwh: -0.01,
              plan_hourly_mae_mwh: hourlyMae.plan,
              forecast_hourly_mae_mwh: hourlyMae.forecast,
              hourly_verdict: verdict,
              daily_verdict: verdict,
              hours: [
                  {
                      start: `${date}T09:00:00+03:00`,
                      end: `${date}T10:00:00+03:00`,
                      planned_energy_mwh: 1.227,
                      forecast_energy_mwh: 1.236,
                      actual_energy_mwh: 1.234,
                      plan_error_mwh: -0.007,
                      forecast_error_mwh: 0.002,
                      closer:
                          verdict.closer === "equal"
                              ? ("equal" as const)
                              : ("forecast" as const),
                      provisional_production: false,
                      scored: true,
                      plan_cost: null,
                      pyracast_cost: null,
                      savings: null,
                      currency: null,
                  },
              ],
          }
        : null;
    return {
        ...hourlyComparison(),
        display_units: units,
        start_date: date,
        end_date: date,
        comparison_interval_minutes: 15 as const,
        requested_days: 1,
        matched_days: 1,
        daily_mae_mwh: 0.02,
        matched_intervals: 4,
        interval_mae_mw: 0.01,
        plan_comparison: {
            mode: "automatic" as const,
            source: "first_kgup" as const,
            availability: withPlan
                ? ("available" as const)
                : ("not_applicable" as const),
            live_forecast_days: withPlan ? 1 : 0,
            historical_forecast_days: 0,
            historical_assumed_days: 0,
            incompatible_plan_days: 0,
            matched_hours: withPlan ? 1 : 0,
            planned_hours: withPlan ? 1 : 0,
            provisional_hours: 0,
            compared_hour_days: withPlan ? 1 : 0,
            forecast_closer_days:
                withPlan && verdict.closer === "forecast" ? 1 : 0,
            plan_closer_days: withPlan && verdict.closer === "plan" ? 1 : 0,
            equal_days: withPlan && verdict.closer === "equal" ? 1 : 0,
            compared_plan_days: withPlan ? 1 : 0,
            forecast_hourly_mae_mwh: withPlan ? hourlyMae.forecast : null,
            plan_hourly_mae_mwh: withPlan ? hourlyMae.plan : null,
            forecast_hourly_error_sum_mwh: withPlan ? 0.02 : null,
            plan_hourly_error_sum_mwh: withPlan ? 0.08 : null,
            forecast_daily_mae_mwh: withPlan ? 0.02 : null,
            plan_daily_mae_mwh: withPlan ? 0.08 : null,
            hourly_verdict: withPlan ? verdict : null,
            hourly_total_verdict: withPlan ? verdict : null,
            daily_verdict: withPlan ? verdict : null,
            financial_scenario: null,
        },
        days: [
            {
                date,
                status: "matched" as const,
                reason: null,
                comparison_interval_minutes: 15 as const,
                issue: {
                    slot_at: slot,
                    issued_at: "2026-11-10T06:15:00Z",
                },
                forecast_slot_at: slot,
                forecast_basis: null,
                measured_energy_mwh: 1.23,
                predicted_energy_mwh: 1.24,
                error_mwh: 0.01,
                provisional_production: "none" as const,
                matched_intervals: 4,
                interval_mae_mw: 0.01,
                hours: quarterRows,
                plan_comparison: planComparison,
            },
        ],
    };
}

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";

    test(`single quarter day without plan uses quarter labels and server error in ${language}`, async ({
        page,
    }) => {
        await mockHourlyComparison(page, language, "viewer", () =>
            quarterDayData(methodDate, { withPlan: false, units: kwhUnits }),
        );
        await routeQuarterPlant(page, kwhUnits);
        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto(`${comparison}&start=${methodDate}&end=${methodDate}`);
        await expect(
            page.getByRole("heading", {
                name: tr
                    ? "Ortalama 15 dakikalık hata (kW)"
                    : "Average 15-minute error (kW)",
                exact: true,
            }),
        ).toBeVisible();
        await expect(
            page.getByText(tr ? "4 çeyrek saat" : "4 quarter hours", {
                exact: true,
            }),
        ).toBeVisible();
        await expect(
            page.locator("details > summary", {
                hasText: tr
                    ? "15 dakikalık karşılaştırma (kWh)"
                    : "15-minute comparison (kWh)",
            }),
        ).toBeVisible();
        // First quarter row shows 309.00 vs 309.00 with server unrounded difference +1.00
        const firstRow = page.locator(".comparison-hours tbody tr").first();
        await expect(firstRow).toContainText(tr ? "+1,00" : "+1.00");
        await withFont(page, null, async () => {
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBe(390);
        });
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`all-quarter range shows 15-minute range card and daily column in ${language}`, async ({
        page,
    }) => {
        const day1 = quarterDayData("2026-11-10", {
            withPlan: false,
            units: kwhUnits,
        });
        const day2 = quarterDayData(methodDate, {
            withPlan: false,
            units: kwhUnits,
        });
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...day2,
            start_date: "2026-11-10",
            end_date: methodDate,
            requested_days: 2,
            matched_days: 2,
            matched_intervals: 8,
            days: [day1.days[0]!, day2.days[0]!],
        }));
        await routeQuarterPlant(page, kwhUnits);
        await page.goto(`${comparison}&start=2026-11-10&end=${methodDate}`);
        await expect(
            page.getByRole("heading", {
                name: tr ? "15 dakikalık hata" : "15-minute error",
                exact: true,
            }),
        ).toBeVisible();
        await expect(
            page.getByRole("columnheader", {
                name: tr
                    ? "Ortalama 15 dakikalık hata (kW)"
                    : "Average 15-minute error (kW)",
                exact: true,
            }),
        ).toBeVisible();
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`mixed range stays strictly hourly with no quarter wording in ${language}`, async ({
        page,
    }) => {
        await mockHourlyComparison(page, language, "viewer", () =>
            hourlyComparison(),
        );
        await page.goto(`${comparison}&start=2026-11-09&end=${methodDate}`);
        await expect(
            page.getByText(/15-minute|15 dakikalık|quarter hour|çeyrek saat/i),
        ).toHaveCount(0);
        await expect(
            page.getByRole("columnheader", {
                name: tr
                    ? "Ortalama saatlik hata (MW)"
                    : "Average hourly error (MW)",
                exact: true,
            }),
        ).toBeVisible();
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`quarter day with hourly plan keeps tables separate, honours server 71% verdict and E1 tie, and adds zero controls in ${language}`, async ({
        page,
    }) => {
        let mode: "plan" | "e1_tie" | "hourly" = "plan";
        await mockHourlyComparison(page, language, "admin", () => {
            if (mode === "hourly") {
                const base = hourlyComparison();
                const day = base.days.at(-1)!;
                return {
                    ...base,
                    start_date: methodDate,
                    end_date: methodDate,
                    requested_days: 1,
                    days: [day],
                };
            }
            return quarterDayData(methodDate, {
                withPlan: true,
                verdict:
                    mode === "e1_tie"
                        ? {
                              closer: "equal",
                              margin_mwh: 0,
                              error_reduction_percent: null,
                          }
                        : {
                              closer: "forecast",
                              margin_mwh: 0.01,
                              error_reduction_percent: 71,
                          },
                hourlyMae:
                    mode === "e1_tie"
                        ? { forecast: 0, plan: 0 }
                        : { forecast: 0, plan: 0.01 },
            });
        });

        // Capture hourly control count at 390 and 1280 for parity check
        mode = "hourly";
        const controlCounts: Record<number, number> = {};
        for (const width of [390, 1280]) {
            await page.setViewportSize({ width, height: 844 });
            await page.goto(
                `${comparison}&start=${methodDate}&end=${methodDate}`,
            );
            await expect(page.locator(".comparison-day")).toBeVisible();
            controlCounts[width] = await page
                .locator(
                    ".comparison-results button, .comparison-results summary, .comparison-results select, .comparison-results input",
                )
                .count();
        }

        // Now verify quarter day with plan
        mode = "plan";
        for (const width of [390, 1280]) {
            await page.setViewportSize({ width, height: 844 });
            await page.goto(
                `${comparison}&start=${methodDate}&end=${methodDate}`,
            );
            await expect(page.locator(".comparison-day details")).toHaveCount(
                1,
            );
            await expect(
                page.locator(".comparison-day details > summary"),
            ).toHaveText(
                tr
                    ? "15 dakikalık karşılaştırma (MWh)"
                    : "15-minute comparison (MWh)",
            );
            await expect(
                page.locator(".comparison-plan-hours > h4"),
            ).toHaveText(
                tr ? "Saatlik karşılaştırma (MWh)" : "Hourly comparison (MWh)",
            );
            // Quarter table has 3 columns (no plan column); plan table has 4 columns
            await expect(
                page.locator(
                    ".comparison-day details .comparison-hours thead th",
                ),
            ).toHaveCount(3);
            await expect(
                page.locator(
                    ".comparison-plan-hours .comparison-hours thead th",
                ),
            ).toHaveCount(4);
            // Zero added interactive controls
            const quarterControls = await page
                .locator(
                    ".comparison-results button, .comparison-results summary, .comparison-results select, .comparison-results input",
                )
                .count();
            expect(quarterControls).toBe(controlCounts[width]);
            if (width === 390) {
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBe(390);
            }
        }

        // Server-driven 71% share in range view (not 100%)
        await mockHourlyComparison(page, language, "admin", () => {
            const d1 = quarterDayData("2026-11-10", { withPlan: true });
            const d2 = quarterDayData(methodDate, { withPlan: true });
            return {
                ...d2,
                start_date: "2026-11-10",
                end_date: methodDate,
                requested_days: 2,
                matched_days: 2,
                matched_intervals: 8,
                plan_comparison: {
                    ...d2.plan_comparison,
                    compared_hour_days: 2,
                    compared_plan_days: 2,
                    matched_hours: 2,
                    forecast_closer_days: 2,
                    forecast_hourly_error_sum_mwh: 0.04,
                    plan_hourly_error_sum_mwh: 0.15,
                    hourly_verdict: {
                        closer: "forecast",
                        margin_mwh: 0.01,
                        error_reduction_percent: 71,
                    },
                    hourly_total_verdict: {
                        closer: "forecast",
                        margin_mwh: 0.11,
                        error_reduction_percent: 71,
                    },
                },
                days: [d1.days[0]!, d2.days[0]!],
            };
        });
        await page.goto(`${comparison}&start=2026-11-10&end=${methodDate}`);
        await expect(
            page.getByText(
                tr
                    ? "Pyracast gerçekleşene ortalamada 0,01 MW daha yakındı (%71 daha az hata)."
                    : "Pyracast was 0.01 MW closer to actual on average (71% less error).",
            ),
        ).toBeVisible();
        await expect(page.getByText(/100%|%100/)).toHaveCount(0);
        expect(await accessibilityViolations(page)).toEqual([]);

        // E1 sub-half-unit tie: "equally close" wording, zero highlight
        await mockHourlyComparison(page, language, "admin", () =>
            quarterDayData(methodDate, {
                withPlan: true,
                verdict: {
                    closer: "equal",
                    margin_mwh: 0,
                    error_reduction_percent: null,
                },
                hourlyMae: { forecast: 0, plan: 0 },
            }),
        );
        await page.goto(`${comparison}&start=${methodDate}&end=${methodDate}`);
        await expect(
            page.getByText(
                tr
                    ? "İkisi de aynı yakınlıktaydı."
                    : "Both were equally close.",
                { exact: true },
            ),
        ).toHaveCount(2);
        await expect(page.locator(".comparison-results strong")).toHaveCount(0);
        expect(await accessibilityViolations(page)).toEqual([]);
    });
}

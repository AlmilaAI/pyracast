import { accessibilityViolations } from "./support/accessibility";
import {
    hourlyComparison,
    methodDate,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { withFont } from "./support/font";
import { expect, test } from "./support/test";
import {
    defaultDisplayUnits,
    firstAccount,
    missingPerformanceDay,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
    unlicensed800KwUnits,
} from "./support/workspace";

const comparison = `${plantPath}/production/?view=comparison`;
type Units = typeof defaultDisplayUnits;

type RawQuarter = {
    start: string;
    end: string;
    actualMwh: number;
    forecastMwh: number;
};

type RawPlanHour = {
    start: string;
    end: string;
    actualMwh: number;
    forecastMwh: number;
    planMwh: number;
};

type Verdict = {
    closer: "forecast" | "plan" | "equal";
    margin_mwh: number;
    error_reduction_percent: number | null;
};

// Rounds half away from zero at the MWh quantum matching DisplayUnits (summary or hourly).
function roundHalfUp(value: number, decimals: number): number {
    const factor = 10 ** decimals;
    const rounded =
        Math.sign(value) *
        (Math.floor(Math.abs(value) * factor + 0.5 + 1e-12) / factor);
    return Object.is(rounded, -0) ? 0 : rounded;
}

function mwhDecimals(units: Units, kind: "summary" | "hourly"): number {
    const base =
        kind === "summary" ? units.summary_decimals : units.hourly_decimals;
    return base + (units.scale === 1000 ? 3 : 0);
}

function serverVerdict(
    forecastErrors: number[],
    planErrors: number[],
    units: Units,
    mean = true,
): Verdict | null {
    if (
        forecastErrors.length === 0 ||
        forecastErrors.length !== planErrors.length
    )
        return null;
    const sumF = forecastErrors.reduce((acc, v) => acc + Math.abs(v), 0);
    const sumP = planErrors.reduce((acc, v) => acc + Math.abs(v), 0);
    const rawMargin = mean
        ? Math.abs(sumP - sumF) / forecastErrors.length
        : Math.abs(sumP - sumF);
    const margin = roundHalfUp(rawMargin, mwhDecimals(units, "summary"));
    if (margin === 0) {
        return {
            closer: "equal",
            margin_mwh: 0,
            error_reduction_percent: null,
        };
    }
    const closer = sumF < sumP ? "forecast" : "plan";
    const larger = Math.max(sumF, sumP);
    const pct = Math.floor(
        (Math.abs(sumP - sumF) / larger) * 100 + 0.5 + 1e-12,
    );
    return {
        closer,
        margin_mwh: margin,
        error_reduction_percent: pct,
    };
}

function deriveQuarterDay(
    date: string,
    {
        units,
        quarters,
        planHours,
    }: {
        units: Units;
        quarters: RawQuarter[];
        planHours?: RawPlanHour[];
    },
) {
    const slot = "2026-11-10T06:50:00Z";
    const sDec = mwhDecimals(units, "summary");
    const hDec = mwhDecimals(units, "hourly");

    const actualTotal = quarters.reduce((acc, q) => acc + q.actualMwh, 0);
    const forecastTotal = quarters.reduce((acc, q) => acc + q.forecastMwh, 0);
    const dailyError = forecastTotal - actualTotal;
    const quarterPowerErrors = quarters.map(
        (q) => Math.abs(q.forecastMwh - q.actualMwh) * 4,
    );
    const quarterMae =
        quarterPowerErrors.reduce((acc, e) => acc + e, 0) /
        quarterPowerErrors.length;

    const hours = quarters.map((q) => ({
        start: q.start,
        end: q.end,
        measured_energy_mwh: roundHalfUp(q.actualMwh, hDec),
        predicted_energy_mwh: roundHalfUp(q.forecastMwh, hDec),
        error_mwh: roundHalfUp(q.forecastMwh - q.actualMwh, hDec),
        provisional_production: false,
        scored: true,
    }));

    let planComparison = null;
    let planSummaryStats: {
        forecastErrors: number[];
        planErrors: number[];
        dailyForecastError: number;
        dailyPlanError: number;
        hourlyVerdict: Verdict;
        dailyVerdict: Verdict;
    } | null = null;

    if (planHours && planHours.length > 0) {
        const planTotal = planHours.reduce((acc, h) => acc + h.planMwh, 0);
        const rawPlanError = planTotal - actualTotal;
        const forecastErrs = planHours.map((h) => h.forecastMwh - h.actualMwh);
        const planErrs = planHours.map((h) => h.planMwh - h.actualMwh);
        const forecastHourlyMae =
            forecastErrs.reduce((acc, e) => acc + Math.abs(e), 0) /
            forecastErrs.length;
        const planHourlyMae =
            planErrs.reduce((acc, e) => acc + Math.abs(e), 0) / planErrs.length;
        const hourlyVerdict = serverVerdict(
            forecastErrs,
            planErrs,
            units,
            true,
        )!;
        const dailyVerdict = serverVerdict(
            [dailyError],
            [rawPlanError],
            units,
            false,
        )!;

        planSummaryStats = {
            forecastErrors: forecastErrs,
            planErrors: planErrs,
            dailyForecastError: dailyError,
            dailyPlanError: rawPlanError,
            hourlyVerdict,
            dailyVerdict,
        };

        planComparison = {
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
            planned_hours: planHours.length,
            matched_hours: planHours.length,
            planned_energy_mwh: roundHalfUp(planTotal, sDec),
            plan_error_mwh: roundHalfUp(rawPlanError, sDec),
            plan_hourly_mae_mwh: roundHalfUp(planHourlyMae, sDec),
            forecast_hourly_mae_mwh: roundHalfUp(forecastHourlyMae, sDec),
            hourly_verdict: hourlyVerdict,
            daily_verdict: dailyVerdict,
            hours: planHours.map((h) => {
                const fErr = h.forecastMwh - h.actualMwh;
                const pErr = h.planMwh - h.actualMwh;
                const rowMargin = roundHalfUp(
                    Math.abs(Math.abs(pErr) - Math.abs(fErr)),
                    hDec,
                );
                const closer: "forecast" | "plan" | "equal" =
                    rowMargin === 0
                        ? "equal"
                        : Math.abs(fErr) < Math.abs(pErr)
                          ? "forecast"
                          : "plan";
                return {
                    start: h.start,
                    end: h.end,
                    planned_energy_mwh: roundHalfUp(h.planMwh, hDec),
                    forecast_energy_mwh: roundHalfUp(h.forecastMwh, hDec),
                    actual_energy_mwh: roundHalfUp(h.actualMwh, hDec),
                    plan_error_mwh: roundHalfUp(pErr, hDec),
                    forecast_error_mwh: roundHalfUp(fErr, hDec),
                    closer,
                    provisional_production: false,
                    scored: true,
                    plan_cost: null,
                    pyracast_cost: null,
                    savings: null,
                    currency: null,
                };
            }),
        };
    }

    return {
        day: {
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
            measured_energy_mwh: roundHalfUp(actualTotal, sDec),
            predicted_energy_mwh: roundHalfUp(forecastTotal, sDec),
            error_mwh: roundHalfUp(dailyError, sDec),
            provisional_production: "none" as const,
            matched_intervals: quarters.length,
            interval_mae_mw: roundHalfUp(quarterMae, sDec),
            hours,
            plan_comparison: planComparison,
        },
        raw: {
            dailyError,
            quarterPowerErrors,
            planSummaryStats,
        },
    };
}

function buildQuarterPerformance(
    units: Units,
    builtDays: ReturnType<typeof deriveQuarterDay>[],
) {
    const sDec = mwhDecimals(units, "summary");
    const allQuarterErrors = builtDays.flatMap((d) => d.raw.quarterPowerErrors);
    const dailyMae =
        builtDays.reduce((acc, d) => acc + Math.abs(d.raw.dailyError), 0) /
        builtDays.length;
    const intervalMae =
        allQuarterErrors.reduce((acc, e) => acc + e, 0) /
        allQuarterErrors.length;
    const planDays = builtDays
        .map((d) => d.raw.planSummaryStats)
        .filter((s): s is NonNullable<typeof s> => s !== null);
    const hasPlan = planDays.length > 0;
    const allForecastHourly = planDays.flatMap((p) => p.forecastErrors);
    const allPlanHourly = planDays.flatMap((p) => p.planErrors);
    const allForecastDaily = planDays.map((p) => p.dailyForecastError);
    const allPlanDaily = planDays.map((p) => p.dailyPlanError);

    return {
        ...hourlyComparison(),
        display_units: units,
        start_date: builtDays[0]!.day.date,
        end_date: builtDays.at(-1)!.day.date,
        comparison_interval_minutes: 15 as const,
        requested_days: builtDays.length,
        matched_days: builtDays.length,
        daily_mae_mwh: roundHalfUp(dailyMae, sDec),
        matched_intervals: allQuarterErrors.length,
        interval_mae_mw: roundHalfUp(intervalMae, sDec),
        plan_comparison: {
            mode: "automatic" as const,
            source: "first_kgup" as const,
            availability: hasPlan
                ? ("available" as const)
                : ("not_applicable" as const),
            live_forecast_days: planDays.length,
            historical_forecast_days: 0,
            historical_assumed_days: 0,
            incompatible_plan_days: 0,
            matched_hours: allForecastHourly.length,
            planned_hours: allForecastHourly.length,
            provisional_hours: 0,
            compared_hour_days: planDays.length,
            forecast_closer_days: planDays.filter(
                (p) => p.hourlyVerdict.closer === "forecast",
            ).length,
            plan_closer_days: planDays.filter(
                (p) => p.hourlyVerdict.closer === "plan",
            ).length,
            equal_days: planDays.filter(
                (p) => p.hourlyVerdict.closer === "equal",
            ).length,
            compared_plan_days: planDays.length,
            forecast_hourly_mae_mwh: hasPlan
                ? roundHalfUp(
                      allForecastHourly.reduce(
                          (acc, e) => acc + Math.abs(e),
                          0,
                      ) / allForecastHourly.length,
                      sDec,
                  )
                : null,
            plan_hourly_mae_mwh: hasPlan
                ? roundHalfUp(
                      allPlanHourly.reduce((acc, e) => acc + Math.abs(e), 0) /
                          allPlanHourly.length,
                      sDec,
                  )
                : null,
            forecast_hourly_error_sum_mwh: hasPlan
                ? roundHalfUp(
                      allForecastHourly.reduce(
                          (acc, e) => acc + Math.abs(e),
                          0,
                      ),
                      sDec,
                  )
                : null,
            plan_hourly_error_sum_mwh: hasPlan
                ? roundHalfUp(
                      allPlanHourly.reduce((acc, e) => acc + Math.abs(e), 0),
                      sDec,
                  )
                : null,
            forecast_daily_mae_mwh: hasPlan
                ? roundHalfUp(
                      allForecastDaily.reduce(
                          (acc, e) => acc + Math.abs(e),
                          0,
                      ) / allForecastDaily.length,
                      sDec,
                  )
                : null,
            plan_daily_mae_mwh: hasPlan
                ? roundHalfUp(
                      allPlanDaily.reduce((acc, e) => acc + Math.abs(e), 0) /
                          allPlanDaily.length,
                      sDec,
                  )
                : null,
            hourly_verdict: hasPlan
                ? serverVerdict(allForecastHourly, allPlanHourly, units, true)
                : null,
            hourly_total_verdict: hasPlan
                ? serverVerdict(allForecastHourly, allPlanHourly, units, false)
                : null,
            daily_verdict: hasPlan
                ? serverVerdict(allForecastDaily, allPlanDaily, units, true)
                : null,
            financial_scenario: null,
        },
        days: builtDays.map((d) => d.day),
    };
}

// 800 kW unlicensed plant (summary_decimals = hourly_decimals = 0):
// Q1: 308.6 kWh actual (309) vs 309.4 kWh forecast (309) -> raw diff +0.8 kWh (+1 kWh).
function unlicensedQuarterInputs(date: string): RawQuarter[] {
    return [
        {
            start: `${date}T09:00:00+03:00`,
            end: `${date}T09:15:00+03:00`,
            actualMwh: 0.3086,
            forecastMwh: 0.3094,
        },
        {
            start: `${date}T09:15:00+03:00`,
            end: `${date}T09:30:00+03:00`,
            actualMwh: 0.312,
            forecastMwh: 0.316,
        },
        {
            start: `${date}T09:30:00+03:00`,
            end: `${date}T09:45:00+03:00`,
            actualMwh: 0.32,
            forecastMwh: 0.314,
        },
        {
            start: `${date}T09:45:00+03:00`,
            end: `${date}T10:00:00+03:00`,
            actualMwh: 0.3094,
            forecastMwh: 0.3166,
        },
    ];
}

// Licensed plant (summary_decimals = 2, hourly_decimals = 3):
// 2 hours of 1.234 actual / 1.236 forecast / 1.227 plan -> 71% error reduction.
function licensedPlanInputs(date: string): {
    quarters: RawQuarter[];
    planHours: RawPlanHour[];
} {
    const quarters: RawQuarter[] = [
        {
            start: `${date}T09:00:00+03:00`,
            end: `${date}T09:15:00+03:00`,
            actualMwh: 0.3085,
            forecastMwh: 0.309,
        },
        {
            start: `${date}T09:15:00+03:00`,
            end: `${date}T09:30:00+03:00`,
            actualMwh: 0.3085,
            forecastMwh: 0.309,
        },
        {
            start: `${date}T09:30:00+03:00`,
            end: `${date}T09:45:00+03:00`,
            actualMwh: 0.3085,
            forecastMwh: 0.309,
        },
        {
            start: `${date}T09:45:00+03:00`,
            end: `${date}T10:00:00+03:00`,
            actualMwh: 0.3085,
            forecastMwh: 0.309,
        },
        {
            start: `${date}T10:00:00+03:00`,
            end: `${date}T10:15:00+03:00`,
            actualMwh: 0.3085,
            forecastMwh: 0.309,
        },
        {
            start: `${date}T10:15:00+03:00`,
            end: `${date}T10:30:00+03:00`,
            actualMwh: 0.3085,
            forecastMwh: 0.309,
        },
        {
            start: `${date}T10:30:00+03:00`,
            end: `${date}T10:45:00+03:00`,
            actualMwh: 0.3085,
            forecastMwh: 0.309,
        },
        {
            start: `${date}T10:45:00+03:00`,
            end: `${date}T11:00:00+03:00`,
            actualMwh: 0.3085,
            forecastMwh: 0.309,
        },
    ];
    const planHours: RawPlanHour[] = [
        {
            start: `${date}T09:00:00+03:00`,
            end: `${date}T10:00:00+03:00`,
            actualMwh: 1.234,
            forecastMwh: 1.236,
            planMwh: 1.227,
        },
        {
            start: `${date}T10:00:00+03:00`,
            end: `${date}T11:00:00+03:00`,
            actualMwh: 1.234,
            forecastMwh: 1.236,
            planMwh: 1.227,
        },
    ];
    return { quarters, planHours };
}

// Sub-half-display-unit tie (E1): raw margin 0.0002 MWh (< 0.0005 hourly & < 0.005 summary).
function tieInputs(date: string): {
    quarters: RawQuarter[];
    planHours: RawPlanHour[];
} {
    const quarters: RawQuarter[] = [
        {
            start: `${date}T09:00:00+03:00`,
            end: `${date}T09:15:00+03:00`,
            actualMwh: 0.3,
            forecastMwh: 0.30505,
        },
        {
            start: `${date}T09:15:00+03:00`,
            end: `${date}T09:30:00+03:00`,
            actualMwh: 0.3,
            forecastMwh: 0.30505,
        },
        {
            start: `${date}T09:30:00+03:00`,
            end: `${date}T09:45:00+03:00`,
            actualMwh: 0.3,
            forecastMwh: 0.30505,
        },
        {
            start: `${date}T09:45:00+03:00`,
            end: `${date}T10:00:00+03:00`,
            actualMwh: 0.3,
            forecastMwh: 0.30505,
        },
        {
            start: `${date}T10:00:00+03:00`,
            end: `${date}T10:15:00+03:00`,
            actualMwh: 0.45,
            forecastMwh: 0.45505,
        },
        {
            start: `${date}T10:15:00+03:00`,
            end: `${date}T10:30:00+03:00`,
            actualMwh: 0.45,
            forecastMwh: 0.45505,
        },
        {
            start: `${date}T10:30:00+03:00`,
            end: `${date}T10:45:00+03:00`,
            actualMwh: 0.45,
            forecastMwh: 0.45505,
        },
        {
            start: `${date}T10:45:00+03:00`,
            end: `${date}T11:00:00+03:00`,
            actualMwh: 0.45,
            forecastMwh: 0.45505,
        },
    ];
    const planHours: RawPlanHour[] = [
        {
            start: `${date}T09:00:00+03:00`,
            end: `${date}T10:00:00+03:00`,
            actualMwh: 1.2,
            forecastMwh: 1.2202,
            planMwh: 1.22,
        },
        {
            start: `${date}T10:00:00+03:00`,
            end: `${date}T11:00:00+03:00`,
            actualMwh: 1.8,
            forecastMwh: 1.8202,
            planMwh: 1.82,
        },
    ];
    return { quarters, planHours };
}

async function routePlantInterval(
    page: Parameters<typeof mockHourlyComparison>[0],
    intervalMinutes: 15 | 60,
    units: Units = defaultDisplayUnits,
) {
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    plant: {
                        ...plant,
                        forecast_interval_minutes: intervalMinutes,
                        display_units: units,
                    },
                },
            ]),
        }),
    );
}

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";

    test(`single quarter day without plan uses consistent display policy, quarter labels and server error in ${language}`, async ({
        page,
    }) => {
        const perf = buildQuarterPerformance(unlicensed800KwUnits, [
            deriveQuarterDay(methodDate, {
                units: unlicensed800KwUnits,
                quarters: unlicensedQuarterInputs(methodDate),
            }),
        ]);
        await mockHourlyComparison(page, language, "viewer", () => perf);
        await routePlantInterval(page, 15, unlicensed800KwUnits);
        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto(`${comparison}&start=${methodDate}&end=${methodDate}`);

        await expect(
            page.getByRole("heading", {
                name: tr
                    ? "Ortalama 15 dakikalık hata"
                    : "Average 15-minute error",
                exact: true,
            }),
        ).toBeVisible();
        await expect(
            page.getByText(tr ? "4 çeyrek saat" : "4 quarter hours", {
                exact: true,
            }),
        ).toBeVisible();
        // No plan caption when no plan is present.
        await expect(
            page.getByText(
                tr
                    ? "Santral planı saatlik olduğu için saat bazında karşılaştırılır."
                    : "The plant plan is hourly, so it is compared by the hour.",
            ),
        ).toHaveCount(0);
        await expect(
            page.locator(".comparison-day details > summary", {
                hasText: tr
                    ? "15 dakikalık karşılaştırma (kWh)"
                    : "15-minute comparison (kWh)",
            }),
        ).toBeVisible();
        await expect(
            page
                .locator(".comparison-results")
                .getByText(
                    tr
                        ? "Değerin altındaki küçük rakam, gerçekleşenden farkıdır."
                        : "The small figure under a value is its difference from actual.",
                ),
        ).toHaveCount(1);
        // First quarter row shows 309 vs 309 with server unrounded difference +1.
        const firstRow = page.locator(".comparison-hours tbody tr").first();
        await expect(firstRow).toContainText("309");
        await expect(firstRow).toContainText("+1");
        await withFont(page, null, async () => {
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBe(390);
        });
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`all-quarter range shows consistent 15-minute range card and daily column in ${language}`, async ({
        page,
    }) => {
        const perf = buildQuarterPerformance(unlicensed800KwUnits, [
            deriveQuarterDay("2026-11-10", {
                units: unlicensed800KwUnits,
                quarters: unlicensedQuarterInputs("2026-11-10"),
            }),
            deriveQuarterDay(methodDate, {
                units: unlicensed800KwUnits,
                quarters: unlicensedQuarterInputs(methodDate),
            }),
        ]);
        await mockHourlyComparison(page, language, "viewer", () => perf);
        await routePlantInterval(page, 15, unlicensed800KwUnits);
        await page.goto(`${comparison}&start=2026-11-10&end=${methodDate}`);
        await expect(
            page.locator(".comparison-results").getByRole("heading", {
                name: tr
                    ? "Ortalama 15 dakikalık hata"
                    : "Average 15-minute error",
                exact: true,
            }),
        ).toHaveCount(2);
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

    test(`mixed range, pending range and hourly-fallback day on a 15-minute plant explain hourly fallback while hourly plants never do in ${language}`, async ({
        page,
    }) => {
        const rangeFallback = tr
            ? "Saatlik karşılaştırıldı; çünkü seçilen günlerden en az birinde 15 dakikalık değer yok."
            : "Compared hourly, because 15-minute values are missing for at least one selected day.";
        const dayFallback = tr
            ? "Saatlik karşılaştırıldı; çünkü bu günün 15 dakikalık değerleri yok."
            : "Compared hourly, because this day has no 15-minute values.";

        let scenario: "mixed" | "pending" | "singleFallback" = "mixed";
        await mockHourlyComparison(page, language, "viewer", () => {
            const base = hourlyComparison();
            if (scenario === "pending") {
                const pendingDay = {
                    ...missingPerformanceDay(methodDate),
                    reason: "production_not_in_yet" as const,
                };
                return {
                    ...base,
                    start_date: "2026-11-10",
                    end_date: methodDate,
                    requested_days: 2,
                    matched_days: 1,
                    days: [base.days[1]!, pendingDay],
                };
            }
            if (scenario === "singleFallback") {
                const single = base.days.at(-1)!;
                return {
                    ...base,
                    start_date: methodDate,
                    end_date: methodDate,
                    requested_days: 1,
                    matched_days: 1,
                    days: [single],
                };
            }
            return base;
        });
        await routePlantInterval(page, 15, defaultDisplayUnits);

        // 1. Mixed range on a 15-minute plant with settled hourly answer
        scenario = "mixed";
        await page.goto(`${comparison}&start=2026-11-09&end=${methodDate}`);
        await expect(
            page.getByText(rangeFallback, { exact: true }),
        ).toBeVisible();
        await expect(
            page.getByRole("columnheader", {
                name: tr
                    ? "Ortalama saatlik hata (MW)"
                    : "Average hourly error (MW)",
                exact: true,
            }),
        ).toBeVisible();
        expect(await accessibilityViolations(page)).toEqual([]);

        // 2. Pending range (quarter day + production_not_in_yet) on a 15-minute plant
        scenario = "pending";
        await page.goto(`${comparison}&start=2026-11-10&end=${methodDate}`);
        await expect(
            page.getByText(rangeFallback, { exact: true }),
        ).toBeVisible();
        await page
            .getByText(
                tr ? "Karşılaştırılamayan günler (1)" : "Days not compared (1)",
            )
            .click();
        await expect(
            page.getByText(
                tr
                    ? "Üretim değerleri henüz gelmedi"
                    : "Production values not in yet",
            ),
        ).toBeVisible();

        // 3. Single hourly-fallback day on a 15-minute plant
        scenario = "singleFallback";
        await page.goto(`${comparison}&start=${methodDate}&end=${methodDate}`);
        await expect(
            page.getByText(dayFallback, { exact: true }),
        ).toBeVisible();

        // 4. Hourly plant never shows either fallback line
        await routePlantInterval(page, 60, defaultDisplayUnits);
        scenario = "mixed";
        await page.goto(`${comparison}&start=2026-11-09&end=${methodDate}`);
        await expect(page.getByText(rangeFallback)).toHaveCount(0);
        await expect(page.getByText(dayFallback)).toHaveCount(0);
    });

    test(`quarter day with hourly plan puts plan table first, shows captions, honours 71% verdict and E1 tie on cards and daily list, and adds zero controls in ${language}`, async ({
        page,
    }) => {
        const planDay = deriveQuarterDay(methodDate, {
            units: defaultDisplayUnits,
            ...licensedPlanInputs(methodDate),
        });
        const planPerf = buildQuarterPerformance(defaultDisplayUnits, [
            planDay,
        ]);

        let mode: "plan" | "hourly" = "hourly";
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
            return planPerf;
        });
        await routePlantInterval(page, 60, defaultDisplayUnits);

        // Capture hourly control count at 390 and 1280 for parity check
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

        // Quarter day with plan: plan caption, hourly plan table BEFORE 15-minute table, shared difference caption, zero extra controls
        await routePlantInterval(page, 15, defaultDisplayUnits);
        mode = "plan";
        for (const width of [390, 1280]) {
            await page.setViewportSize({ width, height: 844 });
            await page.goto(
                `${comparison}&start=${methodDate}&end=${methodDate}`,
            );
            await expect(
                page.getByText(
                    tr
                        ? "Santral planı saatlik olduğu için saat bazında karşılaştırılır."
                        : "The plant plan is hourly, so it is compared by the hour.",
                    { exact: true },
                ),
            ).toBeVisible();
            await expect(
                page
                    .locator(".comparison-results")
                    .getByText(
                        tr
                            ? "Değerin altındaki küçük rakam, gerçekleşenden farkıdır."
                            : "The small figure under a value is its difference from actual.",
                        { exact: true },
                    ),
            ).toHaveCount(2);
            await expect(page.locator(".comparison-day details")).toHaveCount(
                1,
            );
            await expect(
                page.locator(".comparison-plan-hours > h4"),
            ).toHaveText(
                tr ? "Saatlik karşılaştırma (MWh)" : "Hourly comparison (MWh)",
            );
            await expect(
                page.locator(".comparison-day details > summary"),
            ).toHaveText(
                tr
                    ? "15 dakikalık karşılaştırma (MWh)"
                    : "15-minute comparison (MWh)",
            );
            // Hourly plan table precedes the 15-minute table in DOM order.
            const planBeforeQuarter = await page.evaluate(() => {
                const planSection = document.querySelector(
                    ".comparison-plan-hours",
                );
                const quarterDetails = document.querySelector(
                    ".comparison-day details",
                );
                if (!planSection || !quarterDetails) return false;
                return Boolean(
                    planSection.compareDocumentPosition(quarterDetails) &
                    Node.DOCUMENT_POSITION_FOLLOWING,
                );
            });
            expect(planBeforeQuarter).toBe(true);
            // Plan table has 4 columns; quarter table has 3 columns (never interleaved).
            await expect(
                page.locator(
                    ".comparison-plan-hours .comparison-hours thead th",
                ),
            ).toHaveCount(4);
            await expect(
                page.locator(
                    ".comparison-day details .comparison-hours thead th",
                ),
            ).toHaveCount(3);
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

        // Server-driven 71% share in 2-day range view (not 100%)
        const rangePlanPerf = buildQuarterPerformance(defaultDisplayUnits, [
            deriveQuarterDay("2026-11-10", {
                units: defaultDisplayUnits,
                ...licensedPlanInputs("2026-11-10"),
            }),
            deriveQuarterDay(methodDate, {
                units: defaultDisplayUnits,
                ...licensedPlanInputs(methodDate),
            }),
        ]);
        await mockHourlyComparison(
            page,
            language,
            "admin",
            () => rangePlanPerf,
        );
        await page.goto(`${comparison}&start=2026-11-10&end=${methodDate}`);
        await expect(
            page.getByText(
                tr
                    ? "Pyracast gerçekleşene ortalamada 0,01\u00a0MW daha yakındı (%71 daha az hata)."
                    : "Pyracast was 0.01\u00a0MW closer to actual on average (71% less error).",
            ),
        ).toBeVisible();
        await expect(
            page.locator(".comparison-results").getByText(/100%|%100/),
        ).toHaveCount(0);
        expect(await accessibilityViolations(page)).toEqual([]);

        // E1 sub-half-unit tie: "equally close" wording on cards AND "Equal" / "Eşit" in daily list, zero highlight
        const tieRangePerf = buildQuarterPerformance(defaultDisplayUnits, [
            deriveQuarterDay("2026-11-10", {
                units: defaultDisplayUnits,
                ...tieInputs("2026-11-10"),
            }),
            deriveQuarterDay(methodDate, {
                units: defaultDisplayUnits,
                ...tieInputs(methodDate),
            }),
        ]);
        await mockHourlyComparison(page, language, "admin", () => tieRangePerf);
        await page.goto(`${comparison}&start=2026-11-10&end=${methodDate}`);
        await expect(
            page
                .locator(".comparison-results")
                .getByText(
                    tr
                        ? "İkisi de aynı yakınlıktaydı."
                        : "Both were equally close.",
                    { exact: true },
                ),
        ).toHaveCount(3);
        const dailyListRows = page.locator(".comparison-list-table tbody tr");
        await expect(dailyListRows).toHaveCount(2);
        for (let i = 0; i < 2; i++) {
            await expect(dailyListRows.nth(i).locator("td")).toHaveText([
                tr ? "Eşit" : "Equal",
                tr ? "Eşit" : "Equal",
            ]);
        }
        await expect(page.locator(".comparison-results strong")).toHaveCount(0);
        expect(await accessibilityViolations(page)).toEqual([]);
    });
}

// R1: Comparison cache identity includes plant's forecast interval (both switch directions + sites poll).
for (const direction of [
    { from: 60 as const, to: 15 as const },
    { from: 15 as const, to: 60 as const },
]) {
    test(`comparison cache never shows or downloads ${direction.from}-minute scores after switching to ${direction.to} minutes while replacement read is delayed or fails`, async ({
        page,
    }) => {
        await page.clock.setFixedTime(new Date("2026-11-12T09:00:00Z"));
        await mockApi(page);
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(firstAccount), language: "en" },
            }),
        );
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({
                json: paged([
                    tenantRow({
                        id: 1,
                        name: "Sunfield Energy",
                        role: "admin",
                    }),
                ]),
            }),
        );

        let currentInterval: 15 | 60 = direction.from;
        let replacementMode: "ok" | "delay" | "fail" = "ok";
        let releaseDelayed: (() => void) | undefined;
        let delayedStartedResolve: (() => void) | undefined;
        const delayedStarted = new Promise<void>((resolve) => {
            delayedStartedResolve = resolve;
        });
        const performanceQueries: URLSearchParams[] = [];
        const exportQueries: URLSearchParams[] = [];

        const quarterPerf = buildQuarterPerformance(defaultDisplayUnits, [
            deriveQuarterDay(methodDate, {
                units: defaultDisplayUnits,
                quarters: licensedPlanInputs(methodDate).quarters,
            }),
        ]);
        const hourlyBase = hourlyComparison();
        const hourlyPerf = {
            ...hourlyBase,
            start_date: methodDate,
            end_date: methodDate,
            requested_days: 1,
            matched_days: 1,
            days: [hourlyBase.days.at(-1)!],
        };

        const currentPlant = () => ({
            ...plant,
            forecast_interval_minutes: currentInterval,
        });
        await page.route("**/api/tenants/1/sites/", (route) =>
            route.fulfill({
                json: paged([
                    { ...region, plant: currentPlant(), reminder: null },
                ]),
            }),
        );
        await page.route(
            "**/api/tenants/1/regions/11/plants/21/forecast-interval/",
            async (route) => {
                const body = route.request().postDataJSON() as {
                    forecast_interval_minutes: 15 | 60;
                };
                currentInterval = body.forecast_interval_minutes;
                await route.fulfill({ json: currentPlant() });
            },
        );
        await page.route(
            "**/plants/21/performance/export/**",
            async (route) => {
                exportQueries.push(new URL(route.request().url()).searchParams);
                await route.fulfill({
                    status: 200,
                    contentType:
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers: {
                        "content-disposition": `attachment; filename="comparison-${currentInterval}.xlsx"`,
                    },
                    body: Buffer.from("PK\x03\x04"),
                });
            },
        );
        await page.route("**/plants/21/performance/**", async (route) => {
            if (route.request().url().includes("/export/")) {
                await route.fallback();
                return;
            }
            performanceQueries.push(
                new URL(route.request().url()).searchParams,
            );
            if (currentInterval === direction.to) {
                if (replacementMode === "delay") {
                    delayedStartedResolve?.();
                    await new Promise<void>((done) => {
                        releaseDelayed = done;
                    });
                }
                if (replacementMode === "fail") {
                    await route.fulfill({
                        status: 500,
                        json: {
                            code: "internal_error",
                            detail: "Comparison temporarily unavailable.",
                        },
                    });
                    return;
                }
            }
            await route.fulfill({
                json: currentInterval === 15 ? quarterPerf : hourlyPerf,
            });
        });

        // 1. Populate browser cache with initial interval comparison.
        await page.goto(`${comparison}&start=${methodDate}&end=${methodDate}`);
        const initialSummary =
            direction.from === 15
                ? "15-minute comparison (MWh)"
                : "Hourly comparison (MWh)";
        await expect(
            page.locator(".comparison-day details > summary"),
        ).toHaveText(initialSummary);
        await expect(
            page.getByRole("button", { name: "Download Excel", exact: true }),
        ).toBeVisible();

        // 2. Switch interval in Settings and wait for Saved.
        await page
            .getByRole("button", { name: "Settings", exact: true })
            .click();
        await page
            .getByRole("button", { name: "Technical details", exact: true })
            .click();
        const panel = page.locator("section.panel").filter({
            has: page.getByRole("heading", { name: "Forecast period" }),
        });
        await panel
            .getByLabel("Forecast period")
            .selectOption(String(direction.to));
        await panel.getByRole("button", { name: "Save", exact: true }).click();
        await expect(panel.locator(".form-status")).toHaveText("Saved.");

        // 3. Return to Comparison while replacement read is delayed -> no old score, no Download Excel.
        replacementMode = "delay";
        await page
            .getByRole("button", { name: "Production", exact: true })
            .click();
        await page
            .getByRole("button", { name: "Comparison", exact: true })
            .click();
        await delayedStarted;
        const comparisonPanel = page.locator("section.panel").filter({
            has: page.getByRole("heading", {
                name: "Comparison",
                exact: true,
            }),
        });
        await expect(
            comparisonPanel.getByRole("status").filter({ hasText: "Loading…" }),
        ).toBeVisible();
        await expect(page.locator(".comparison-score")).toHaveCount(0);
        await expect(
            page.getByRole("button", { name: "Download Excel", exact: true }),
        ).toHaveCount(0);

        // 4. Fail replacement read -> alert shown, STILL no old score and no Download Excel.
        replacementMode = "fail";
        releaseDelayed!();
        const failure = page
            .getByRole("main")
            .getByRole("alert")
            .filter({ hasText: "Something went wrong. Try again." });
        await expect(failure).toBeVisible();
        await expect(page.locator(".comparison-score")).toHaveCount(0);
        await expect(
            page.getByRole("button", { name: "Download Excel", exact: true }),
        ).toHaveCount(0);

        // 5. Retry succeeds -> replacement interval renders and Download Excel runs without resolution_minutes.
        replacementMode = "ok";
        await failure
            .getByRole("button", { name: "Try again", exact: true })
            .click();
        const nextSummary =
            direction.to === 15
                ? "15-minute comparison (MWh)"
                : "Hourly comparison (MWh)";
        await expect(
            page.locator(".comparison-day details > summary"),
        ).toHaveText(nextSummary);
        await page
            .getByRole("button", { name: "Download Excel", exact: true })
            .click();
        await expect.poll(() => exportQueries.length).toBe(1);
        expect(
            performanceQueries.every(
                (q) => q.get("resolution_minutes") === null,
            ),
        ).toBe(true);
        expect(
            exportQueries.every((q) => q.get("resolution_minutes") === null),
        ).toBe(true);
    });
}

test("open comparison refreshes via /sites/ poll in both switch directions while preserving legitimate hourly fallbacks", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-11-12T09:00:00Z") });
    await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(firstAccount), language: "en" },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Sunfield Energy", role: "viewer" }),
            ]),
        }),
    );

    let currentInterval: 15 | 60 = 60;
    const reads: URLSearchParams[] = [];
    const quarterPerf = buildQuarterPerformance(defaultDisplayUnits, [
        deriveQuarterDay(methodDate, {
            units: defaultDisplayUnits,
            quarters: licensedPlanInputs(methodDate).quarters,
        }),
    ]);
    const hourlyBase = hourlyComparison();
    const hourlyPerf = {
        ...hourlyBase,
        start_date: methodDate,
        end_date: methodDate,
        requested_days: 1,
        matched_days: 1,
        days: [hourlyBase.days.at(-1)!],
    };

    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    plant: {
                        ...plant,
                        forecast_interval_minutes: currentInterval,
                    },
                    reminder: null,
                },
            ]),
        }),
    );
    await page.route("**/plants/21/performance/**", async (route) => {
        const params = new URL(route.request().url()).searchParams;
        reads.push(params);
        // 2026-11-09 is a legitimate hourly-fallback day even when plant is 15-minute.
        const isFallbackDay = params.get("start_date") === "2026-11-09";
        if (isFallbackDay) {
            await route.fulfill({
                json: {
                    ...hourlyPerf,
                    start_date: "2026-11-09",
                    end_date: "2026-11-09",
                    days: [{ ...hourlyBase.days[1]!, date: "2026-11-09" }],
                },
            });
            return;
        }
        await route.fulfill({
            json: currentInterval === 15 ? quarterPerf : hourlyPerf,
        });
    });

    // 1. Viewer opens Comparison on hourly plant -> cache populated for 60.
    await page.goto(`${comparison}&start=${methodDate}&end=${methodDate}`);
    await expect(page.locator(".comparison-day details > summary")).toHaveText(
        "Hourly comparison (MWh)",
    );
    expect(reads).toHaveLength(1);

    // 2. Admin switches plant to 15 minutes; /sites/ poll triggers fresh comparison read without resolution_minutes.
    currentInterval = 15;
    await page.clock.fastForward(125_000);
    await expect(page.locator(".comparison-day details > summary")).toHaveText(
        "15-minute comparison (MWh)",
    );
    expect(reads).toHaveLength(2);
    expect(reads.every((q) => q.get("resolution_minutes") === null)).toBe(true);

    // 3. Legitimate hourly fallback on a 15-minute plant still renders with the fallback explanation.
    await page.goto(`${comparison}&start=2026-11-09&end=2026-11-09`);
    await expect(page.locator(".comparison-day details > summary")).toHaveText(
        "Hourly comparison (MWh)",
    );
    await expect(
        page.getByText(
            "Compared hourly, because this day has no 15-minute values.",
        ),
    ).toBeVisible();

    // 4. Switch back 15 -> 60 on methodDate via /sites/ poll while both cache entries were previously populated.
    await page.goto(`${comparison}&start=${methodDate}&end=${methodDate}`);
    await expect(page.locator(".comparison-day details > summary")).toHaveText(
        "15-minute comparison (MWh)",
    );
    currentInterval = 60;
    await page.clock.fastForward(125_000);
    await expect(page.locator(".comparison-day details > summary")).toHaveText(
        "Hourly comparison (MWh)",
    );
    expect(reads.every((q) => q.get("resolution_minutes") === null)).toBe(true);
});

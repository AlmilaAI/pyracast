import type { Page } from "@playwright/test";
import type { components } from "../src/lib/schema";
import { accessibilityViolations } from "./support/accessibility";
import { withFont } from "./support/font";
import {
    comparisonHour,
    forecastIssue,
    hourlyComparison,
    methodDate,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { expect, test } from "./support/test";
import {
    answer,
    comparisonEvidence,
    defaultDisplayUnits,
    firstAccount,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
    unlicensed800KwUnits,
} from "./support/workspace";

type Schemas = components["schemas"];
type DisplayUnits = Schemas["DisplayUnitsOutput"];
type PerformanceHour = Schemas["PerformanceHour"];

const comparison = `${plantPath}/production/?view=comparison`;

function quarterHours(
    date: string,
    actualMwh: number,
    forecastMwh: number,
    count = 4,
): PerformanceHour[] {
    const startMs = Date.parse(`${date}T09:00:00+03:00`);
    const stepMs = 15 * 60_000;
    return Array.from({ length: count }, (_, idx) => ({
        start: new Date(startMs + idx * stepMs).toISOString(),
        end: new Date(startMs + (idx + 1) * stepMs).toISOString(),
        actual_energy_mwh: actualMwh,
        forecast_energy_mwh: forecastMwh,
        planned_energy_mwh: null,
        forecast_error_mwh: actualMwh - forecastMwh,
        plan_error_mwh: null,
        lower_error: null,
        provisional_production: false,
        outage: false,
        curtailed: false,
        scored: true,
    }));
}

function quarterDay(
    date: string,
    actualMwh = 0.01,
    forecastMwh = 0.011,
    count = 4,
) {
    const hours = quarterHours(date, actualMwh, forecastMwh, count);
    const diff = Math.abs(actualMwh - forecastMwh);
    return {
        date,
        reason: null,
        evidence: comparisonEvidence(),
        forecast_slot_at: forecastIssue.slot_at,
        provisional_production: "none" as const,
        plan_state: "none" as const,
        compared_intervals: count,
        forecast_error_total_mwh: diff * count,
        forecast_error_average_mwh: diff,
        forecast_error_share: actualMwh > 0 ? diff / actualMwh : null,
        plan_error_total_mwh: null,
        plan_error_average_mwh: null,
        lower_error: null,
        plan_matches_forecast: null,
        hours,
    };
}

function quarterPerformance(
    units: DisplayUnits,
    days: ReturnType<typeof quarterDay>[],
) {
    const base = hourlyComparison();
    const totalIntervals = days.reduce(
        (sum, day) => sum + day.compared_intervals,
        0,
    );
    const totalError = days.reduce(
        (sum, day) => sum + (day.forecast_error_total_mwh ?? 0),
        0,
    );
    const totalActual = days.reduce(
        (sum, day) =>
            sum +
            day.hours.reduce(
                (daySum, hour) => daySum + (hour.actual_energy_mwh ?? 0),
                0,
            ),
        0,
    );
    return {
        ...base,
        display_units: units,
        start_date: days[0]!.date,
        end_date: days.at(-1)!.date,
        comparison_interval_minutes: 15 as const,
        requested_days: days.length,
        compared_days: days.filter((d) => d.compared_intervals > 0).length,
        compared_intervals: totalIntervals,
        plan_state: "none" as const,
        all_provisional: false,
        forecast_error_total_mwh: totalError,
        forecast_error_average_mwh:
            totalIntervals > 0 ? totalError / totalIntervals : null,
        forecast_error_share: totalActual > 0 ? totalError / totalActual : null,
        plan_error_total_mwh: null,
        plan_error_average_mwh: null,
        lower_error: null,
        days,
    };
}

async function routePlantInterval(
    page: Page,
    interval: 15 | 60,
    units: DisplayUnits = defaultDisplayUnits,
) {
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: answer(
                "PaginatedSiteOutputList",
                paged([
                    {
                        ...region,
                        plant: {
                            ...plant,
                            forecast_interval_minutes: interval,
                            display_units: units,
                        },
                        reminder: null,
                    },
                ]),
            ),
        }),
    );
}

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";

    test(`unlicensed 15-minute plant displays kWh energy error without x4 or kW across single day and range in ${language}`, async ({
        page,
    }) => {
        // Every quarter misses by 0.001 MWh (1 kWh), NEVER 4 kW.
        const day1 = quarterDay("2026-11-10", 0.01, 0.011, 4);
        const day2 = quarterDay(methodDate, 0.01, 0.011, 4);
        const single = quarterPerformance(unlicensed800KwUnits, [day2]);
        const range = quarterPerformance(unlicensed800KwUnits, [day1, day2]);

        await mockHourlyComparison(page, language, "admin", (query) =>
            query.get("start_date") === "2026-11-10" ? range : single,
        );
        await routePlantInterval(page, 15, unlicensed800KwUnits);

        for (const width of [320, 390, 1280]) {
            await page.setViewportSize({ width, height: 844 });
            await page.goto(
                `${comparison}&start=${methodDate}&end=${methodDate}`,
            );
            const card = page.locator(".comparison-score");
            await expect(
                card.getByRole("heading", {
                    name: tr
                        ? "15 dakikalık hata (kWh)"
                        : "15-minute error (kWh)",
                    exact: true,
                }),
            ).toBeVisible();
            await expect(
                card
                    .locator(".comparison-error-card tbody tr")
                    .first()
                    .locator("td"),
            ).toHaveText(tr ? ["4", "%10,0"] : ["4", "10.0%"]);
            await expect(
                page.getByRole("heading", {
                    name: tr ? "Saatler (kWh)" : "Hours (kWh)",
                    exact: true,
                }),
            ).toBeVisible();
            await expect(page.locator(".comparison-day details")).toHaveCount(
                0,
            );
            await expect(page.locator(".comparison-results")).not.toContainText(
                /\bkW\b|\bMW\b|MWh/,
            );
            for (const font of ["", "Arial, Liberation Sans, sans-serif"]) {
                await withFont(page, font || null, async () => {
                    expect(
                        await page.evaluate(
                            () => document.documentElement.scrollWidth,
                        ),
                    ).toBeLessThanOrEqual(width);
                });
            }
            expect(await accessibilityViolations(page)).toEqual([]);
        }

        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto(`${comparison}&start=2026-11-10&end=${methodDate}`);
        await expect(
            page.locator(".comparison-list-table thead th"),
        ).toHaveText(tr ? ["Tarih", "Tahmin"] : ["Date", "Forecast"]);
        await expect(
            page.locator(".comparison-list").getByRole("heading"),
        ).toHaveText(tr ? "Hata / üretim" : "Error / production");
        await expect(page.locator(".comparison-coverage")).toHaveText(
            tr ? "2 gün · 8 çeyrek saat" : "2 days · 8 quarter hours",
        );
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(390);
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`15-minute plant on a plan day renders a single hourly 4-column table with zero fallback prose in ${language}`, async ({
        page,
    }) => {
        const planDay = {
            date: methodDate,
            reason: null,
            forecast_slot_at: forecastIssue.slot_at,
            provisional_production: "none" as const,
            plan_state: "paired" as const,
            compared_intervals: 2,
            forecast_error_total_mwh: 2.0,
            forecast_error_average_mwh: 1.0,
            plan_error_total_mwh: 5.0,
            plan_error_average_mwh: 2.5,
            lower_error: "forecast" as const,
            hours: [
                comparisonHour(methodDate, 10, 21, 20, { planned: 18 }),
                comparisonHour(methodDate, 11, 19, 20, { planned: 23 }),
            ],
        };
        await mockHourlyComparison(page, language, "admin", () => ({
            ...hourlyComparison(),
            start_date: methodDate,
            end_date: methodDate,
            requested_days: 1,
            compared_days: 1,
            compared_intervals: 2,
            comparison_interval_minutes: 60 as const,
            plan_state: "paired" as const,
            all_provisional: false,
            forecast_error_total_mwh: 2.0,
            forecast_error_average_mwh: 1.0,
            plan_error_total_mwh: 5.0,
            plan_error_average_mwh: 2.5,
            lower_error: "forecast" as const,
            days: [planDay],
        }));
        await routePlantInterval(page, 15, defaultDisplayUnits);

        for (const width of [390, 1280]) {
            await page.setViewportSize({ width, height: 844 });
            await page.goto(
                `${comparison}&start=${methodDate}&end=${methodDate}`,
            );
            await expect(
                page.getByRole("heading", {
                    name: tr ? "Saatlik hata (MWh)" : "Hourly error (MWh)",
                    exact: true,
                }),
            ).toBeVisible();
            await expect(
                page.getByRole("heading", {
                    name: tr ? "Saatler (MWh)" : "Hours (MWh)",
                    exact: true,
                }),
            ).toBeVisible();
            await expect(page.locator(".comparison-day details")).toHaveCount(
                0,
            );
            await expect(page.locator(".comparison-hours")).toHaveCount(1);
            await expect(
                page.locator(".comparison-hours thead th"),
            ).toHaveCount(4);
            await expect(
                page.getByText(
                    /The plant plan is hourly|Santral planı saatlik|Compared hourly|15 dakikalık değer/,
                ),
            ).toHaveCount(0);
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBeLessThanOrEqual(width);
            expect(await accessibilityViolations(page)).toEqual([]);
        }
    });
}

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";
    const number = (text: string) => (tr ? text.replace(".", ",") : text);

    test(`a 15-minute day opens hour by hour in ${language}`, async ({
        page,
    }) => {
        const quarters = quarterHours(methodDate, 0.01, 0.0125, 12);
        quarters[5] = {
            ...quarters[5]!,
            actual_energy_mwh: null,
            forecast_error_mwh: null,
            scored: false,
        };
        quarters[9] = {
            ...quarters[9]!,
            outage: true,
        };
        const units = {
            ...unlicensed800KwUnits,
            hourly_step: 0.1,
            hourly_decimals: 1,
        };
        await mockHourlyComparison(page, language, "viewer", () =>
            quarterPerformance(units, [
                { ...quarterDay(methodDate), hours: quarters },
            ]),
        );
        await routePlantInterval(page, 15, units);
        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto(`${comparison}&start=${methodDate}&end=${methodDate}`);

        const rows = page.locator(".comparison-hours tbody tr");
        await expect(rows).toHaveCount(3);
        const row = (index: number) => rows.nth(index).locator("th, td");
        await expect(row(0)).toHaveText([
            "▸09:00–10:00",
            number("40.0"),
            number("50.0"),
            number("−10.0"),
        ]);
        const missing = tr ? "—Değer yok." : "—No value.";
        await expect(row(1)).toHaveText([
            "▸10:00–11:00",
            missing,
            number("50.0"),
            missing,
        ]);
        await expect(row(2)).toHaveText([
            tr ? "▸11:00–12:00 Kesinti" : "▸11:00–12:00 Outage",
            number("40.0"),
            number("50.0"),
            number("−10.0"),
        ]);
        await expect(
            page.getByText(
                tr
                    ? "Fark = üretim − tahmin."
                    : "Difference = output − forecast.",
                { exact: true },
            ),
        ).toBeVisible();

        const hour = page.getByRole("button", { name: "10:00–11:00" });
        await hour.click();
        await expect(hour).toHaveAttribute("aria-expanded", "true");
        await expect(rows).toHaveCount(7);
        await expect(row(3)).toHaveText([
            "10:15–10:30",
            missing,
            number("12.5"),
            missing,
        ]);
        expect(
            await page.locator(".comparison-hours").evaluate((table) => {
                const region = table.parentElement!;
                return region.scrollWidth - region.clientWidth;
            }),
        ).toBe(0);
        expect(await accessibilityViolations(page)).toEqual([]);
        await hour.click();
        await expect(rows).toHaveCount(3);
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

        const quarterPerf = quarterPerformance(defaultDisplayUnits, [
            quarterDay(methodDate, 1.0, 1.25, 4),
        ]);
        const hourlyBase = hourlyComparison();
        const hourlyPerf = {
            ...hourlyBase,
            start_date: methodDate,
            end_date: methodDate,
            requested_days: 1,
            compared_days: 1,
            compared_intervals: hourlyBase.days.at(-1)!.compared_intervals,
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

        await page.goto(`${comparison}&start=${methodDate}&end=${methodDate}`);
        const initialHeading =
            direction.from === 15
                ? "15-minute error (MWh)"
                : "Hourly error (MWh)";
        await expect(page.locator(".comparison-score > h3")).toHaveText(
            initialHeading,
        );
        await expect(
            page.getByRole("button", { name: "Download Excel", exact: true }),
        ).toBeVisible();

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

        replacementMode = "ok";
        await failure
            .getByRole("button", { name: "Try again", exact: true })
            .click();
        const nextHeading =
            direction.to === 15
                ? "15-minute error (MWh)"
                : "Hourly error (MWh)";
        await expect(page.locator(".comparison-score > h3")).toHaveText(
            nextHeading,
        );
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

test("open comparison refreshes via /sites/ poll in both switch directions while supporting hourly fallback days", async ({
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
    const quarterPerf = quarterPerformance(defaultDisplayUnits, [
        quarterDay(methodDate, 1.0, 1.25, 4),
    ]);
    const hourlyBase = hourlyComparison();
    const hourlyPerf = {
        ...hourlyBase,
        start_date: methodDate,
        end_date: methodDate,
        requested_days: 1,
        compared_days: 1,
        compared_intervals: hourlyBase.days.at(-1)!.compared_intervals,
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
        if (params.get("start_date") === "2026-11-09") {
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

    await page.goto(`${comparison}&start=${methodDate}&end=${methodDate}`);
    await expect(page.locator(".comparison-score > h3")).toHaveText(
        "Hourly error (MWh)",
    );
    expect(reads).toHaveLength(1);

    currentInterval = 15;
    await page.clock.fastForward(125_000);
    await expect(page.locator(".comparison-score > h3")).toHaveText(
        "15-minute error (MWh)",
    );
    expect(reads).toHaveLength(2);
    expect(reads.every((q) => q.get("resolution_minutes") === null)).toBe(true);

    // Legitimate hourly fallback on a 15-minute plant renders the hourly error without fallback prose.
    await page.goto(`${comparison}&start=2026-11-09&end=2026-11-09`);
    await expect(page.locator(".comparison-score > h3")).toHaveText(
        "Hourly error (MWh)",
    );
    await expect(
        page.getByText(/Compared hourly, because this day/),
    ).toHaveCount(0);

    await page.goto(`${comparison}&start=${methodDate}&end=${methodDate}`);
    await expect(page.locator(".comparison-score > h3")).toHaveText(
        "15-minute error (MWh)",
    );
    currentInterval = 60;
    await page.clock.fastForward(125_000);
    await expect(page.locator(".comparison-score > h3")).toHaveText(
        "Hourly error (MWh)",
    );
    expect(reads.every((q) => q.get("resolution_minutes") === null)).toBe(true);
});

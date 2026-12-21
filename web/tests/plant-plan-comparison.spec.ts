import { accessibilityViolations } from "./support/accessibility";
import { withFont } from "./support/font";
import {
    comparisonHour,
    hourlyComparison,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { expect, test } from "./support/test";
import { missingPerformanceDay } from "./support/workspace";
import type { Page } from "@playwright/test";

const comparison = `${plantPath}/production/?view=comparison`;
const date = "2026-12-03";
const previousDate = "2026-12-02";

const dayHours = [
    comparisonHour(date, 7, 1.0, 0.0, { planned: 0.27 }),
    comparisonHour(date, 8, 6.0, 7.0, { planned: 5.5 }),
    comparisonHour(date, 9, 12.0, 12.0, { planned: 14.0 }),
    comparisonHour(date, 10, 18.0, 15.0, { planned: 19.0 }),
    comparisonHour(date, 11, 22.0, 20.0, { planned: 25.0 }),
];

const scoredPlanDay = {
    date,
    reason: null,
    forecast_slot_at: "2026-12-02T06:50:00Z",
    provisional_production: "all" as const,
    plan_state: "paired" as const,
    compared_intervals: 5,
    forecast_error_total_mwh: 7.0,
    forecast_error_average_mwh: 1.4,
    plan_error_total_mwh: 12.77,
    plan_error_average_mwh: 2.55,
    lower_error: "forecast" as const,
    hours: dayHours,
};

async function checkWidths(page: Page) {
    for (const width of [320, 390, 1280]) {
        await page.setViewportSize({ width, height: 844 });
        for (const font of ["", "Arial, Liberation Sans, sans-serif"]) {
            await withFont(page, font || null, async () => {
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBeLessThanOrEqual(width);
            });
        }
    }
}

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";
    const errorTitle = tr ? "Saatlik hata (MWh)" : "Hourly error (MWh)";
    const daysTitle = tr ? "Günler (MWh)" : "Days (MWh)";
    const hoursTitle = tr ? "Saatler (MWh)" : "Hours (MWh)";
    const lowerError = tr ? "daha az hata" : "lower error";

    test(`plan range shows energy error card, coverage line, days table and open hourly comparison in ${language}`, async ({
        page,
    }) => {
        const day2 = {
            ...scoredPlanDay,
            date: previousDate,
            provisional_production: "none" as const,
            forecast_error_total_mwh: 9.0,
            forecast_error_average_mwh: 1.8,
            plan_error_total_mwh: 6.0,
            plan_error_average_mwh: 1.2,
            lower_error: "plan" as const,
            hours: dayHours.map((h) => ({
                ...h,
                start: h.start.replace(date, previousDate),
                end: h.end.replace(date, previousDate),
                lower_error: "plan" as const,
            })),
        };
        const requests = await mockHourlyComparison(
            page,
            language,
            "admin",
            () => ({
                ...hourlyComparison(),
                start_date: previousDate,
                end_date: date,
                requested_days: 2,
                compared_days: 2,
                compared_intervals: 10,
                plan_state: "paired" as const,
                all_provisional: false,
                forecast_error_total_mwh: 16.0,
                forecast_error_average_mwh: 1.6,
                plan_error_total_mwh: 18.77,
                plan_error_average_mwh: 1.88,
                lower_error: "forecast" as const,
                days: [day2, scoredPlanDay],
            }),
        );
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.setViewportSize({ width: 1280, height: 844 });
        await page.goto(`${comparison}&start=${previousDate}&end=${date}`);

        // Never sends removed plan_mode or plan_source query params.
        expect(
            requests.every((q) => !q.has("plan_mode") && !q.has("plan_source")),
        ).toBe(true);

        // Range error card: empty corner cell, Total/Average columns, Pyracast highlighted.
        const rangeCard = page.locator(
            ".comparison-range-overview .comparison-error-card",
        );
        await expect(
            page
                .locator(".comparison-range-overview")
                .getByRole("heading", { name: errorTitle, exact: true }),
        ).toBeVisible();
        await expect(rangeCard.locator("thead td")).toHaveText([""]);
        await expect(rangeCard.locator("thead th")).toHaveText(
            tr ? ["Toplam", "Ortalama"] : ["Total", "Average"],
        );
        await expect(rangeCard.locator("tbody tr").nth(0)).toHaveClass(
            /comparison-lower-error/,
        );
        await expect(
            rangeCard.locator("tbody tr").nth(0).locator("th .sr-only"),
        ).toContainText(lowerError);
        await expect(
            rangeCard.locator("tbody tr").nth(0).locator("td"),
        ).toHaveText(tr ? ["16,00", "1,60"] : ["16.00", "1.60"]);
        await expect(rangeCard.locator("tbody tr").nth(1)).not.toHaveClass(
            /comparison-lower-error/,
        );
        await expect(
            rangeCard.locator("tbody tr").nth(1).locator("td"),
        ).toHaveText(tr ? ["18,77", "1,88"] : ["18.77", "1.88"]);

        // Range coverage line.
        await expect(page.locator(".comparison-coverage")).toHaveText(
            tr ? "2 gün · 10 saat" : "2 days · 10 hours",
        );

        // Days table: 4 columns (Date, Hours, Pyracast, KGÜP); day 1 bolds Pyracast, day 2 bolds KGÜP.
        await expect(
            page.getByRole("heading", { name: daysTitle, exact: true }),
        ).toBeVisible();
        const list = page.locator(".comparison-list-table");
        await expect(list.getByRole("columnheader")).toHaveText(
            tr
                ? ["Tarih", "Saat", "Pyracast", "KGÜP"]
                : ["Date", "Hours", "Pyracast", "KGÜP"],
        );
        const listRows = list.locator("tbody tr");
        await expect(
            listRows.nth(0).locator("td").nth(1).locator("strong"),
        ).toContainText(tr ? "7,00" : "7.00");
        await expect(
            listRows.nth(0).locator("td").nth(2).locator("strong"),
        ).toHaveCount(0);
        await expect(
            listRows.nth(1).locator("td").nth(2).locator("strong"),
        ).toContainText(tr ? "6,00" : "6.00");
        await expect(
            listRows.nth(1).locator("td").nth(1).locator("strong"),
        ).toHaveCount(0);

        // Open Hours table on desktop shows 4 columns with difference sub-lines and no prose.
        await expect(
            page.getByRole("heading", { name: hoursTitle, exact: true }),
        ).toBeVisible();
        const hourly = page.locator(".comparison-hours");
        await expect(hourly.getByRole("columnheader")).toHaveText(
            tr
                ? ["Saat", "Gerçekleşen", "Pyracast", "KGÜP"]
                : ["Hour", "Actual", "Pyracast", "KGÜP"],
        );
        await expect(
            page.getByText(
                /closer to actual|gerçekleşene.*yakındı|less error|daha az hata\)|Closer on complete days|Average daily error|Day total|\bMW\b/,
            ),
        ).toHaveCount(0);
        await checkWidths(page);
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`shown-value tie rule renders zero lower-error highlight or sr-only winner mark in ${language}`, async ({
        page,
    }) => {
        // Card tie: 10.004 vs 9.996 both round to 10.00 -> lower_error = null.
        // Hour tie: +10.0004 vs +9.9996 both round to +10.000 -> lower_error = null.
        let tieMode: "tied" | "average-break" = "tied";
        await mockHourlyComparison(page, language, "viewer", () => {
            const tied = tieMode === "tied";
            return {
                ...hourlyComparison(),
                start_date: date,
                end_date: date,
                requested_days: 1,
                compared_days: 1,
                compared_intervals: tied ? 1 : 2,
                plan_state: "paired" as const,
                all_provisional: false,
                forecast_error_total_mwh: tied ? 10.004 : 0.009,
                forecast_error_average_mwh: tied ? 10.004 : 0.0045,
                plan_error_total_mwh: tied ? 9.996 : 0.011,
                plan_error_average_mwh: tied ? 9.996 : 0.0055,
                lower_error: tied ? null : ("forecast" as const),
                days: [
                    {
                        ...scoredPlanDay,
                        provisional_production: "none" as const,
                        compared_intervals: tied ? 1 : 2,
                        forecast_error_total_mwh: tied ? 10.004 : 0.009,
                        forecast_error_average_mwh: tied ? 10.004 : 0.0045,
                        plan_error_total_mwh: tied ? 9.996 : 0.011,
                        plan_error_average_mwh: tied ? 9.996 : 0.0055,
                        lower_error: tied ? null : ("forecast" as const),
                        hours: [
                            comparisonHour(date, 10, 10.0004, 0, {
                                planned: 9.9996,
                                lowerError: null,
                            }),
                        ],
                    },
                ],
            };
        });
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        for (const width of [390, 1280]) {
            await page.setViewportSize({ width, height: 844 });
            await page.goto(`${comparison}&start=${date}&end=${date}`);
            const card = page.locator(".comparison-error-card");
            await expect(
                card.locator("tbody tr").nth(0).locator("td"),
            ).toHaveText(tr ? ["10,00", "10,00"] : ["10.00", "10.00"]);
            await expect(
                card.locator("tbody tr").nth(1).locator("td"),
            ).toHaveText(tr ? ["10,00", "10,00"] : ["10.00", "10.00"]);
            await expect(page.locator(".comparison-lower-error")).toHaveCount(
                0,
            );
            await expect(
                page.locator(".comparison-results strong"),
            ).toHaveCount(0);
            await expect(
                page.locator(".comparison-results .sr-only", {
                    hasText: lowerError,
                }),
            ).toHaveCount(0);
            expect(await accessibilityViolations(page)).toEqual([]);
        }

        // Two-column tie-breaker: totals both display 0.01, averages display 0.00 vs 0.01 -> forecast marked.
        tieMode = "average-break";
        await page.reload();
        const card = page.locator(".comparison-error-card");
        await expect(card.locator("tbody tr").nth(0)).toHaveClass(
            /comparison-lower-error/,
        );
        await expect(card.locator("tbody tr").nth(0).locator("td")).toHaveText(
            tr ? ["0,01", "0,00"] : ["0.01", "0.00"],
        );
        await expect(card.locator("tbody tr").nth(1).locator("td")).toHaveText(
            tr ? ["0,01", "0,01"] : ["0.01", "0.01"],
        );
        await expect(
            card.locator("tbody tr").nth(0).locator("th .sr-only"),
        ).toContainText(lowerError);
    });

    test(`missing KGÜP day shows dashes without hiding its forecast error and all-provisional marks coverage once in ${language}`, async ({
        page,
    }) => {
        const missingPlanDay = {
            ...scoredPlanDay,
            date: previousDate,
            plan_state: "missing" as const,
            plan_error_total_mwh: null,
            plan_error_average_mwh: null,
            lower_error: null,
            hours: [
                comparisonHour(previousDate, 10, 12.0, 10.0, {
                    planned: null,
                    lowerError: null,
                }),
            ],
        };
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...hourlyComparison(),
            start_date: previousDate,
            end_date: date,
            requested_days: 2,
            compared_days: 1,
            compared_intervals: 5,
            plan_state: "paired" as const,
            all_provisional: true,
            forecast_error_total_mwh: 7.0,
            forecast_error_average_mwh: 1.4,
            plan_error_total_mwh: 12.77,
            plan_error_average_mwh: 2.55,
            lower_error: "forecast" as const,
            days: [missingPlanDay, scoredPlanDay],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.setViewportSize({ width: 1280, height: 844 });
        await page.goto(`${comparison}&start=${previousDate}&end=${date}`);

        // Coverage line includes partial days + Provisional suffix, and list omits redundant row tags.
        await expect(page.locator(".comparison-coverage")).toHaveText(
            tr
                ? "1/2 gün · 5 saat · Geçici"
                : "1 of 2 days · 5 hours · Provisional",
        );
        await expect(
            page
                .locator(".comparison-list-table tbody tr th")
                .getByText(tr ? "Geçici" : "Provisional"),
        ).toHaveCount(0);

        // Missing-KGÜP day row shows forecast error and — in KGÜP column.
        const missingRow = page
            .locator(".comparison-list-table tbody tr")
            .nth(1);
        await expect(missingRow.locator("td").nth(1)).toHaveText(
            tr ? "7,00" : "7.00",
        );
        await expect(missingRow.locator("td").nth(2)).toContainText("—");
        await missingRow.getByRole("button").click();
        const dayCard = page.locator(".comparison-day .comparison-error-card");
        await expect(
            dayCard.locator("tbody tr").nth(1).locator("td").nth(0),
        ).toContainText("—");
        await expect(
            dayCard.locator("tbody tr").nth(1).locator("td").nth(1),
        ).toContainText("—");
        await expect(
            page.locator(".comparison-hours tbody td").last(),
        ).toContainText("—");
    });

    test(`plan day without pre-15:30 forecast still shows open KGÜP hours with inline reason in ${language}`, async ({
        page,
    }) => {
        const noBefore1530 = {
            ...missingPerformanceDay(date, "no_forecast_before_1530"),
            plan_state: "missing" as const,
            hours: [
                comparisonHour(date, 12, null, 10.0, {
                    planned: 12.27,
                    scored: false,
                }),
            ],
        };
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...hourlyComparison(),
            start_date: date,
            end_date: date,
            requested_days: 1,
            compared_days: 0,
            compared_intervals: 0,
            plan_state: "missing" as const,
            all_provisional: false,
            forecast_error_total_mwh: null,
            forecast_error_average_mwh: null,
            plan_error_total_mwh: null,
            plan_error_average_mwh: null,
            lower_error: null,
            days: [noBefore1530],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(`${comparison}&start=${date}&end=${date}`);
        await expect(
            page.getByText(
                tr ? "15:30 öncesi tahmin yok" : "No forecast before 15:30",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(page.locator(".comparison-error-card")).toHaveCount(0);
        const cells = page
            .locator(".comparison-hours tbody tr")
            .first()
            .locator("td");
        await expect(cells.nth(0)).toHaveText(tr ? "10,000" : "10.000");
        await expect(cells.nth(1)).toContainText("—");
        await expect(cells.nth(2)).toHaveText(tr ? "12,270" : "12.270");
    });
}

test("visibility refresh updates error figures and lower-error highlight cleanly", async ({
    page,
}) => {
    let refreshed = false;
    await mockHourlyComparison(page, "en", "viewer", () => {
        const fcTotal = refreshed ? 5.0 : 1.0;
        const planTotal = 3.0;
        const winner = refreshed ? ("plan" as const) : ("forecast" as const);
        const day = {
            ...scoredPlanDay,
            compared_intervals: 1,
            forecast_error_total_mwh: fcTotal,
            forecast_error_average_mwh: fcTotal,
            plan_error_total_mwh: planTotal,
            plan_error_average_mwh: planTotal,
            lower_error: winner,
            hours: [
                comparisonHour(date, 12, 5 + fcTotal, 5, {
                    planned: 8,
                    lowerError: winner,
                }),
            ],
        };
        return {
            ...hourlyComparison(),
            start_date: date,
            end_date: date,
            requested_days: 1,
            compared_days: 1,
            compared_intervals: 1,
            plan_state: "paired" as const,
            all_provisional: false,
            forecast_error_total_mwh: fcTotal,
            forecast_error_average_mwh: fcTotal,
            plan_error_total_mwh: planTotal,
            plan_error_average_mwh: planTotal,
            lower_error: winner,
            days: [day],
        };
    });
    await page.clock.install({ time: new Date("2026-12-04T12:00:00Z") });
    await page.goto(`${comparison}&start=${date}&end=${date}`);
    const card = page.locator(".comparison-error-card");
    await expect(card.locator("tbody tr").nth(0)).toHaveClass(
        /comparison-lower-error/,
    );
    await expect(
        card.locator("tbody tr").nth(0).locator("td").first(),
    ).toHaveText("1.00");

    refreshed = true;
    await page.clock.runFor(5_000);
    await page.evaluate(() =>
        document.dispatchEvent(
            new Event("visibilitychange", { bubbles: true }),
        ),
    );
    await expect(card.locator("tbody tr").nth(1)).toHaveClass(
        /comparison-lower-error/,
    );
    await expect(
        card.locator("tbody tr").nth(0).locator("td").first(),
    ).toHaveText("5.00");
});

import { accessibilityViolations } from "./support/accessibility";
import { withFont } from "./support/font";
import {
    comparisonHour,
    hourlyComparison,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { expect, test } from "./support/test";
import { comparisonEvidence, missingPerformanceDay } from "./support/workspace";
import type { Page } from "@playwright/test";

test.use({ timezoneId: "Europe/Istanbul" });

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
    forecast_error_share: 0.13,
    plan_error_share: 0.236,
    plan_error_total_mwh: 12.77,
    plan_error_average_mwh: 2.55,
    lower_error: "forecast" as const,
    evidence: {
        gap_mwh: 5.77,
        per_interval: false,
        provisional: "all" as const,
        calculated_afterwards_days: 0,
    },
    worst_forecast: { start: dayHours[3]!.start, ties: 0 },
    worst_plan: { start: dayHours[4]!.start, ties: 0 },
    hours: dayHours,
};

async function checkWidths(
    page: Page,
    widths: readonly number[] = [320, 390, 1280],
) {
    for (const width of widths) {
        await page.setViewportSize({ width, height: 844 });
        for (const font of ["", "Arial, Liberation Sans, sans-serif"]) {
            await withFont(page, font || null, async () => {
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBeLessThanOrEqual(width);
                for (const region of await page
                    .locator(".comparison-results .table-scroll")
                    .all()) {
                    if (!(await region.isVisible())) continue;
                    expect(
                        await region.evaluate(
                            (element) =>
                                element.scrollWidth - element.clientWidth,
                        ),
                    ).toBe(0);
                    await expect(region).not.toHaveAttribute("tabindex", "0");
                }
            });
        }
    }
}

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";
    const errorTitle = tr ? "Saatlik hata (MWh)" : "Hourly error (MWh)";
    const daysTitle = tr ? "Hata / üretim" : "Error / output";
    const hoursTitle = tr ? "Saatler (MWh)" : "Hours (MWh)";
    const smallNumbersNote = tr
        ? "Küçük sayılar üretim − tahmin ve üretim − KGÜP farklarıdır. Kalın değer üretime daha yakındır."
        : "Small numbers show output − forecast and output − KGÜP. Bold marks the closer value.";
    const backLabel = tr ? "Günlere dön" : "Back to days";
    const previousLabel = tr ? "Önceki gün" : "Previous day";
    const nextLabel = tr ? "Sonraki gün" : "Next day";
    const lowerError = tr ? "daha az hata" : "lower error";

    test(`plan range shows energy error card, coverage line, days table and open hourly comparison in ${language}`, async ({
        page,
    }) => {
        const day2 = {
            ...scoredPlanDay,
            date: previousDate,
            provisional_production: "none" as const,
            evidence: {
                ...scoredPlanDay.evidence,
                gap_mwh: 3,
                provisional: "none" as const,
            },
            forecast_error_total_mwh: 9.0,
            forecast_error_average_mwh: 1.8,
            forecast_error_share: 0.167,
            plan_error_share: 0.111,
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
                forecast_error_share: 0.148,
                plan_error_share: 0.174,
                evidence: {
                    gap_mwh: 2.77,
                    per_interval: false,
                    provisional: "some",
                    calculated_afterwards_days: 0,
                },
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

        // Range error card: empty corner cell, Total and share columns, Pyracast highlighted.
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
            tr ? ["Toplam", daysTitle] : ["Total", daysTitle],
        );
        await expect(rangeCard.locator("tbody tr").nth(0)).toHaveClass(
            /comparison-lower-error/,
        );
        await expect(
            rangeCard.locator("tbody tr").nth(0).locator("th .sr-only"),
        ).toContainText(lowerError);
        await expect(
            rangeCard.locator("tbody tr").nth(0).locator("td"),
        ).toHaveText(tr ? ["16,00", "%14,8"] : ["16.00", "14.8%"]);
        await expect(rangeCard.locator("tbody tr").nth(1)).not.toHaveClass(
            /comparison-lower-error/,
        );
        await expect(
            rangeCard.locator("tbody tr").nth(1).locator("td"),
        ).toHaveText(tr ? ["18,77", "%17,4"] : ["18.77", "17.4%"]);

        // Range coverage line.
        await expect(page.locator(".comparison-coverage")).toHaveText(
            tr
                ? "Ortak saatler · 2 gün · 10 saat · Kısmen geçici üretim"
                : "Common hours · 2 days · 10 hours · Partly provisional output",
        );

        // Days table: the shares of the card; day 1 bolds Pyracast, day 2 bolds KGÜP; desktop omits phone nav controls.
        await expect(
            page.getByRole("heading", { name: daysTitle, exact: true }),
        ).toBeVisible();
        const list = page.locator(".comparison-list-table");
        await expect(list.getByRole("columnheader")).toHaveText(
            tr
                ? ["Tarih", "KGÜP tahmini", "KGÜP"]
                : ["Date", "KGÜP forecast", "KGÜP"],
        );
        await expect(
            page.locator(".comparison-day .archive-date-nav"),
        ).toHaveCount(0);
        await expect(
            list.locator("tbody button[aria-current='true']"),
        ).toHaveCount(1);
        const listRows = list.locator("tbody tr");
        await expect(
            listRows.nth(0).locator("td").nth(0).locator("strong"),
        ).toContainText(tr ? "%13,0" : "13.0%");
        await expect(
            listRows.nth(0).locator("td").nth(1).locator("strong"),
        ).toHaveCount(0);
        await expect(
            listRows.nth(1).locator("td").nth(1).locator("strong"),
        ).toContainText(tr ? "%11,1" : "11.1%");
        await expect(
            listRows.nth(1).locator("td").nth(0).locator("strong"),
        ).toHaveCount(0);

        // Selecting day 2 (KGÜP wins) highlights the KGÜP row in the day error card (both label and values).
        await listRows.nth(1).getByRole("button").click();
        const dayCard = page.locator(".comparison-day .comparison-error-card");
        await expect(dayCard.locator("tbody tr").nth(0)).not.toHaveClass(
            /comparison-lower-error/,
        );
        await expect(dayCard.locator("tbody tr").nth(1)).toHaveClass(
            /comparison-lower-error/,
        );
        await expect(
            dayCard.locator("tbody tr").nth(1).locator("th"),
        ).toHaveCSS("font-weight", "700");
        await expect(
            dayCard.locator("tbody tr").nth(1).locator("th .sr-only"),
        ).toContainText(lowerError);
        await expect(
            dayCard.locator("tbody tr").nth(0).locator("th .sr-only"),
        ).toHaveCount(0);

        // Open Hours table shows 4 columns, names the small figures in the headings and repeats no Difference label.
        await expect(
            page.getByRole("heading", { name: hoursTitle, exact: true }),
        ).toBeVisible();
        await expect(
            page.locator(".comparison-hours-section > p.fine"),
        ).toHaveText(smallNumbersNote);
        const hourly = page.locator(".comparison-hours");
        await expect(hourly.getByRole("columnheader")).toHaveText(
            tr
                ? ["Saat", "Üretim", "KGÜP tahmini", "KGÜP"]
                : ["Hour", "Output", "KGÜP forecast", "KGÜP"],
        );
        await expect(
            hourly.locator("tbody th .comparison-hour-difference"),
        ).toHaveCount(0);
        await expect(
            page.getByText(
                /closer to actual|gerçekleşene.*yakındı|less error|daha az hata\)|Closer on complete days|Average daily error|Day total|\bMW\b/,
            ),
        ).toHaveCount(0);
        await checkWidths(page);
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`large values, inner table widths and phone keyboard traversal stay usable in ${language}`, async ({
        page,
    }) => {
        const thirdDate = "2026-12-01";
        const largeHours = (d: string) => [
            comparisonHour(d, 7, 123.456, 100.123, { planned: 110.234 }),
            comparisonHour(d, 8, 234.567, 200.456, { planned: 245.678 }),
            comparisonHour(d, 9, 345.678, 320.789, { planned: 310.111 }),
        ];
        const days = [thirdDate, previousDate, date].map((d, index) => ({
            ...scoredPlanDay,
            date: d,
            provisional_production: "none" as const,
            evidence: { ...comparisonEvidence(), gap_mwh: 333.33 },
            compared_intervals: 12,
            forecast_error_total_mwh: index === 1 ? 1456.78 : 1234.56,
            forecast_error_average_mwh: index === 1 ? 121.4 : 102.88,
            plan_error_total_mwh: index === 1 ? 1123.45 : 1567.89,
            plan_error_average_mwh: index === 1 ? 93.62 : 130.66,
            lower_error:
                index === 1 ? ("plan" as const) : ("forecast" as const),
            hours: largeHours(d),
        }));
        await mockHourlyComparison(page, language, "admin", () => ({
            ...hourlyComparison(),
            start_date: thirdDate,
            end_date: date,
            requested_days: 3,
            compared_days: 3,
            compared_intervals: 36,
            plan_state: "paired" as const,
            all_provisional: false,
            evidence: {
                ...scoredPlanDay.evidence,
                gap_mwh: 1111.11,
                provisional: "none",
            },
            forecast_error_total_mwh: 12345.67,
            forecast_error_average_mwh: 342.94,
            plan_error_total_mwh: 11234.56,
            plan_error_average_mwh: 312.07,
            lower_error: "plan" as const,
            days,
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto(`${comparison}&start=${thirdDate}&end=${date}`);

        // KGÜP wins at range level too (L4) with bold label and shaded row.
        const rangeCard = page.locator(
            ".comparison-range-overview .comparison-error-card",
        );
        await expect(rangeCard.locator("tbody tr").nth(1)).toHaveClass(
            /comparison-lower-error/,
        );
        await expect(
            rangeCard.locator("tbody tr").nth(1).locator("th"),
        ).toHaveCSS("font-weight", "700");
        await expect(rangeCard.locator("tbody tr").nth(0)).not.toHaveClass(
            /comparison-lower-error/,
        );

        // Phone list has zero aria-current, and fits 320 & 390 px without inner scroll.
        const list = page.locator(".comparison-list-table");
        await expect(list.getByRole("columnheader")).toHaveText(
            tr
                ? ["Tarih", "KGÜP tahmini", "KGÜP"]
                : ["Date", "KGÜP forecast", "KGÜP"],
        );
        await expect(list.locator("[aria-current]")).toHaveCount(0);
        await checkWidths(page, [320, 390]);

        // Keyboard traversal: open newest day via Enter, step Previous -> Previous -> Next -> Back.
        await page.setViewportSize({ width: 390, height: 844 });
        const rowButtons = list.locator("tbody button");
        await rowButtons.first().focus();
        await page.keyboard.press("Enter");
        const dayHeading = page.locator(".comparison-day-heading h3");
        await expect(dayHeading).toBeFocused();
        await checkWidths(page, [320, 390]);

        await page.setViewportSize({ width: 390, height: 844 });
        const back = page.getByRole("button", { name: backLabel, exact: true });
        const previous = page.getByRole("button", {
            name: previousLabel,
            exact: true,
        });
        const next = page.getByRole("button", { name: nextLabel, exact: true });

        // On a screen shorter than the day, opening it keeps the way back in view.
        await back.click();
        await page.setViewportSize({ width: 390, height: 400 });
        await rowButtons.first().click();
        await expect(dayHeading).toBeInViewport({ ratio: 1 });
        await expect(back).toBeInViewport({ ratio: 1 });
        await page.setViewportSize({ width: 390, height: 844 });

        await back.focus();
        await page.keyboard.press("Tab");
        await expect(previous).toBeFocused();
        await expect(next).toBeDisabled();

        // Step to middle day: Previous remains available and retains focus.
        await page.keyboard.press("Enter");
        await expect(page).toHaveURL(new RegExp(`day=${previousDate}`));
        await expect(previous).toBeFocused();

        // Step to oldest day: Previous is disabled and focus moves to the day heading.
        await page.keyboard.press("Enter");
        await expect(page).toHaveURL(new RegExp(`day=${thirdDate}`));
        await expect(previous).toBeDisabled();
        await expect(dayHeading).toBeFocused();

        // Tab to Next and step forward: Next remains available and retains focus.
        await page.keyboard.press("Tab");
        await expect(next).toBeFocused();
        await page.keyboard.press("Enter");
        await expect(page).toHaveURL(new RegExp(`day=${previousDate}`));
        await expect(next).toBeFocused();

        // Return to list via keyboard: aria-current clears and focus returns to middle day's row button.
        await back.focus();
        await page.keyboard.press("Enter");
        await expect(page).not.toHaveURL(/day=/);
        await expect(list.locator("[aria-current]")).toHaveCount(0);
        await expect(rowButtons.nth(1)).toBeFocused();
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
                        evidence: {
                            gap_mwh: tied ? 0 : 0.01,
                            per_interval: !tied,
                            provisional: "none",
                            calculated_afterwards_days: 0,
                        },
                        compared_intervals: tied ? 1 : 2,
                        forecast_error_total_mwh: tied ? 10.004 : 0.009,
                        forecast_error_average_mwh: tied ? 10.004 : 0.0045,
                        forecast_error_share: tied ? 1 : 0.001,
                        plan_error_share: tied ? 1 : 0.001,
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
            ).toHaveText(tr ? ["10,00", "%100,0"] : ["10.00", "100.0%"]);
            await expect(
                card.locator("tbody tr").nth(1).locator("td"),
            ).toHaveText(tr ? ["10,00", "%100,0"] : ["10.00", "100.0%"]);
            await expect(page.locator(".comparison-lower-error")).toHaveCount(
                0,
            );
            await expect(
                page.locator(".comparison-error-card strong"),
            ).toHaveCount(0);
            await expect(
                page.locator(".comparison-results .sr-only", {
                    hasText: lowerError,
                }),
            ).toHaveCount(0);
            expect(await accessibilityViolations(page)).toEqual([]);
        }

        // The displayed totals and shares tie even though the average broke the tie.
        tieMode = "average-break";
        await page.reload();
        const card = page.locator(".comparison-error-card");
        await expect(card.locator("tbody tr td")).toHaveText(
            tr
                ? ["0,01", "%0,1", "0,01", "%0,1"]
                : ["0.01", "0.1%", "0.01", "0.1%"],
        );
        await expect(card.locator(".comparison-lower-error")).toHaveCount(0);
        await expect(page.locator(".comparison-verdict")).toHaveText(
            tr
                ? "KGÜP tahmini saat başına 0,01 MWh daha yakın."
                : "KGÜP forecast is closer by 0.01 MWh per hour.",
        );
    });

    test(`a forecast-only day keeps its own labels outside a fully provisional paired score in ${language}`, async ({
        page,
    }) => {
        const missingPlanDay = {
            ...scoredPlanDay,
            date: previousDate,
            plan_state: "missing" as const,
            provisional_production: "some" as const,
            forecast_calculated_afterwards: true,
            evidence: comparisonEvidence("some", 1),
            worst_plan: null,
            worst_forecast: { start: "2026-12-02T07:00:00Z", ties: 0 },
            compared_intervals: 2,
            forecast_error_total_mwh: 2,
            forecast_error_average_mwh: 1,
            forecast_error_share: 0.1,
            plan_error_share: null,
            plan_error_total_mwh: null,
            plan_error_average_mwh: null,
            lower_error: null,
            hours: [
                comparisonHour(previousDate, 10, 12.0, 10.0, {
                    provisional: true,
                    planned: null,
                    lowerError: null,
                }),
                comparisonHour(previousDate, 11, 10, 10),
            ],
        };
        const paired = {
            ...scoredPlanDay,
            forecast_calculated_afterwards: true,
            evidence: {
                ...scoredPlanDay.evidence,
                calculated_afterwards_days: 1,
            },
        };
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...hourlyComparison(),
            start_date: previousDate,
            end_date: date,
            requested_days: 2,
            compared_days: 1,
            compared_intervals: 5,
            forecast_name: "model" as const,
            plan_state: "paired" as const,
            all_provisional: false,
            evidence: paired.evidence,
            forecast_error_total_mwh: 7.0,
            forecast_error_average_mwh: 1.4,
            forecast_error_share: 0.13,
            plan_error_share: 0.236,
            plan_error_total_mwh: 12.77,
            plan_error_average_mwh: 2.55,
            lower_error: "forecast" as const,
            days: [missingPlanDay, paired],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.setViewportSize({ width: 1280, height: 844 });
        await page.goto(`${comparison}&start=${previousDate}&end=${date}`);

        await expect(page.locator(".comparison-coverage")).toHaveText(
            tr
                ? "Ortak saatler · 2 günden 1 gün · 5 saat · Geçici üretim"
                : "Common hours · 1 of 2 days · 5 hours · Provisional output",
        );
        const rows = page.locator(".comparison-list-table tbody tr");
        const missingRow = rows.last();
        const provisional = tr
            ? "Kısmen geçici üretim"
            : "Partly provisional output";
        const model = tr ? "Model tahmini" : "Model forecast";
        await expect(
            page.locator(".comparison-list-table thead th").nth(1),
        ).toHaveText(model);
        await expect(rows.first().locator("th .fine")).toHaveCount(0);
        await expect(missingRow.locator("th .fine")).toHaveText([provisional]);
        await expect(missingRow.locator("td").nth(0)).toHaveText(
            tr ? "%10,0" : "10.0%",
        );
        await expect(missingRow.locator("td").nth(1)).toContainText("—");
        await missingRow.getByRole("button").click();
        const heading = page.locator(".comparison-day-heading");
        await expect(heading).toContainText(provisional);
        const dayCard = page.locator(".comparison-day .comparison-error-card");
        await expect(dayCard.locator("tbody th").first()).toContainText(model);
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

    test(`a plan-only day keeps its own label outside a fully provisional forecast score in ${language}`, async ({
        page,
    }) => {
        const forecastOnly = {
            ...scoredPlanDay,
            plan_state: "missing" as const,
            evidence: comparisonEvidence("all"),
            worst_plan: null,
            plan_error_share: null,
            plan_error_total_mwh: null,
            plan_error_average_mwh: null,
            lower_error: null,
            hours: dayHours.map((hour) => ({
                ...hour,
                planned_energy_mwh: null,
                plan_error_mwh: null,
                lower_error: null,
            })),
        };
        const planOnly = {
            ...missingPerformanceDay(previousDate, "forecast_not_available"),
            score_intervals: 1,
            plan_error_share: 0.227,
            plan_error_total_mwh: 2.27,
            plan_error_average_mwh: 2.27,
            plan_state: "missing" as const,
            evidence: comparisonEvidence("all"),
            hours: [
                comparisonHour(previousDate, 12, null, 10.0, {
                    planned: 12.27,
                    provisional: true,
                    scored: false,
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
            plan_state: "missing" as const,
            all_provisional: true,
            evidence: forecastOnly.evidence,
            forecast_error_total_mwh: 7.0,
            forecast_error_average_mwh: 1.4,
            forecast_error_share: 0.13,
            days: [planOnly, forecastOnly],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(`${comparison}&start=${previousDate}&end=${date}`);

        await expect(page.locator(".comparison-coverage")).toContainText(
            tr ? "Geçici üretim" : "Provisional output",
        );
        const rows = page.locator(".comparison-list-table tbody tr");
        await expect(rows.first().locator("th .fine")).toHaveCount(0);
        await expect(rows.last().locator("th .fine")).toHaveText(
            tr ? "Geçici" : "Provisional",
        );
    });

    test(`a day without a score still says that its output is provisional in ${language}`, async ({
        page,
    }) => {
        const unscored = {
            ...missingPerformanceDay(date, "forecast_not_available"),
            provisional_production: "all" as const,
            hours: [comparisonHour(date, 12, null, 10, { provisional: true })],
        };
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...hourlyComparison(),
            start_date: date,
            end_date: date,
            requested_days: 1,
            compared_days: 0,
            compared_intervals: 0,
            forecast_error_total_mwh: null,
            forecast_error_average_mwh: null,
            days: [unscored],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(`${comparison}&start=${date}&end=${date}`);
        await expect(
            page.locator(".comparison-hours tbody td").first(),
        ).toHaveText(tr ? "10,000" : "10.000");
        await expect(page.locator(".comparison-day-heading")).toContainText(
            tr ? "Geçici üretim" : "Provisional output",
        );
    });

    for (const planOnly of [false, true]) {
        test(`days without a score keep their provisional label beside a fully provisional ${planOnly ? "plan" : "forecast"} score in ${language}`, async ({
            page,
        }) => {
            const unscored = (day: string, provisional: "some" | "all") => ({
                ...missingPerformanceDay(day, "forecast_not_available"),
                provisional_production: provisional,
                hours: [
                    comparisonHour(day, 12, null, 10, { provisional: true }),
                    comparisonHour(day, 13, null, 10, {
                        provisional: provisional === "all",
                    }),
                ],
            });
            const errors = {
                compared_intervals: planOnly ? 0 : 1,
                forecast_error_total_mwh: planOnly ? null : 2,
                forecast_error_average_mwh: planOnly ? null : 2,
                plan_error_total_mwh: planOnly ? 2 : null,
                plan_error_average_mwh: planOnly ? 2 : null,
            };
            const scored = {
                ...missingPerformanceDay(date, "forecast_not_available"),
                ...errors,
                reason: planOnly ? ("forecast_not_available" as const) : null,
                score_intervals: 1,
                plan_state: "missing" as const,
                provisional_production: "all" as const,
                evidence: comparisonEvidence("all"),
                hours: [
                    comparisonHour(date, 12, planOnly ? null : 12, 10, {
                        planned: planOnly ? 12 : null,
                        provisional: true,
                        scored: !planOnly,
                    }),
                ],
            };
            await mockHourlyComparison(page, language, "viewer", () => ({
                ...hourlyComparison(),
                ...errors,
                start_date: "2026-12-01",
                end_date: date,
                requested_days: 3,
                compared_days: 1,
                compared_intervals: 1,
                plan_state: "missing" as const,
                evidence: scored.evidence,
                days: [
                    unscored("2026-12-01", "all"),
                    unscored(previousDate, "some"),
                    scored,
                ],
            }));
            await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
            await page.goto(`${comparison}&start=2026-12-01&end=${date}`);

            await expect(page.locator(".comparison-coverage")).toContainText(
                tr ? "Geçici üretim" : "Provisional output",
            );
            const labels = page
                .locator(".comparison-list-table tbody tr")
                .filter({ has: page.locator("th .fine") });
            await expect(labels).toHaveCount(2);
            await expect(labels.nth(0).locator("th .fine").first()).toHaveText(
                tr ? "Kısmen geçici üretim" : "Partly provisional output",
            );
            await expect(labels.nth(1).locator("th .fine").first()).toHaveText(
                tr ? "Geçici" : "Provisional",
            );
        });
    }

    test(`plan day without a forecast before filing still shows open KGÜP hours with inline reason in ${language}`, async ({
        page,
    }) => {
        const noBefore1530 = {
            ...missingPerformanceDay(date, "forecast_not_available"),
            forecast_name: "plan" as const,
            score_intervals: 1,
            plan_error_share: 0.227,
            plan_error_total_mwh: 2.27,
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
            page.getByText(tr ? "KGÜP tahmini yok" : "No KGÜP forecast", {
                exact: true,
            }),
        ).toBeVisible();
        const errors = page.locator(".comparison-error-card tbody td");
        await expect(errors).toHaveText(
            tr ? [/—/, /—/, "2,27", "%22,7"] : [/—/, /—/, "2.27", "22.7%"],
        );
        const cells = page
            .locator(".comparison-hours tbody tr")
            .first()
            .locator("td");
        await expect(cells.nth(0)).toHaveText(tr ? "10,000" : "10.000");
        await expect(cells.nth(1)).toContainText("—");
        await expect(cells.nth(2)).toHaveText(tr ? "12,270" : "12.270");
    });

    test(`plan matches retain both scores and a day-list badge in ${language}`, async ({
        page,
    }) => {
        const sameComparedDay = {
            ...scoredPlanDay,
            date,
            provisional_production: "none" as const,
            evidence: comparisonEvidence(),
            compared_intervals: 4,
            forecast_error_share: 0.155,
            plan_error_share: 0.154,
            forecast_error_total_mwh: 8.04,
            forecast_error_average_mwh: 2.01,
            plan_error_total_mwh: 8.0,
            plan_error_average_mwh: 2.0,
            lower_error: null,
            plan_matches_forecast: {
                kind: "compared" as const,
                forecast_time: null,
            },
            hours: [
                comparisonHour(date, 9, 12.01, 10, {
                    planned: 12.0,
                    lowerError: null,
                }),
                comparisonHour(date, 10, 14.01, 12, {
                    planned: 14.0,
                    lowerError: null,
                }),
                comparisonHour(date, 11, 16.01, 14, {
                    planned: 16.0,
                    lowerError: null,
                }),
                comparisonHour(date, 12, 18.01, 16, {
                    planned: 18.0,
                    lowerError: null,
                }),
            ],
        };
        const sameOtherDay = {
            ...scoredPlanDay,
            date: previousDate,
            provisional_production: "none" as const,
            evidence: { ...comparisonEvidence(), gap_mwh: 4 },
            compared_intervals: 4,
            forecast_error_total_mwh: 4.0,
            forecast_error_average_mwh: 1.0,
            plan_error_total_mwh: 8.0,
            plan_error_average_mwh: 2.0,
            lower_error: "forecast" as const,
            plan_matches_forecast: {
                kind: "other" as const,
                forecast_time: "09:50",
            },
            hours: [
                comparisonHour(previousDate, 9, 11, 10, {
                    planned: 12,
                    lowerError: "forecast",
                }),
                comparisonHour(previousDate, 10, 13, 12, {
                    planned: 14,
                    lowerError: "forecast",
                }),
                comparisonHour(previousDate, 11, 15, 14, {
                    planned: 16,
                    lowerError: "forecast",
                }),
                comparisonHour(previousDate, 12, 17, 16, {
                    planned: 18,
                    lowerError: "forecast",
                }),
            ],
        };
        await mockHourlyComparison(page, language, "admin", () => ({
            ...hourlyComparison(),
            start_date: previousDate,
            end_date: date,
            requested_days: 2,
            compared_days: 2,
            compared_intervals: 8,
            plan_state: "paired" as const,
            all_provisional: false,
            forecast_error_total_mwh: 12.04,
            forecast_error_average_mwh: 1.51,
            forecast_error_share: 0.116,
            plan_error_share: 0.154,
            plan_error_total_mwh: 16.0,
            plan_error_average_mwh: 2.0,
            lower_error: "forecast" as const,
            days: [sameOtherDay, sameComparedDay],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.setViewportSize({ width: 1280, height: 844 });
        await page.goto(`${comparison}&start=${previousDate}&end=${date}`);

        const rangeCard = page.locator(
            ".comparison-range-overview .comparison-error-card",
        );
        await expect(rangeCard.locator("tbody tr")).toHaveCount(2);
        await expect(rangeCard.locator("tbody tr td:last-child")).toHaveText(
            tr ? ["%11,6", "%15,4"] : ["11.6%", "15.4%"],
        );
        await expect(page.locator(".comparison-range-overview")).toContainText(
            tr
                ? "KGÜP, 2 günün 1 gününde yuvarlanmış tahminle aynı."
                : "KGÜP matches the rounded forecast on 1 of 2 days.",
        );

        const matchLabel = tr ? "Yuvarlanınca aynı" : "Same when rounded";
        const listRows = page.locator(".comparison-list-table tbody tr");
        await expect(listRows.nth(0).locator("th .fine")).toHaveText(
            matchLabel,
        );
        // The other day's plan equals a forecast of another time, not the one in its row.
        await expect(listRows.nth(1).locator("th")).not.toContainText(
            matchLabel,
        );
        await expect(listRows.nth(0).locator("td")).toHaveText(
            tr ? ["%15,5", "%15,4"] : ["15.5%", "15.4%"],
        );
        await expect(listRows.nth(0).locator("strong")).toHaveCount(0);
        const dayCard = page.locator(".comparison-day .comparison-error-card");
        await expect(dayCard.locator("tbody tr th")).toHaveText([
            tr ? /KGÜP tahmini.*Pyracast/ : /KGÜP forecast.*Pyracast/,
            tr ? /KGÜP.*Santral/ : /KGÜP.*Plant/,
        ]);
        await expect(dayCard.locator("tbody tr td:last-child")).toHaveText(
            tr ? ["%15,5", "%15,4"] : ["15.5%", "15.4%"],
        );
        await expect(
            page.locator(".comparison-day .comparison-lower-error"),
        ).toHaveCount(0);
        await expect(page.locator(".comparison-plan-match")).toHaveText(
            tr
                ? "KGÜP, karşılaştırılan 4 saatin tümünde yuvarlanmış tahminle aynı."
                : "KGÜP matches the rounded forecast in all 4 compared hours.",
        );
        await expect(page.locator(".comparison-hours strong")).toHaveCount(0);

        // Switching to the other-forecast-match day shows the 09:50 line and keeps 2-row card + highlights.
        await listRows.nth(1).getByRole("button").click();
        await expect(dayCard.locator("tbody tr")).toHaveCount(2);
        await expect(dayCard.locator("tbody tr").nth(0)).toHaveClass(
            /comparison-lower-error/,
        );
        await expect(page.locator(".comparison-plan-match")).toHaveText(
            tr
                ? "KGÜP, karşılaştırılan 4 saatin tümünde yuvarlanmış 09:50 tahminimizle aynı."
                : "KGÜP matches our rounded 09:50 forecast in all 4 compared hours.",
        );
        await expect(
            page
                .locator(".comparison-hours tbody tr")
                .first()
                .locator("strong"),
        ).toHaveCount(1);
        await checkWidths(page, [390, 1280]);
        expect(await accessibilityViolations(page)).toEqual([]);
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
            evidence: { ...comparisonEvidence(), gap_mwh: 2 },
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

test("the days table marks the lower error share and neither when both show equal", async ({
    page,
}) => {
    const day = (on: string, forecast: number, plan: number) => ({
        ...scoredPlanDay,
        date: on,
        forecast_error_share: forecast,
        plan_error_share: plan,
        lower_error: "plan" as const,
        hours: [comparisonHour(on, 10, 18.0, 15.0, { planned: 19.0 })],
    });
    await mockHourlyComparison(page, "en", "viewer", () => ({
        ...hourlyComparison(),
        start_date: previousDate,
        end_date: date,
        requested_days: 2,
        compared_days: 2,
        plan_state: "paired" as const,
        days: [day(previousDate, 0.14, 0.139), day(date, 0.14, 0.14)],
    }));
    await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(`${comparison}&start=${previousDate}&end=${date}`);
    const rows = page.locator(".comparison-list-table tbody tr");
    await expect(rows.nth(0).locator("td")).toHaveText(["14.0%", "14.0%"]);
    await expect(rows.nth(0).locator("strong")).toHaveCount(0);
    await expect(rows.nth(1).locator("td")).toHaveText([
        "14.0%",
        "13.9% lower error",
    ]);
    await expect(rows.nth(1).locator("strong")).toHaveCount(1);
});

test("each step between days counts while the last one is still being shown", async ({
    page,
}) => {
    const days = ["2026-11-30", "2026-12-01", previousDate, date];
    await mockHourlyComparison(page, "en", "viewer", () => ({
        ...hourlyComparison(),
        start_date: days[0]!,
        end_date: date,
        requested_days: 4,
        compared_days: 4,
        days: days.map((day) => ({ ...scoredPlanDay, date: day })),
    }));
    await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(`${comparison}&start=${days[0]}&end=${date}&day=${date}`);
    const shownDay = page.locator(".comparison-day-heading time").first();
    await expect(shownDay).toHaveAttribute("datetime", date);
    const browser = await page.context().newCDPSession(page);
    await browser.send("Emulation.setCPUThrottlingRate", { rate: 6 });

    await page.getByRole("button", { name: "Previous day" }).focus();
    await page.keyboard.press("Enter");
    await page.keyboard.press("Enter");
    await expect(shownDay).toHaveAttribute("datetime", days[1]!);
    await expect(page).toHaveURL(new RegExp(`day=${days[1]}`));

    await page.getByRole("button", { name: "Next day" }).focus();
    await page.keyboard.press("Enter");
    await page.keyboard.press("Enter");
    await expect(shownDay).toHaveAttribute("datetime", date);
    await expect(page).toHaveURL(new RegExp(`day=${date}`));
});

for (const language of ["en", "tr"] as const) {
    test(`partial calendar months keep their own paired and plan-only coverage in ${language}`, async ({
        page,
    }) => {
        const tr = language === "tr";
        const first = "2025-12-31";
        const last = "2026-01-01";
        const paired = {
            ...scoredPlanDay,
            date: last,
            provisional_production: "none" as const,
            evidence: { ...comparisonEvidence(), gap_mwh: 2 },
            forecast_slot_at: "2025-12-31T06:50:00Z",
            compared_intervals: 2,
            score_intervals: 2,
            forecast_error_total_mwh: 4,
            plan_error_total_mwh: 2,
            forecast_error_share: 0.4,
            plan_error_share: 0.2,
            lower_error: "plan" as const,
            hours: [
                comparisonHour(last, 10, 4, 2, { planned: 1 }),
                comparisonHour(last, 11, 6, 8, { planned: 9 }),
            ],
        };
        const plan = {
            ...missingPerformanceDay(first, "forecast_not_available"),
            plan_state: "missing" as const,
            score_intervals: 1,
            plan_error_total_mwh: 1,
            plan_error_share: 0.125,
            hours: [
                comparisonHour(first, 11, null, 8, {
                    planned: 9,
                    scored: false,
                }),
            ],
        };
        const shared = {
            forecast_error_share: 0.4,
            plan_error_share: 0.2,
            plan_state: "paired" as const,
            lower_error: "plan" as const,
            compared_intervals: 2,
            compared_days: 1,
        };
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...hourlyComparison(),
            ...shared,
            start_date: first,
            end_date: last,
            requested_days: 2,
            daylight_intervals: 3,
            forecast_error_total_mwh: 4,
            plan_error_total_mwh: 2,
            months: [
                {
                    start_date: first,
                    end_date: first,
                    requested_days: 1,
                    compared_days: 1,
                    daylight_intervals: 1,
                    compared_intervals: 1,
                    forecast_error_share: null,
                    plan_error_share: 0.125,
                    plan_state: "missing",
                    lower_error: null,
                },
                {
                    ...shared,
                    start_date: last,
                    end_date: last,
                    requested_days: 1,
                    daylight_intervals: 2,
                },
            ],
            days: [plan, paired],
        }));
        for (const width of [390, 1440]) {
            await page.setViewportSize({ width, height: 844 });
            await page.goto(`${comparison}&start=${first}&end=${last}`);
            const months = page.locator(".comparison-months tbody tr");
            await expect(months.first().getByRole("rowheader")).toContainText(
                "2025",
            );
            await expect(months.first().getByRole("cell")).toHaveText([
                /—/,
                tr ? "%12,5" : "12.5%",
            ]);
            await expect(months.last().getByRole("rowheader")).toContainText(
                "2026",
            );
            await expect(months.last().locator(".fine")).toHaveText(
                tr
                    ? "Ortak saatler · 1 gün · 2 saat"
                    : "Common hours · 1 day · 2 hours",
            );
            await expect(months.last().locator("strong")).toContainText(
                tr ? "%20,0" : "20.0%",
            );
            await expect(
                page.locator(
                    ".comparison-range-overview .comparison-error-card tbody td:last-child",
                ),
            ).toHaveText(tr ? ["%40,0", "%20,0"] : ["40.0%", "20.0%"]);
            const list = page.locator(".comparison-list-table tbody tr");
            await expect(list.last().getByRole("cell")).toHaveText([
                /—/,
                tr ? "%12,5" : "12.5%",
            ]);
            await checkWidths(page, [width]);
            await list.last().getByRole("button").click();
            const detail = page.locator(
                ".comparison-day .comparison-error-card",
            );
            await expect(detail.locator("tbody td:last-child")).toHaveText([
                /—/,
                tr ? "%12,5" : "12.5%",
            ]);
            await checkWidths(page, [width]);
        }
    });
}

// Outside the plant's time zone the page has one more line, which names it.
for (const timezoneId of ["Europe/Istanbul", "UTC"])
    test.describe(() => {
        test.use({ timezoneId });
        for (const language of ["en", "tr"] as const)
            test(`phone shows the first interval and both signed destinations in ${language} from ${timezoneId}`, async ({
                page,
            }) => {
                const tr = language === "tr";
                await mockHourlyComparison(
                    page,
                    language,
                    "viewer",
                    (query) => {
                        const single = query.get("start_date") === date;
                        return {
                            ...hourlyComparison(),
                            ...scoredPlanDay,
                            start_date: single ? date : previousDate,
                            end_date: date,
                            requested_days: single ? 1 : 2,
                            compared_days: 1,
                            days: single
                                ? [scoredPlanDay]
                                : [
                                      missingPerformanceDay(previousDate),
                                      scoredPlanDay,
                                  ],
                        };
                    },
                );
                await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
                await page.emulateMedia({ reducedMotion: "reduce" });
                await page.setViewportSize({ width: 390, height: 844 });
                const firstRow = async (selector: string) => {
                    const first = page.locator(selector + " tbody tr").first();
                    await expect(first).toBeVisible();
                    await page.evaluate(() =>
                        window.scrollTo({ top: 0, behavior: "instant" }),
                    );
                    expect(await page.evaluate(() => window.scrollY)).toBe(0);
                    const bottoms = await first
                        .locator("th, td")
                        .evaluateAll((cells) =>
                            cells.map((cell) => {
                                const walker = document.createTreeWalker(
                                    cell,
                                    NodeFilter.SHOW_TEXT,
                                );
                                let node = walker.nextNode();
                                while (node && !node.textContent?.trim())
                                    node = walker.nextNode();
                                if (!node)
                                    throw new Error("Missing first row text");
                                const range = document.createRange();
                                range.selectNodeContents(node);
                                return range.getBoundingClientRect().bottom;
                            }),
                        );
                    expect(Math.max(...bottoms)).toBeLessThanOrEqual(844);
                };
                await page.goto(`${comparison}&start=${date}&end=${date}`);
                await firstRow(".comparison-hours");
                await expect(page.locator(".comparison-verdict")).toHaveText(
                    tr
                        ? "KGÜP tahmini 5,77 MWh daha yakın."
                        : "KGÜP forecast is closer by 5.77 MWh.",
                );
                const links = page.locator(".comparison-jump");
                await expect(links).toHaveCount(2);
                for (const [i, delta] of ["−3", "−5"].entries()) {
                    const button = links.nth(i);
                    const value = delta + (tr ? ",000" : ".000");
                    await expect(button).toContainText(value);
                    await button.press("Enter");
                    const target = page
                        .locator(".comparison-hours tbody tr")
                        .nth(i + 3);
                    await expect(target).toBeFocused();
                    await expect(target.locator("td").nth(i + 1)).toContainText(
                        value,
                    );
                }
                await checkWidths(page, [320, 390]);
                await page.goto(
                    `${comparison}&start=${previousDate}&end=${date}`,
                );
                await firstRow(".comparison-list-table");
                await expect(
                    page.locator(".comparison-disclosure"),
                ).toContainText(tr ? "2–3 Ara 2026" : /2\s*–\s*3 Dec 2026/);
                await page.locator(".comparison-date-button").first().click();
                await firstRow(".comparison-hours");
            });
    });

test("daily labels use the provisional share of scored hours", async ({
    page,
}) => {
    await mockHourlyComparison(page, "en", "viewer", () => ({
        ...hourlyComparison(),
        ...scoredPlanDay,
        start_date: "2026-12-01",
        end_date: date,
        requested_days: 3,
        compared_days: 3,
        evidence: { ...scoredPlanDay.evidence, provisional: "some" },
        days: (["none", "some", "all"] as const).map((provisional, i) => ({
            ...scoredPlanDay,
            date: "2026-12-0" + (i + 1),
            provisional_production: i === 2 ? "all" : "some",
            evidence: { ...scoredPlanDay.evidence, provisional },
        })),
    }));
    await page.goto(comparison + "&start=2026-12-01&end=" + date);
    const headers = page.locator(".comparison-list-table tbody th");
    await expect(headers).toHaveCount(3);
    await expect(headers.last()).not.toContainText(/provisional/i);
    await expect(headers.nth(1)).toContainText("Partly provisional output");
    await expect(headers.first()).toContainText("Provisional");
});

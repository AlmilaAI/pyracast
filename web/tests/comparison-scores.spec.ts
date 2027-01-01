import { accessibilityViolations } from "./support/accessibility";
import {
    comparisonHour,
    hourlyComparison,
    methodDate,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { withFont } from "./support/font";
import { expect, test } from "./support/test";
import {
    missingPerformanceDay,
    paged,
    plant,
    region,
} from "./support/workspace";

test.use({ hasTouch: true });

const comparison = `${plantPath}/production/?view=comparison`;
const labels = {
    en: {
        errorTitle: "Hourly error (MWh)",
        hours: "Hours (MWh)",
        days: "Error / output",
        back: "Back to days",
        waiting: "Production not in yet",
        noForecast: "No forecast",
        export: "Download Excel",
        previous: "Previous day",
        next: "Next day",
        provisional: "Partly provisional output",
        provisionalForecast: "From 9 days of production",
        outage: "Outage",
        smallNumbers:
            "Small numbers show output − forecast and output − KGÜP. Bold marks the closer value.",
        lowerError: "lower error",
    },
    tr: {
        errorTitle: "Saatlik hata (MWh)",
        hours: "Saatler (MWh)",
        days: "Hata / üretim",
        back: "Günlere dön",
        waiting: "Üretim henüz gelmedi",
        noForecast: "Tahmin yok",
        export: "Excel indir",
        previous: "Önceki gün",
        next: "Sonraki gün",
        provisional: "Kısmen geçici üretim",
        provisionalForecast: "9 günlük üretimle",
        outage: "Kesinti",
        smallNumbers:
            "Küçük sayılar üretim − tahmin ve üretim − KGÜP farklarıdır. Kalın değer üretime daha yakındır.",
        lowerError: "daha az hata",
    },
} as const;

for (const language of ["en", "tr"] as const) {
    const copy = labels[language];
    const tr = language === "tr";

    test(`shows the energy error card and open hourly table without prose in ${language}`, async ({
        page,
    }) => {
        await mockHourlyComparison(page, language, "viewer", () => {
            const data = hourlyComparison();
            const latest = data.days.at(-1)!;
            return {
                ...data,
                start_date: methodDate,
                end_date: methodDate,
                requested_days: 1,
                compared_days: 1,
                compared_intervals: latest.compared_intervals,
                forecast_error_total_mwh: latest.forecast_error_total_mwh,
                forecast_error_average_mwh: latest.forecast_error_average_mwh,
                days: [latest],
            };
        });
        await page.goto(`${comparison}&start=${methodDate}&end=${methodDate}`);
        await expect(
            page.getByRole("heading", { name: copy.errorTitle, exact: true }),
        ).toBeVisible();
        await expect(
            page.getByRole("heading", { name: copy.hours, exact: true }),
        ).toBeVisible();
        await expect(page.locator(".comparison-day details")).toHaveCount(0);
        await expect(page.locator(".comparison-day-heading")).toContainText(
            copy.provisional,
        );
        await expect(
            page.locator(".comparison-error-card tbody td"),
        ).toHaveText(tr ? ["31,50", "%26,4"] : ["31.50", "26.4%"]);
        await expect(
            page.getByText(
                /Day total|Gün toplamı|Days not compared|Karşılaştırılamayan günler|means no value|değer olmadığını gösterir|\bMW\b|\bkW\b/,
            ),
        ).toHaveCount(0);
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`marks only the day whose forecast rests on a few days of production in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await mockHourlyComparison(page, language, "viewer", () => {
            const data = hourlyComparison();
            return {
                ...data,
                days: data.days.map((day) =>
                    day.date === methodDate
                        ? { ...day, provisional_record_days: 9 }
                        : day,
                ),
            };
        });
        const notice = page.locator("[data-provisional-forecast]");
        await page.goto(`${comparison}&start=2026-11-05&end=${methodDate}`);
        await expect(page.locator(".comparison-list")).toBeVisible();
        await expect(notice).toHaveCount(0);
        await expect(
            page
                .locator(".comparison-list-table tbody tr")
                .filter({ hasText: copy.provisionalForecast })
                .locator("time"),
        ).toHaveAttribute("datetime", methodDate);

        await page.locator(".comparison-date-button").first().click();
        await expect(notice).toHaveText(
            tr
                ? "Santralin 9 günlük üretimiyle hesaplandı."
                : "Calculated with 9 days of the plant's production.",
        );

        await page
            .getByRole("button", { name: copy.previous, exact: true })
            .click();
        await expect(notice).toHaveCount(0);
        await expect(page.locator(".comparison-day")).toBeVisible();
    });

    test(`phone 390 px master-detail opens days, skips non-openable rows, restores focus, and splits on desktop in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        const dates = [
            "2026-11-05",
            "2026-11-06",
            "2026-11-07",
            "2026-11-08",
            "2026-11-09",
            "2026-11-10",
            methodDate,
        ];
        const requests = await mockHourlyComparison(
            page,
            language,
            "admin",
            () => {
                const base = hourlyComparison();
                const day11 = base.days[2]!;
                const day10 = base.days[1]!;
                const planDays = dates.map((d, idx) => {
                    if (idx === 5) {
                        // Non-openable day between 11 Nov and 9 Nov so arrows must skip it.
                        return missingPerformanceDay(
                            d,
                            "forecast_not_available",
                        );
                    }
                    if (idx === 6) {
                        return {
                            ...day11,
                            date: d,
                            plan_state: "paired" as const,
                            compared_intervals: 2,
                            forecast_error_total_mwh: 3,
                            forecast_error_average_mwh: 1.5,
                            plan_error_total_mwh: 5,
                            plan_error_average_mwh: 2.5,
                            lower_error: "forecast" as const,
                            hours: [
                                comparisonHour(d, 10, 21, 20, { planned: 18 }),
                                comparisonHour(d, 11, 18, 20, { planned: 23 }),
                            ],
                        };
                    }
                    return {
                        ...day10,
                        date: d,
                        provisional_production: "none" as const,
                        plan_state: "paired" as const,
                        compared_intervals: 2,
                        forecast_error_total_mwh: 4,
                        forecast_error_average_mwh: 2,
                        forecast_error_share: 0.075,
                        plan_error_share: 0.15,
                        plan_error_total_mwh: 6,
                        plan_error_average_mwh: 3,
                        lower_error: "forecast" as const,
                        hours: [
                            comparisonHour(d, 10, 22, 20, { planned: 17 }),
                            comparisonHour(d, 11, 18, 20, { planned: 23 }),
                        ],
                    };
                });
                return {
                    ...base,
                    start_date: dates[0]!,
                    end_date: methodDate,
                    requested_days: 7,
                    compared_days: 6,
                    evidence: day11.evidence,
                    compared_intervals: 12,
                    plan_state: "paired" as const,
                    all_provisional: false,
                    forecast_error_total_mwh: 23,
                    forecast_error_average_mwh: 1.92,
                    plan_error_total_mwh: 35,
                    plan_error_average_mwh: 2.92,
                    lower_error: "forecast" as const,
                    days: planDays,
                };
            },
        );
        await page.goto(`${comparison}&start=${dates[0]}&end=${methodDate}`);

        const rangeOverview = page.locator(".comparison-range-overview");
        const listSection = page.locator(".comparison-list");
        const daySection = page.locator(".comparison-day");
        const heading = page.locator(".comparison-day-heading h3");
        const back = page.getByRole("button", { name: copy.back, exact: true });
        const previous = page.getByRole("button", {
            name: copy.previous,
            exact: true,
        });
        const next = page.getByRole("button", { name: copy.next, exact: true });

        // At 390 px range start: range card, coverage, and Days list visible; ComparisonDay hidden; no aria-current.
        await expect(rangeOverview).toBeVisible();
        await expect(listSection).toBeVisible();
        await expect(daySection).toBeHidden();
        await expect(listSection.locator("[aria-current]")).toHaveCount(0);
        await expect(
            page.getByRole("heading", { name: copy.days, exact: true }),
        ).toBeVisible();
        await expect(page.locator(".comparison-coverage")).toHaveText(
            tr
                ? "Ortak saatler · 7 günden 6 gün · 12 saat · Kısmen geçici üretim"
                : "Common hours · 6 of 7 days · 12 hours · Partly provisional output",
        );
        await expect(
            page.locator(".comparison-list-table tbody"),
        ).toContainText(copy.noForecast);
        const listRows = page.locator(".comparison-list-table tbody tr");
        expect(
            await listRows
                .first()
                .locator("td")
                .last()
                .evaluate((el) => getComputedStyle(el, "::after").content),
        ).toBe('"›" / ""');
        expect(
            await listRows
                .nth(1)
                .locator("td")
                .last()
                .evaluate((el) => getComputedStyle(el, "::after").content),
        ).toBe("none");

        // Zero horizontal overflow on phone range view in both default and Arial fonts.
        for (const font of [null, "Arial, Liberation Sans, sans-serif"]) {
            await withFont(page, font, async () => {
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBeLessThanOrEqual(390);
            });
        }
        expect(await accessibilityViolations(page)).toEqual([]);

        // Keyboard Tab order reaches Download Excel then row buttons with ::after outline.
        const excel = page.getByRole("button", { name: copy.export });
        const rowButtons = page.locator(".comparison-list-table tbody button");
        await page.locator(".comparison-disclosure").focus();
        await page.keyboard.press("Tab");
        await expect(excel).toBeFocused();
        await page.keyboard.press("Tab");
        await expect(rowButtons.first()).toBeFocused();
        await expect(rowButtons.first()).toHaveCSS("outline-width", "0px");
        expect(
            await rowButtons
                .first()
                .evaluate((el) => getComputedStyle(el, "::after").outlineWidth),
        ).toBe("2px");

        const initialRequests = requests.length;
        const initialHistory = await page.evaluate(() => window.history.length);

        // Tapping row 0 (11 Nov) opens day view, hides range card & list, focuses heading.
        await rowButtons.first().tap();
        await expect(page).toHaveURL(new RegExp(`day=${methodDate}`));
        await expect(daySection).toBeVisible();
        await expect(rangeOverview).toBeHidden();
        await expect(listSection).toBeHidden();
        await expect(heading).toBeFocused();
        await expect(back).toBeVisible();
        await expect(back).toHaveText(copy.back);
        await expect(previous).toHaveText("←");
        await expect(
            daySection.getByRole("heading", { name: copy.hours, exact: true }),
        ).toBeVisible();
        await expect(daySection.locator("details")).toHaveCount(0);
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(390);
        expect(await accessibilityViolations(page)).toEqual([]);

        // Clicking Previous day (←) skips non-openable 10 Nov and lands on 9 Nov.
        await previous.click();
        await expect(page).toHaveURL(/day=2026-11-09/);
        await expect(next).toBeVisible();
        await expect(next).toHaveText("→");
        expect(await page.evaluate(() => window.history.length)).toBe(
            initialHistory,
        );
        expect(requests).toHaveLength(initialRequests);

        // Clicking Back to days restores range card & list, clears aria-current, and moves focus to 9 Nov's row button.
        await back.click();
        await expect(page).not.toHaveURL(/day=/);
        await expect(rangeOverview).toBeVisible();
        await expect(listSection).toBeVisible();
        await expect(daySection).toBeHidden();
        await expect(listSection.locator("[aria-current]")).toHaveCount(0);
        const nov9Button = page
            .locator(".comparison-list-table tbody button")
            .filter({ hasText: tr ? "9 Kas" : "9 Nov" });
        await expect(nov9Button).toBeFocused();

        // At 1280 px desktop: list and day sit side-by-side, active day has aria-current, and phone nav is absent.
        await page.setViewportSize({ width: 1280, height: 844 });
        await expect(rangeOverview).toBeVisible();
        await expect(listSection).toBeVisible();
        await expect(daySection).toBeVisible();
        await expect(listSection.locator("[aria-current='true']")).toHaveCount(
            1,
        );
        await expect(
            page.locator(".comparison-day .archive-date-nav"),
        ).toHaveCount(0);
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(1280);
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`outage hour and missing value agree across card, list and open hourly table with zero prose in ${language}`, async ({
        page,
    }) => {
        const day = methodDate;
        await mockHourlyComparison(page, language, "viewer", () => {
            const base = hourlyComparison();
            const scoredDay = {
                date: day,
                forecast_calculated_afterwards: true,
                forecast_update_state: "failed" as const,
                reason: null,
                forecast_slot_at: "2026-11-10T06:50:00Z",
                provisional_production: "none" as const,
                plan_state: "paired" as const,
                compared_intervals: 3,
                forecast_error_total_mwh: 3,
                forecast_error_average_mwh: 1,
                forecast_error_share: 0.075,
                plan_error_share: 0.15,
                evidence: {
                    gap_mwh: 3,
                    per_interval: false,
                    provisional: "none" as const,
                    calculated_afterwards_days: 1,
                },
                plan_error_total_mwh: 6,
                plan_error_average_mwh: 2,
                lower_error: "forecast" as const,
                hours: [
                    comparisonHour(day, 10, 21, 20, { planned: 18 }),
                    comparisonHour(day, 11, 18, 20, { planned: 23 }),
                    comparisonHour(day, 12, 0, 0, {
                        planned: 1,
                        outage: true,
                        scored: true,
                    }),
                    comparisonHour(day, 13, 15, null, {
                        planned: 16,
                        scored: false,
                    }),
                ],
            };
            return {
                ...base,
                start_date: "2026-11-10",
                end_date: day,
                requested_days: 2,
                compared_days: 1,
                compared_intervals: 3,
                plan_state: "paired" as const,
                all_provisional: false,
                forecast_error_total_mwh: 3,
                forecast_error_average_mwh: 1,
                forecast_error_share: 0.075,
                plan_error_share: 0.15,
                evidence: {
                    gap_mwh: 3,
                    per_interval: false,
                    provisional: "none" as const,
                    calculated_afterwards_days: 1,
                },
                plan_error_total_mwh: 6,
                plan_error_average_mwh: 2,
                lower_error: "forecast" as const,
                days: [
                    missingPerformanceDay("2026-11-10", "forecast_updating"),
                    scoredDay,
                ],
            };
        });

        for (const width of [390, 1280]) {
            await page.setViewportSize({ width, height: 844 });
            await page.goto(`${comparison}&start=2026-11-10&end=${day}`);

            // Range error card values + forecast lower-error mark.
            const rangeCard = page.locator(
                ".comparison-range-overview .comparison-error-card",
            );
            const fcRow = rangeCard.locator("tbody tr").nth(0);
            const planRow = rangeCard.locator("tbody tr").nth(1);
            await expect(fcRow).toHaveClass(/comparison-lower-error/);
            await expect(fcRow.locator(".sr-only")).toContainText(
                copy.lowerError,
            );
            await expect(fcRow.locator("td")).toHaveText(
                tr ? ["3,00", "%7,5"] : ["3.00", "7.5%"],
            );
            await expect(planRow).not.toHaveClass(/comparison-lower-error/);
            await expect(planRow.locator("td")).toHaveText(
                tr ? ["6,00", "%15,0"] : ["6.00", "15.0%"],
            );

            // The day's row repeats the shares of its card and names the hours they rest on; a full-outage day shows Outage/Kesinti.
            const listRows = page.locator(".comparison-list-table tbody tr");
            await expect(listRows.nth(0).locator("th .fine")).toHaveText(
                tr
                    ? [
                          "Model tahmini",
                          "3/4 saat",
                          "Tahmin güncellemesi tamamlanamadı.",
                          "· Kesinti",
                      ]
                    : [
                          "Model forecast",
                          "3 of 4 hours",
                          "The forecast update was not completed.",
                          "· Outage",
                      ],
            );
            await expect(
                listRows.nth(0).locator("td").nth(0).locator("strong"),
            ).toContainText(tr ? "%7,5" : "7.5%");
            await expect(listRows.nth(0).locator("td").nth(1)).toHaveText(
                tr ? "%15,0" : "15.0%",
            );
            await expect(listRows.nth(1).locator("td")).toHaveText(
                tr ? "Tahmin güncelleniyor" : "Forecast updating",
            );

            if (width === 390) {
                await listRows.nth(0).getByRole("button").tap();
            }
            await expect(
                page.locator(".comparison-day .comparison-error-card tbody td"),
            ).toHaveText(
                tr
                    ? ["3,00", "%7,5", "6,00", "%15,0"]
                    : ["3.00", "7.5%", "6.00", "15.0%"],
            );

            // Open hourly table: no note; no repeated Fark/Difference in rows;
            // hour 3 has Kesinti/Outage; hour 4 has —.
            await expect(
                page.locator(".comparison-hours-section > p.fine"),
            ).toHaveText(copy.smallNumbers);
            const hourRows = page.locator(".comparison-hours tbody tr");
            await expect(hourRows).toHaveCount(4);
            await expect(
                hourRows.nth(0).locator("th .comparison-hour-difference"),
            ).toHaveCount(0);
            await expect(
                hourRows.nth(0).locator("td").nth(1).locator("strong"),
            ).toContainText(tr ? "−1,000" : "−1.000");
            await expect(
                hourRows.nth(2).locator("th .comparison-hour-difference"),
            ).toHaveText(copy.outage);
            await expect(
                hourRows.nth(2).locator("td .comparison-hour-difference"),
            ).toHaveCount(2);
            await expect(hourRows.nth(3).locator("td").nth(0)).toContainText(
                "—",
            );
            await expect(
                hourRows.nth(3).locator("td .comparison-hour-difference"),
            ).toHaveCount(0);

            // Zero explanatory prose, daily total cards, or MW/kW power units.
            await expect(
                page.getByText(
                    /closer to actual|gerçekleşene.*yakındı|not scored|puanlanmaz|means no value|değer olmadığını|Day total|Gün toplamı|Days not compared|Karşılaştırılamayan günler|\bMW\b|\bkW\b/,
                ),
            ).toHaveCount(0);
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBeLessThanOrEqual(width);
            expect(await accessibilityViolations(page)).toEqual([]);
        }
    });

    test(`shows one notice when all days share an uncompared reason with or without forecast hours in ${language}`, async ({
        page,
    }) => {
        let mode: "single" | "empty-range" | "forecast-hours-range" = "single";
        await mockHourlyComparison(page, language, "viewer", () => {
            const data = hourlyComparison();
            const pending = missingPerformanceDay(
                methodDate,
                "production_not_in_yet",
            );
            if (mode === "single") {
                return {
                    ...data,
                    start_date: methodDate,
                    end_date: methodDate,
                    requested_days: 1,
                    compared_days: 0,
                    compared_intervals: 0,
                    forecast_error_total_mwh: null,
                    forecast_error_average_mwh: null,
                    days: [pending],
                };
            }
            const withHours = mode === "forecast-hours-range";
            const buildPending = (d: string) => ({
                ...missingPerformanceDay(d, "production_not_in_yet"),
                hours: withHours
                    ? [
                          comparisonHour(d, 10, 12.5, null, { scored: false }),
                          comparisonHour(d, 11, 14.0, null, { scored: false }),
                      ]
                    : [],
            });
            return {
                ...data,
                start_date: "2026-11-10",
                end_date: methodDate,
                requested_days: 2,
                compared_days: 0,
                compared_intervals: 0,
                forecast_error_total_mwh: null,
                forecast_error_average_mwh: null,
                days: [buildPending("2026-11-10"), buildPending(methodDate)],
            };
        });
        await page.goto(comparison);
        await expect(page.getByText(copy.waiting, { exact: true })).toHaveCount(
            1,
        );
        await expect(page.locator(".comparison-score")).toHaveCount(0);

        for (const nextMode of [
            "empty-range",
            "forecast-hours-range",
        ] as const) {
            mode = nextMode;
            await page.goto(`${comparison}&start=2026-11-10&end=${methodDate}`);
            await expect(
                page.getByText(copy.waiting, { exact: true }),
            ).toHaveCount(1);
            await expect(
                page.locator(".comparison-list-table,.comparison-day"),
            ).toHaveCount(0);
        }
    });

    test(`a pending day with plan hours keeps its inline reason when opened in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 320, height: 844 });
        await mockHourlyComparison(page, language, "viewer", () => {
            const base = hourlyComparison();
            const day10 = {
                ...base.days[1]!,
                plan_state: "paired" as const,
                plan_error_total_mwh: 12,
                plan_error_average_mwh: 4,
                lower_error: "forecast" as const,
            };
            const pendingWithPlan = {
                ...missingPerformanceDay(methodDate, "production_not_in_yet"),
                plan_state: "missing" as const,
                hours: [
                    comparisonHour(methodDate, 10, null, null, {
                        planned: 2,
                        scored: false,
                    }),
                ],
            };
            return {
                ...base,
                start_date: "2026-11-09",
                end_date: methodDate,
                requested_days: 3,
                compared_days: 1,
                compared_intervals: 3,
                plan_state: "paired" as const,
                forecast_error_total_mwh: 10.5,
                forecast_error_average_mwh: 3.5,
                plan_error_total_mwh: 12,
                plan_error_average_mwh: 4,
                lower_error: "forecast" as const,
                days: [
                    missingPerformanceDay(
                        "2026-11-09",
                        "incomplete_or_invalid_day",
                    ),
                    day10,
                    pendingWithPlan,
                ],
            };
        });
        await page.goto(`${comparison}&start=2026-11-09&end=${methodDate}`);
        const waitingRow = page
            .locator(".comparison-list-table tbody tr")
            .first();
        await expect(waitingRow.locator("td")).toHaveText(copy.waiting);
        await expect(waitingRow.locator("td")).toHaveAttribute("colspan", "2");
        await waitingRow.getByRole("button").click();
        await expect(page.locator(".comparison-day > p")).toHaveText([
            copy.waiting,
        ]);
        await expect(
            page.locator(".comparison-day .comparison-score"),
        ).toHaveCount(0);
        await expect(page.locator(".comparison-hours tbody tr")).toHaveCount(1);
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(320);
    });

    test(`a refreshed range clamps an old page and restores closed page focus on phone in ${language}`, async ({
        page,
    }) => {
        const first = "2026-10-12";
        let shortened = false;
        await mockHourlyComparison(page, language, "viewer", () => {
            const data = hourlyComparison();
            const latest = data.days.at(-1)!;
            const days = Array.from({ length: 31 }, (_, index) => ({
                ...latest,
                date: new Date(Date.UTC(2026, 9, 12 + index))
                    .toISOString()
                    .slice(0, 10),
            }));
            return {
                ...data,
                start_date: first,
                requested_days: shortened ? 30 : 31,
                compared_days: shortened ? 30 : 31,
                days: shortened ? days.slice(1) : days,
            };
        });
        await page.clock.install({ time: new Date("2026-11-12T12:00:00Z") });
        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto(`${comparison}&start=${first}&end=${methodDate}`);
        const list = page.locator(".comparison-list-table tbody tr");
        const previousPage = page.getByRole("button", {
            name: tr ? "Önceki sayfa" : "Previous page",
            exact: true,
        });
        const nextPage = page.getByRole("button", {
            name: tr ? "Sonraki sayfa" : "Next page",
            exact: true,
        });
        await expect(list).toHaveCount(30);
        await expect(previousPage).toHaveAttribute("aria-disabled", "true");
        await previousPage.focus();
        await page.keyboard.press("Enter");
        await expect(list).toHaveCount(30);
        await nextPage.click();
        await expect(list).toHaveCount(1);
        await expect(nextPage).toHaveAttribute("aria-disabled", "true");
        await nextPage.focus();
        await page.keyboard.press("Enter");
        await expect(list).toHaveCount(1);
        await previousPage.click();
        await expect(list).toHaveCount(30);
        await nextPage.click();
        await expect(list).toHaveCount(1);
        // Open day on page 2 then go back -> returns to page 2 and restores focus to that row button.
        const page2Row = list.first().getByRole("button");
        await page2Row.click();
        await page.getByRole("button", { name: copy.back }).click();
        await expect(list).toHaveCount(1);
        await expect(page2Row).toBeFocused();

        shortened = true;
        await page.clock.runFor(5_000);
        const refreshed = page.waitForResponse((response) =>
            response.url().includes("/performance/"),
        );
        await page.evaluate(() =>
            document.dispatchEvent(
                new Event("visibilitychange", { bubbles: true }),
            ),
        );
        await refreshed;
        await expect(list).toHaveCount(30);
    });

    test(`no-plan error card shows total with share, marks missing share on zero production, and collapses never-produced ranges in ${language}`, async ({
        page,
    }) => {
        let mode: "with-share" | "zero-production" | "never-produced" =
            "with-share";
        const kwhUnits = {
            regime: "unlicensed" as const,
            energy: "kWh" as const,
            power: "kW" as const,
            dc_power: "kWp" as const,
            ac_power: "kW AC" as const,
            scale: 1000 as const,
            summary_step: 1,
            summary_decimals: 0,
            hourly_step: 1,
            hourly_decimals: 0,
        };
        await mockHourlyComparison(page, language, "admin", () => {
            const base = hourlyComparison();
            if (mode === "never-produced") {
                return {
                    ...base,
                    display_units: kwhUnits,
                    start_date: "2026-11-01",
                    end_date: methodDate,
                    requested_days: 2,
                    compared_days: 0,
                    compared_intervals: 0,
                    plan_state: "none" as const,
                    forecast_error_total_mwh: null,
                    forecast_error_average_mwh: null,
                    forecast_error_share: null,
                    days: [
                        missingPerformanceDay(
                            "2026-11-01",
                            "incomplete_or_invalid_day",
                        ),
                        missingPerformanceDay(
                            methodDate,
                            "production_not_in_yet",
                        ),
                    ],
                };
            }
            const zero = mode === "zero-production";
            const day = {
                ...base.days[2]!,
                plan_state: "none" as const,
                compared_intervals: 10,
                forecast_error_total_mwh: 0.05,
                forecast_error_average_mwh: 0.005,
                forecast_error_share: zero ? null : 0.031,
                plan_matches_forecast: null,
            };
            return {
                ...base,
                display_units: kwhUnits,
                start_date: "2026-11-10",
                end_date: methodDate,
                requested_days: 2,
                compared_days: 1,
                compared_intervals: 10,
                plan_state: "none" as const,
                forecast_error_total_mwh: 0.05,
                forecast_error_average_mwh: 0.005,
                forecast_error_share: zero ? null : 0.031,
                days: [
                    missingPerformanceDay(
                        "2026-11-10",
                        "production_not_in_yet",
                    ),
                    day,
                ],
            };
        });
        // Match the plant's display_units to kWh so ForecastPerformance renders the kWh card.
        const kwhPlant = { ...plant, display_units: kwhUnits };
        await page.route("**/api/tenants/1/sites/", (route) =>
            route.fulfill({
                json: paged([
                    {
                        ...region,
                        id: 11,
                        name: kwhPlant.name,
                        status: "approved",
                        plant: kwhPlant,
                        reminder: null,
                    },
                ]),
            }),
        );
        await page.route("**/api/tenants/1/regions/11/plants/", (route) =>
            route.fulfill({ json: paged([kwhPlant]) }),
        );

        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto(`${comparison}&start=2026-11-10&end=${methodDate}`);
        const scores = page.locator(
            ".comparison-range-overview .comparison-error-card tbody td",
        );
        await expect(scores).toHaveText(tr ? ["50", "%3,1"] : ["50", "3.1%"]);
        await expect(
            page.locator(".comparison-list-table thead th"),
        ).toHaveText(tr ? ["Tarih", "Tahmin"] : ["Date", "Forecast"]);
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(390);
        expect(await accessibilityViolations(page)).toEqual([]);

        mode = "zero-production";
        await page.goto(`${comparison}&start=2026-11-10&end=${methodDate}`);
        await expect(scores.first()).toHaveText("50");
        await expect(scores.last()).toContainText("—");

        mode = "never-produced";
        await page.goto(`${comparison}&start=2026-11-01&end=${methodDate}`);
        await expect(
            page.getByText(tr ? "Üretim eksik" : "Production missing", {
                exact: true,
            }),
        ).toHaveCount(1);
        await expect(
            page.locator(".comparison-list-table,.comparison-score"),
        ).toHaveCount(0);
    });
}

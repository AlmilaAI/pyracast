import type { Locator, Page } from "@playwright/test";
import { accessibilityViolations } from "./support/accessibility";
import {
    hourlyComparison,
    methodDate,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { withFont } from "./support/font";
import { expect, test } from "./support/test";

const comparison = `${plantPath}/production/?view=comparison`;
const date = "2026-12-03";
const slot = "2026-12-02T06:50:00Z";
const hourlyValues: readonly (readonly [
    actual: number,
    forecast: number,
    plan: number,
])[] = [
    [0, 0.05, 0.27],
    [0, 2.03, 10.3],
    [6.28, 4.07, 20.3],
    [13.9, 9.6, 29.0],
    [31.18, 13.08, 23.6],
    [38.42, 13.87, 25.3],
    [37.18, 11.76, 20.0],
    [27.89, 7.34, 21.3],
    [11.01, 3.0, 19.1],
    [2.89, 1.62, 10.3],
    [0, 0.06, 0.22],
];
const endpoint = (hour: number) =>
    `${date}T${String(hour).padStart(2, "0")}:00:00+03:00`;
const hours = hourlyValues.map(([actual, forecast], index) => ({
    start: endpoint(index + 7),
    end: endpoint(index + 8),
    measured_energy_mwh: actual,
    predicted_energy_mwh: forecast,
    error_mwh: Number((forecast - actual).toFixed(2)),
    provisional_production: true,
    scored: true,
}));
type MockVerdict = {
    closer: "forecast" | "plan" | "equal";
    margin_mwh: number;
    error_reduction_percent: number | null;
};

function mockVerdict(
    forecast: number | null,
    planValue: number | null,
): MockVerdict | null {
    if (forecast == null || planValue == null) return null;
    const fAbs = Math.abs(forecast);
    const pAbs = Math.abs(planValue);
    const diff = Math.abs(pAbs - fAbs);
    const margin = Math.abs(diff) >= 1e15 ? diff : Math.round(diff * 100) / 100;
    if (margin === 0)
        return {
            closer: "equal",
            margin_mwh: 0,
            error_reduction_percent: null,
        };
    const closer = fAbs < pAbs ? "forecast" : "plan";
    const larger = Math.max(fAbs, pAbs);
    const share =
        larger >= 1e15
            ? Math.round((diff / larger) * 100)
            : Number(
                  (BigInt(Math.round(diff * 100)) * 100n +
                      BigInt(Math.round(larger * 100)) / 2n) /
                      BigInt(Math.round(larger * 100)),
              );
    return { closer, margin_mwh: margin, error_reduction_percent: share };
}

function mockPlanHour(
    start: string,
    end: string,
    actual: number | null,
    forecast: number | null,
    planned: number,
    provisional: boolean,
    basisMatches = true,
) {
    const planErr =
        basisMatches && actual != null
            ? Number((planned - actual).toFixed(3))
            : null;
    const forecastErr =
        forecast != null && actual != null
            ? Number((forecast - actual).toFixed(3))
            : null;
    const closer =
        planErr == null || forecastErr == null
            ? null
            : Math.abs(forecastErr) < Math.abs(planErr)
              ? ("forecast" as const)
              : Math.abs(planErr) < Math.abs(forecastErr)
                ? ("plan" as const)
                : ("equal" as const);
    return {
        start,
        end,
        actual_energy_mwh: actual,
        forecast_energy_mwh: forecast,
        planned_energy_mwh: planned,
        plan_error_mwh: planErr,
        forecast_error_mwh: forecastErr,
        closer,
        provisional_production: provisional,
        scored: true,
    };
}

const plan = {
    source: "first_kgup" as const,
    measurement_basis_matches: true,
    forecast_slot_at: slot,
    planned_energy_mwh: 179.69,
    plan_error_mwh: 10.94,
    plan_hourly_mae_mwh: 9.08,
    forecast_hourly_mae_mwh: 9.69,
    hourly_verdict: mockVerdict(9.69, 9.08),
    daily_verdict: mockVerdict(-102.27, 10.94),
    matched_hours: 11,
    planned_hours: 11,
    hours: hours.map(
        ({ start, end, measured_energy_mwh, predicted_energy_mwh }, index) =>
            mockPlanHour(
                start,
                end,
                measured_energy_mwh,
                predicted_energy_mwh,
                hourlyValues[index]![2],
                true,
            ),
    ),
};
const scoredDay = {
    date,
    status: "matched" as const,
    reason: null,
    comparison_interval_minutes: 60 as const,
    forecast_slot_at: slot,
    measured_energy_mwh: 168.75,
    predicted_energy_mwh: 66.48,
    error_mwh: -102.27,
    interval_mae_mw: 9.69,
    matched_intervals: 11,
    provisional_production: "all" as const,
    hours,
    plan_comparison: plan,
};
const dayWithoutForecast = {
    ...scoredDay,
    status: "missing" as const,
    reason: "forecast_not_available" as const,
    forecast_slot_at: null,
    predicted_energy_mwh: null,
    error_mwh: null,
    matched_intervals: 0,
    interval_mae_mw: null,
    hours: [],
    plan_comparison: {
        ...plan,
        forecast_slot_at: null,
        forecast_hourly_mae_mwh: null,
        plan_hourly_mae_mwh: null,
        hourly_verdict: null,
        daily_verdict: null,
        matched_hours: 0,
        hours: plan.hours.map((hour) => ({
            ...hour,
            forecast_energy_mwh: null,
            forecast_error_mwh: null,
            closer: null,
        })),
    },
};
const summary = {
    mode: "automatic",
    source: "first_kgup",
    availability: "available",
    compared_hour_days: 14,
    compared_plan_days: 14,
    forecast_closer_days: 11,
    plan_closer_days: 3,
    equal_days: 0,
    matched_hours: 154,
    forecast_hourly_mae_mwh: 5.14,
    plan_hourly_mae_mwh: 7.51,
    forecast_daily_mae_mwh: 34.07,
    plan_daily_mae_mwh: 49.77,
    hourly_verdict: mockVerdict(5.14, 7.51),
    hourly_total_verdict: null as MockVerdict | null,
    daily_verdict: mockVerdict(34.07, 49.77),
} as const;

const singleDaySummary = {
    ...summary,
    compared_hour_days: 1,
    compared_plan_days: 1,
    forecast_closer_days: 0,
    plan_closer_days: 1,
    equal_days: 0,
    matched_hours: 11,
    forecast_hourly_mae_mwh: 9.69,
    plan_hourly_mae_mwh: 9.08,
    forecast_daily_mae_mwh: 102.27,
    plan_daily_mae_mwh: 10.94,
    forecast_hourly_error_sum_mwh: 106.55,
    plan_hourly_error_sum_mwh: 99.88,
    hourly_verdict: mockVerdict(9.69, 9.08),
    hourly_total_verdict: mockVerdict(106.55, 99.88),
    daily_verdict: mockVerdict(102.27, 10.94),
};

function partialRangeDay(day: string): typeof scoredDay {
    const forecastSlot = day === date ? slot : "2026-12-01T06:50:00Z";
    const pairedHours = hours.map((hour, index) => ({
        ...hour,
        start: hour.start.replace(date, day),
        end: hour.end.replace(date, day),
        measured_energy_mwh: 10,
        predicted_energy_mwh: index === 5 ? 18.05 : 10,
        error_mwh: index === 5 ? 8.05 : 0,
    }));
    return {
        ...scoredDay,
        date: day,
        forecast_slot_at: forecastSlot,
        measured_energy_mwh: 110,
        predicted_energy_mwh: 118.05,
        error_mwh: 8.05,
        interval_mae_mw: 0.73,
        hours: pairedHours,
        plan_comparison: {
            ...plan,
            forecast_slot_at: forecastSlot,
            planned_energy_mwh: 114,
            plan_error_mwh: 4,
            forecast_hourly_mae_mwh: 0.73,
            plan_hourly_mae_mwh: 0.36,
            hourly_verdict: mockVerdict(0.73, 0.36),
            daily_verdict: mockVerdict(8.05, 4),
            hours: pairedHours.map((hour, index) =>
                mockPlanHour(
                    hour.start,
                    hour.end,
                    hour.measured_energy_mwh,
                    hour.predicted_energy_mwh,
                    index === 5 ? 14 : 10,
                    true,
                ),
            ),
        },
    };
}

async function checkWidths(page: Page, totals?: Locator) {
    for (const width of [320, 390]) {
        await page.setViewportSize({ width, height: 844 });
        for (const font of ["", "Arial, Liberation Sans, sans-serif"]) {
            await withFont(page, font || null, async () => {
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBe(width);
                for (const region of await page
                    .locator(".comparison-results .table-scroll")
                    .all()) {
                    expect(
                        await region.evaluate(
                            (element) =>
                                element.scrollWidth - element.clientWidth,
                        ),
                    ).toBe(0);
                    await expect(region).not.toHaveAttribute("tabindex", "0");
                }
                if (totals) {
                    expect(
                        await totals.evaluate((table) => {
                            const region = table.closest(".table-scroll")!;
                            const bounds = region.getBoundingClientRect();
                            const left = bounds.left + region.clientLeft;
                            const right = left + region.clientWidth;
                            const fits = (rect: DOMRect) =>
                                rect.left >= left && rect.right <= right;
                            return {
                                headers: [...table.querySelectorAll("th")].map(
                                    (header) =>
                                        fits(header.getBoundingClientRect()),
                                ),
                                amounts: [
                                    ...table.querySelectorAll("tbody td"),
                                ].map((cell) => {
                                    const amount =
                                        cell.querySelector("strong") ?? cell;
                                    const range = document.createRange();
                                    range.selectNodeContents(
                                        amount.firstChild!,
                                    );
                                    const [rect] = range.getClientRects();
                                    const lineHeight = parseFloat(
                                        getComputedStyle(amount).lineHeight,
                                    );
                                    return (
                                        range.getClientRects().length === 1 &&
                                        !!rect &&
                                        rect.height <= lineHeight + 1 &&
                                        fits(rect)
                                    );
                                }),
                            };
                        }),
                    ).toEqual({
                        headers: [true, true, true, true],
                        amounts: [true, true, true, true],
                    });
                }
            });
        }
    }
}

async function expectDayWithoutRangeTotals(page: Page, tr: boolean) {
    const day = page.locator("section.comparison-day");
    await expect(
        day.getByRole("heading", {
            name: tr ? "Ortalama saatlik hata" : "Average hourly error",
        }),
    ).toBeVisible();
    await expect(
        day.getByText(tr ? "11 saat karşılaştırıldı" : "11 hours compared", {
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        day.getByRole("heading", {
            name: tr ? "Gün toplamı (MWh)" : "Day total (MWh)",
        }),
    ).toBeVisible();
    await expect(
        day.getByRole("columnheader", {
            name: tr ? "Toplam (MWh)" : "Total (MWh)",
            exact: true,
        }),
    ).toHaveCount(0);
    await expect(
        day.getByText(/less hourly error in total|saatlik hataları toplamda/),
    ).toHaveCount(0);
}

type RangeSummary = {
    forecast_hourly_error_sum_mwh: number | null;
    plan_hourly_error_sum_mwh: number | null;
    hourly_verdict?: MockVerdict | null;
    hourly_total_verdict?: MockVerdict | null;
    daily_verdict?: MockVerdict | null;
} & {
    [Key in keyof typeof summary]?: (typeof summary)[Key] extends number
        ? number
        : (typeof summary)[Key];
};

async function openRange(
    page: Page,
    language: "en" | "tr",
    requested: number,
    figures: RangeSummary,
    pairedDay?: (day: string) => typeof scoredDay,
) {
    const last = Date.parse(date);
    const dates = Array.from({ length: requested }, (_, index) =>
        new Date(last - (requested - index - 1) * 86_400_000)
            .toISOString()
            .slice(0, 10),
    );
    const first = dates[0]!;
    const merged = { ...summary, ...figures };
    const planSummary = {
        ...merged,
        hourly_verdict:
            figures.hourly_verdict !== undefined
                ? figures.hourly_verdict
                : mockVerdict(
                      merged.forecast_hourly_mae_mwh,
                      merged.plan_hourly_mae_mwh,
                  ),
        hourly_total_verdict:
            figures.hourly_total_verdict !== undefined
                ? figures.hourly_total_verdict
                : mockVerdict(
                      merged.forecast_hourly_error_sum_mwh,
                      merged.plan_hourly_error_sum_mwh,
                  ),
        daily_verdict:
            figures.daily_verdict !== undefined
                ? figures.daily_verdict
                : mockVerdict(
                      merged.forecast_daily_mae_mwh,
                      merged.plan_daily_mae_mwh,
                  ),
    };
    await mockHourlyComparison(page, language, "viewer", () => ({
        ...hourlyComparison(),
        start_date: first,
        end_date: date,
        requested_days: requested,
        plan_comparison: planSummary,
        days: dates.map((day, index) => {
            if (pairedDay) {
                return index < requested - planSummary.compared_hour_days
                    ? {
                          ...dayWithoutForecast,
                          date: day,
                          plan_comparison: null,
                      }
                    : pairedDay(day);
            }
            return day === date
                ? scoredDay
                : {
                      ...scoredDay,
                      date: day,
                      hours: [],
                      plan_comparison: { ...plan, hours: [] },
                  };
        }),
    }));
    await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
    await page.goto(`${comparison}&start=${first}&end=${date}`);
}

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";
    const title = tr ? "Saatlik hata" : "Hourly error";
    const averageTitle = tr ? "Ortalama saatlik hata" : "Average hourly error";
    const totalTitle = tr ? "Toplam (MWh)" : "Total (MWh)";
    const totalSentence =
        /less hourly error in total|saatlik hataları toplamda/;
    const closerDays = /Closer on complete days|Daha yakın olduğu tam gün/;
    const tie = tr
        ? "İkisinin de ortalaması 1,00 MW."
        : "Both averaged 1.00 MW.";

    test(`a month shows both hourly error measures and keeps the opened day separate in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 1280, height: 844 });
        await openRange(page, language, 30, {
            forecast_hourly_mae_mwh: 5.98,
            plan_hourly_mae_mwh: 8.73,
            forecast_hourly_error_sum_mwh: 1973.4,
            plan_hourly_error_sum_mwh: 2880.9,
            matched_hours: 330,
            compared_hour_days: 30,
            forecast_closer_days: 25,
            plan_closer_days: 5,
        });
        await expect(
            page.getByRole("heading", { name: title, exact: true }),
        ).toBeVisible();
        const table = page.getByRole("table", { name: title, exact: true });
        await expect(table.getByRole("columnheader")).toHaveText([
            tr ? "Ortalama (MW)" : "Average (MW)",
            totalTitle,
        ]);
        await expect(table.getByRole("rowheader")).toHaveText([
            "Pyracast",
            tr ? "Santral planı (KGÜP)" : "Plant plan (KGÜP)",
        ]);
        await expect(table.locator("tbody td")).toHaveText(
            tr
                ? ["5,98 daha yakın", "1.973,40", "8,73", "2.880,90"]
                : ["5.98 closer", "1,973.40", "8.73", "2,880.90"],
        );
        await expect(table.locator("strong")).toHaveText(
            tr ? "5,98 daha yakın" : "5.98 closer",
        );
        await expect(
            page.getByText(
                tr
                    ? "Pyracast gerçekleşene ortalamada 2,75 MW daha yakındı (%32 daha az hata)."
                    : "Pyracast was 2.75 MW closer to actual on average (32% less error).",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "30 günde karşılaştırılan 330 saatte Pyracast'in saatlik hataları toplamda 907,50 MWh daha azdı."
                    : "Over 330 compared hours on 30 days, Pyracast had 907.50 MWh less hourly error in total.",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Daha yakın olduğu tam gün: Pyracast 25, santral planı 5"
                    : "Closer on complete days: Pyracast 25 days, plant plan 5 days",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "30 günde 330 saat karşılaştırıldı"
                    : "330 hours on 30 days compared",
                { exact: true },
            ),
        ).toHaveCount(0);
        await expect(
            page.getByRole("heading", {
                name: tr ? "Ortalama günlük hata" : "Average daily error",
            }),
        ).toBeVisible();
        await expect(page.getByText(/imbalance|dengesizlik/i)).toHaveCount(0);
        await checkWidths(page, table);
        await page.locator(".comparison-date-button").first().click();
        await expectDayWithoutRangeTotals(page, tr);
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`the hourly and daily comparisons can favor opposite sides in ${language}`, async ({
        page,
    }) => {
        await openRange(page, language, 2, {
            forecast_hourly_mae_mwh: 0.91,
            plan_hourly_mae_mwh: 0.55,
            forecast_hourly_error_sum_mwh: 20,
            plan_hourly_error_sum_mwh: 12,
            matched_hours: 22,
            compared_hour_days: 2,
            compared_plan_days: 2,
            forecast_daily_mae_mwh: 0,
            plan_daily_mae_mwh: 6,
        });
        const table = page.getByRole("table", { name: title, exact: true });
        await expect(table.locator("strong")).toHaveText(
            tr ? "0,55 daha yakın" : "0.55 closer",
        );
        await expect(
            page.getByText(
                tr
                    ? "Santral planı gerçekleşene ortalamada 0,36 MW daha yakındı (%40 daha az hata)."
                    : "The plant plan was 0.36 MW closer to actual on average (40% less error).",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "2 günde karşılaştırılan 22 saatte santral planının saatlik hataları toplamda 8,00 MWh daha azdı."
                    : "Over 22 compared hours on 2 days, the plant plan had 8.00 MWh less hourly error in total.",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Pyracast gerçekleşene günde ortalama 6,00 MWh daha yakındı."
                    : "Pyracast was 6.00 MWh a day closer to actual on average.",
            ),
        ).toBeVisible();
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`hourly totals name the days covered in a partial range in ${language}`, async ({
        page,
    }) => {
        await openRange(
            page,
            language,
            30,
            {
                forecast_hourly_mae_mwh: 0.73,
                plan_hourly_mae_mwh: 0.36,
                forecast_daily_mae_mwh: 8.05,
                plan_daily_mae_mwh: 4,
                forecast_hourly_error_sum_mwh: 16.1,
                plan_hourly_error_sum_mwh: 8,
                matched_hours: 22,
                compared_hour_days: 2,
                compared_plan_days: 2,
                forecast_closer_days: 0,
                plan_closer_days: 2,
            },
            partialRangeDay,
        );
        await expect(
            page.getByText(
                tr
                    ? "Seçilen 30 günün 2 gününde karşılaştırılan 22 saatte santral planının saatlik hataları toplamda 8,10 MWh daha azdı."
                    : "Over 22 compared hours on 2 of 30 days, the plant plan had 8.10 MWh less hourly error in total.",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(tr ? "(%51 daha az hata)" : "(51% less error)"),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Daha yakın olduğu tam gün: Pyracast 0, santral planı 2"
                    : "Closer on complete days: Pyracast 0 days, plant plan 2 days",
                { exact: true },
            ),
        ).toBeVisible();
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`a range with one compared day shows coverage with the averages in ${language}`, async ({
        page,
    }) => {
        await openRange(page, language, 30, singleDaySummary, () => scoredDay);
        await expect(
            page.getByRole("heading", { name: averageTitle, level: 3 }),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Seçilen 30 günün 1 gününde 11 saat karşılaştırıldı"
                    : "11 hours on 1 of 30 days compared",
            ),
        ).toBeVisible();
        await expect(
            page.getByRole("columnheader", { name: totalTitle, exact: true }),
        ).toHaveCount(0);
        await expect(page.getByText(totalSentence)).toHaveCount(0);
        await expect(
            page.getByText(
                tr
                    ? "Daha yakın olduğu tam gün: Pyracast 0, santral planı 1"
                    : "Closer on complete days: Pyracast 0 days, plant plan 1 day",
                { exact: true },
            ),
        ).toBeVisible();
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    for (const state of [
        "different totals",
        "equal totals",
        "zero totals",
    ] as const) {
        test(`equal hourly averages show ${state} in ${language}`, async ({
            page,
        }) => {
            const zero = state === "zero totals";
            const different = state === "different totals";
            await openRange(page, language, zero ? 30 : 10, {
                forecast_hourly_mae_mwh: zero ? 0 : 1,
                plan_hourly_mae_mwh: zero ? 0 : 1,
                forecast_hourly_error_sum_mwh: zero
                    ? 0
                    : different
                      ? 99.5
                      : 100,
                plan_hourly_error_sum_mwh: zero ? 0 : different ? 100.49 : 100,
                matched_hours: zero ? 4 : 100,
                compared_hour_days: zero ? 2 : 10,
                forecast_closer_days: zero ? 0 : 5,
                plan_closer_days: zero ? 0 : 5,
                compared_plan_days: zero ? 0 : 10,
            });
            const table = page.getByRole("table", { name: title, exact: true });
            await expect(table).toBeVisible();
            await expect(table.locator("strong")).toHaveCount(0);
            await expect(
                page.getByText(
                    zero
                        ? tr
                            ? "İkisinin de ortalaması 0,00 MW."
                            : "Both averaged 0.00 MW."
                        : tie,
                ),
            ).toBeVisible();
            const section = table.locator("xpath=ancestor::section[1]");
            await expect(
                section.getByText(
                    tr
                        ? "İkisi de aynı yakınlıktaydı."
                        : "Both were equally close.",
                ),
            ).toHaveCount(0);
            if (different) {
                await expect(
                    page.getByText(
                        tr
                            ? "10 günde karşılaştırılan 100 saatte Pyracast'in saatlik hataları toplamda 0,99 MWh daha azdı."
                            : "Over 100 compared hours on 10 days, Pyracast had 0.99 MWh less hourly error in total.",
                    ),
                ).toBeVisible();
            } else {
                await expect(page.getByText(totalSentence)).toHaveCount(0);
                if (zero) {
                    await expect(table.locator("tbody td")).toHaveText(
                        Array<string>(4).fill(tr ? "0,00" : "0.00"),
                    );
                    await expect(
                        page.getByText(
                            tr
                                ? "Seçilen 30 günün 2 gününde 4 saat karşılaştırıldı"
                                : "4 hours on 2 of 30 days compared",
                        ),
                    ).toHaveCount(1);
                    await expect(page.getByText(closerDays)).toHaveCount(0);
                } else {
                    await expect(
                        page.getByText(
                            tr
                                ? "10 günde 100 saat karşılaştırıldı"
                                : "100 hours on 10 days compared",
                        ),
                    ).toBeVisible();
                    await expect(page.getByText(closerDays)).toBeVisible();
                }
            }
            expect(await accessibilityViolations(page)).toEqual([]);
        });
    }

    test(`an unavailable hourly total leaves the range averages visible in ${language}`, async ({
        page,
    }) => {
        await openRange(page, language, 14, {
            forecast_hourly_error_sum_mwh: null,
            plan_hourly_error_sum_mwh: null,
        });
        await expect(
            page.getByRole("heading", { name: averageTitle, level: 3 }),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "14 günde 154 saat karşılaştırıldı"
                    : "154 hours on 14 days compared",
            ),
        ).toBeVisible();
        await expect(
            page.getByRole("columnheader", { name: totalTitle, exact: true }),
        ).toHaveCount(0);
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`a Pyracast-only range gives the complete coverage denominator in ${language}`, async ({
        page,
    }) => {
        await mockHourlyComparison(page, language, "viewer");
        await page.goto(`${comparison}&start=2026-11-09&end=${methodDate}`);
        await expect(
            page.getByText(
                tr
                    ? "Seçilen 3 günün 2 gününde 12 saat karşılaştırıldı"
                    : "12 hours on 2 of 3 days compared",
            ),
        ).toBeVisible();
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`year-size hourly totals fit and stay out of the tab order in ${language}`, async ({
        page,
    }) => {
        await openRange(page, language, 365, {
            forecast_hourly_mae_mwh: 8.39,
            plan_hourly_mae_mwh: 10.33,
            forecast_hourly_error_sum_mwh: 28710.58,
            plan_hourly_error_sum_mwh: 35349.26,
            matched_hours: 3422,
            compared_hour_days: 245,
        });
        const table = page.getByRole("table", { name: title, exact: true });
        await expect(table).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Seçilen 365 günün 245 gününde karşılaştırılan 3.422 saatte Pyracast'in saatlik hataları toplamda 6.638,68 MWh daha azdı."
                    : "Over 3,422 compared hours on 245 of 365 days, Pyracast had 6,638.68 MWh less hourly error in total.",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(tr ? "(%19 daha az hata)" : "(19% less error)"),
        ).toBeVisible();
        const verdict = table.locator("xpath=ancestor::section[1]/p[1]");
        const bodySize = await verdict.evaluate(
            (paragraph) => getComputedStyle(paragraph).fontSize,
        );
        expect(
            await table
                .locator("tbody td:first-of-type, th[scope]")
                .evaluateAll((cells) =>
                    cells.map((cell) => getComputedStyle(cell).fontSize),
                ),
        ).toEqual([bodySize, bodySize, bodySize, bodySize, bodySize, bodySize]);
        await checkWidths(page, table);
        const time = page.getByRole("combobox", {
            name: tr ? "Tahmin saati" : "Forecast time",
        });
        const excel = page.getByRole("button", {
            name: tr ? "Excel indir" : "Download Excel",
        });
        await time.focus();
        await page.keyboard.press("Tab");
        await expect(excel).toBeFocused();
        await page.keyboard.press("Tab");
        await expect(
            page.locator(".comparison-pages button").first(),
        ).toBeFocused();
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    for (const planAverage of [58, 57.9]) {
        test(`the range table rounds the error share against ${planAverage} MW in ${language}`, async ({
            page,
        }) => {
            await openRange(page, language, 2, {
                forecast_hourly_mae_mwh: 57.71,
                plan_hourly_mae_mwh: planAverage,
                forecast_hourly_error_sum_mwh: 5771,
                plan_hourly_error_sum_mwh: planAverage === 58 ? 5800 : 5790,
                matched_hours: 100,
                compared_hour_days: 2,
            });
            await expect(
                page.getByRole("table", { name: title, exact: true }),
            ).toBeVisible();
            await expect(
                page.getByText(
                    planAverage === 58
                        ? tr
                            ? "(%1 daha az hata)"
                            : "(1% less error)"
                        : tr
                          ? "Pyracast gerçekleşene ortalamada 0,19 MW daha yakındı."
                          : "Pyracast was 0.19 MW closer to actual on average.",
                    { exact: planAverage !== 58 },
                ),
            ).toBeVisible();
            expect(await accessibilityViolations(page)).toEqual([]);
        });
    }

    test(`the range table rounds an error share just below the next percent in ${language}`, async ({
        page,
    }) => {
        await openRange(page, language, 2, {
            forecast_hourly_mae_mwh: 5_000_000_000,
            plan_hourly_mae_mwh: 999_999_999_999.99,
            forecast_hourly_error_sum_mwh: 10_000_000_000,
            plan_hourly_error_sum_mwh: 1_999_999_999_999.98,
            matched_hours: 2,
            compared_hour_days: 2,
            compared_plan_days: 0,
            forecast_closer_days: 0,
            plan_closer_days: 0,
        });
        const table = page.getByRole("table", { name: title, exact: true });
        const verdict = table.locator("xpath=ancestor::section[1]/p[1]");
        await expect(verdict).toContainText(
            tr ? "(%99 daha az hata)." : "(99% less error).",
        );
        await expect(verdict).not.toContainText(tr ? "%100" : "100%");
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`a range with very large errors shows the error share in ${language}`, async ({
        page,
    }) => {
        await openRange(page, language, 2, {
            forecast_hourly_mae_mwh: 1,
            plan_hourly_mae_mwh: 1e308,
            forecast_hourly_error_sum_mwh: null,
            plan_hourly_error_sum_mwh: null,
            compared_hour_days: 1,
            matched_hours: 1,
            compared_plan_days: 0,
            forecast_closer_days: 0,
            plan_closer_days: 0,
        });
        const verdict = page
            .getByRole("heading", { name: averageTitle, level: 3 })
            .locator("xpath=following-sibling::p[1]");
        await expect(verdict).toContainText(
            tr ? "(%100 daha az hata)" : "(100% less error)",
        );
        await expect(verdict).not.toContainText("NaN");
        expect(await accessibilityViolations(page)).toEqual([]);
    });
}

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";
    test(`the plan's hourly and daily margins are separate in ${language}`, async ({
        page,
    }) => {
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...hourlyComparison(),
            requested_days: 1,
            start_date: date,
            end_date: date,
            plan_comparison: singleDaySummary,
            days: [scoredDay],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.setViewportSize({ width: 320, height: 844 });
        await page.goto(`${comparison}&start=${date}&end=${date}`);
        await expect(
            page.getByText(
                tr
                    ? "Santral planı gerçekleşene ortalamada 0,61 MW daha yakındı."
                    : "The plant plan was 0.61 MW closer to actual on average.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Santral planı gerçekleşene 91,33 MWh daha yakındı."
                    : "The plant plan was 91.33 MWh closer to actual.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr ? "11 saat karşılaştırıldı" : "11 hours compared",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Üretim değerlerinin tümü geçici."
                    : "All production values are provisional.",
                { exact: true },
            ),
        ).toHaveCount(1);
        const table = page.locator(".comparison-hours");
        await expect(table.getByRole("columnheader")).toHaveText(
            tr
                ? ["Saat", "Gerçekleşen", "Pyracast", "Santral planı"]
                : ["Hour", "Actual", "Pyracast", "Plant plan"],
        );
        await expect(table.locator("tr > td:nth-child(3) strong")).toHaveCount(
            7,
        );
        await expect(table.locator("tr > td:nth-child(4) strong")).toHaveCount(
            4,
        );
        await expect(
            table.locator(".comparison-hour-difference .sr-only"),
        ).toHaveCount(22);
        await expect(
            page.getByText(
                /Daily error rate|Günlük hata oranı|Forecast compared with plan|With Pyracast/,
            ),
        ).toHaveCount(0);
        await expectDayWithoutRangeTotals(page, tr);
        await checkWidths(page);
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`range scores use the same complete-day counts in ${language}`, async ({
        page,
    }) => {
        const first = "2026-11-20";
        let hourlyOnly = false;
        await mockHourlyComparison(page, language, "admin", () => ({
            ...hourlyComparison(),
            start_date: first,
            end_date: date,
            requested_days: 14,
            plan_comparison: hourlyOnly
                ? {
                      ...summary,
                      forecast_hourly_mae_mwh: 7.5,
                      hourly_verdict: mockVerdict(7.5, 7.51),
                      daily_verdict: null,
                      compared_plan_days: 0,
                      forecast_closer_days: 0,
                      plan_closer_days: 0,
                      forecast_daily_mae_mwh: null,
                      plan_daily_mae_mwh: null,
                  }
                : summary,
            days: [
                ...Array.from({ length: 13 }, (_, index) => {
                    const day = new Date(Date.UTC(2026, 10, 20 + index))
                        .toISOString()
                        .slice(0, 10);
                    return {
                        ...scoredDay,
                        date: day,
                        hours: [],
                        error_mwh: -10,
                        plan_comparison: {
                            ...plan,
                            hours: [],
                            plan_error_mwh: 51.88,
                            forecast_hourly_mae_mwh: 4,
                            plan_hourly_mae_mwh: 7.71,
                            hourly_verdict: mockVerdict(4, 7.71),
                            daily_verdict: mockVerdict(-10, 51.88),
                        },
                    };
                }),
                scoredDay,
            ],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(`${comparison}&start=${first}&end=${date}`);
        await expect(
            page.getByText(
                tr
                    ? "Pyracast gerçekleşene ortalamada 2,37 MW daha yakındı (%32 daha az hata)."
                    : "Pyracast was 2.37 MW closer to actual on average (32% less error).",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Daha yakın olduğu tam gün: Pyracast 11, santral planı 3"
                    : "Closer on complete days: Pyracast 11 days, plant plan 3 days",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "14 günde 154 saat karşılaştırıldı"
                    : "154 hours on 14 days compared",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Pyracast gerçekleşene günde ortalama 15,70 MWh daha yakındı."
                    : "Pyracast was 15.70 MWh a day closer to actual on average.",
            ),
        ).toBeVisible();
        await expect(
            page.locator(".comparison-list tbody tr").first().locator("td"),
        ).toHaveText(
            tr
                ? ["Plan 0,61 farkla", "Plan 91,33 farkla"]
                : ["Plan by 0.61", "Plan by 91.33"],
        );
        await expect(
            page.locator(".comparison-list tbody tr").nth(1).locator("td"),
        ).toHaveText(
            tr
                ? ["Pyracast 3,71 farkla", "Pyracast 41,88 farkla"]
                : ["Pyracast by 3.71", "Pyracast by 41.88"],
        );
        await checkWidths(page);
        hourlyOnly = true;
        await page.reload();
        await expect(
            page.getByText(
                tr
                    ? "Pyracast gerçekleşene ortalamada 0,01 MW daha yakındı."
                    : "Pyracast was 0.01 MW closer to actual on average.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(
            page.getByRole("heading", {
                name: tr ? "Ortalama günlük hata" : "Average daily error",
            }),
        ).toHaveCount(0);
        await expect(
            page.getByText(
                tr ? /^Daha yakın olduğu tam gün/ : /^Closer on complete days/,
            ),
        ).toHaveCount(0);
    });

    test(`each measure names its own winner and ties leave no mark in ${language}`, async ({
        page,
    }) => {
        const tiedHour = {
            ...hours[0]!,
            measured_energy_mwh: 0.2,
            predicted_energy_mwh: 0.3,
            error_mwh: 0.1,
        };
        const tiedPlan = {
            ...plan,
            planned_energy_mwh: 0.1,
            plan_error_mwh: -0.1,
            forecast_hourly_mae_mwh: 0.1,
            plan_hourly_mae_mwh: 0.1,
            hourly_verdict: mockVerdict(0.1, 0.1),
            daily_verdict: mockVerdict(0.1, -0.1),
            matched_hours: 1,
            hours: [
                mockPlanHour(
                    plan.hours[0]!.start,
                    plan.hours[0]!.end,
                    0.2,
                    0.3,
                    0.1,
                    true,
                ),
            ],
        };
        let tie = false;
        const previous = "2026-12-02";
        await mockHourlyComparison(page, language, "viewer", (query) => {
            const range = query.get("start_date") === previous;
            const current = tie
                ? {
                      ...scoredDay,
                      measured_energy_mwh: 0.2,
                      predicted_energy_mwh: 0.3,
                      error_mwh: 0.1,
                      matched_intervals: 1,
                      interval_mae_mw: 0.1,
                      hours: [tiedHour],
                      plan_comparison: tiedPlan,
                  }
                : {
                      ...scoredDay,
                      predicted_energy_mwh: 167.75,
                      error_mwh: -1,
                      plan_comparison: {
                          ...plan,
                          daily_verdict: mockVerdict(-1, 10.94),
                      },
                  };
            return {
                ...hourlyComparison(),
                start_date: range ? previous : date,
                end_date: date,
                requested_days: range ? 2 : 1,
                plan_comparison: summary,
                days: range
                    ? [
                          {
                              ...scoredDay,
                              date: previous,
                              hours: [],
                              plan_comparison: null,
                          },
                          current,
                      ]
                    : [current],
            };
        });
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(`${comparison}&start=${date}&end=${date}`);
        await expect(
            page.getByText(
                tr
                    ? "Santral planı gerçekleşene ortalamada 0,61 MW daha yakındı."
                    : "The plant plan was 0.61 MW closer to actual on average.",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "Pyracast gerçekleşene 9,94 MWh daha yakındı."
                    : "Pyracast was 9.94 MWh closer to actual.",
            ),
        ).toBeVisible();
        tie = true;
        await page.reload();
        await expect(
            page.getByText(
                tr
                    ? "İkisi de aynı yakınlıktaydı."
                    : "Both were equally close.",
                { exact: true },
            ),
        ).toHaveCount(2);
        await expect(page.locator(".comparison-results strong")).toHaveCount(0);
        await page.goto(`${comparison}&start=${previous}&end=${date}`);
        await expect(
            page.locator(".comparison-list tbody tr").first().locator("td"),
        ).toHaveText(tr ? ["Eşit", "Eşit"] : ["Equal", "Equal"]);
    });

    test(`a complete plan has hourly values even without a forecast in ${language}`, async ({
        page,
    }) => {
        const first = "2026-12-02";
        const planOnly = {
            ...dayWithoutForecast,
            date: first,
            reason: "incomplete_or_invalid_day" as const,
            measured_energy_mwh: null,
            provisional_production: "none" as const,
            plan_comparison: {
                ...dayWithoutForecast.plan_comparison,
                planned_energy_mwh: null,
                plan_error_mwh: null,
                planned_hours: 1,
                hours: [
                    {
                        ...dayWithoutForecast.plan_comparison.hours[0]!,
                        start: `${first}T12:00:00+03:00`,
                        end: `${first}T13:00:00+03:00`,
                        actual_energy_mwh: null,
                        plan_error_mwh: null,
                        forecast_error_mwh: null,
                        closer: null,
                        provisional_production: false,
                    },
                ],
            },
        };
        await mockHourlyComparison(page, language, "viewer", (query) => ({
            ...hourlyComparison(),
            start_date: query.get("start_date") ?? date,
            end_date: date,
            plan_comparison: {
                ...summary,
                compared_hour_days: 0,
                compared_plan_days: 0,
            },
            days:
                query.get("start_date") === first
                    ? [planOnly, dayWithoutForecast]
                    : [dayWithoutForecast],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(comparison);
        const opened = page.locator(".comparison-day");
        await expect(
            page.getByText(
                tr ? "Karşılaştırılacak tahmin yok" : "No forecast to compare",
                { exact: true },
            ),
        ).toHaveCount(1);
        await expect(
            opened.getByRole("heading", {
                name: tr ? "Ortalama saatlik hata" : "Average hourly error",
            }),
        ).toHaveCount(0);
        const hourly = opened.locator(".comparison-hours");
        await expect(hourly.getByRole("columnheader").last()).toHaveText(
            tr ? "Santral planı" : "Plant plan",
        );
        await expect(
            hourly.locator("tbody tr").first().locator("td").nth(1),
        ).toContainText("—");
        await expect(
            hourly.locator("tbody tr").first().locator("td").last(),
        ).toContainText(tr ? "0,270" : "0.270");
        await expect(
            hourly
                .locator("tbody tr")
                .first()
                .locator(".comparison-hour-difference"),
        ).toHaveText(tr ? "Gerçekleşenden fark +0,270" : "From actual +0.270");
        await page.goto(`${comparison}&start=${first}&end=${date}`);
        await page
            .locator(".comparison-list tbody tr")
            .last()
            .getByRole("button")
            .click();
        await expect(hourly.locator("tbody tr")).toHaveCount(1);
        await expect(hourly.locator("tbody td").last()).toHaveText(
            tr ? "0,270" : "0.270",
        );
    });

    test(`the opened day leaves a shared reason in the range notice in ${language}`, async ({
        page,
    }) => {
        const first = "2026-12-02";
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...hourlyComparison(),
            start_date: first,
            end_date: date,
            requested_days: 2,
            plan_comparison: {
                ...summary,
                compared_hour_days: 0,
                compared_plan_days: 0,
            },
            days: [{ ...dayWithoutForecast, date: first }, dayWithoutForecast],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(`${comparison}&start=${first}&end=${date}`);
        const reason = tr
            ? "Karşılaştırılacak tahmin yok"
            : "No forecast to compare";
        await expect(page.locator(".comparison-results > .notice")).toHaveText(
            reason,
        );
        await expect(page.locator(".comparison-day")).not.toContainText(reason);
    });

    test(`a partly planned range shows the plan only on its own days in ${language}`, async ({
        page,
    }) => {
        const dates = ["2026-11-30", "2026-12-01", "2026-12-02", date];
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...hourlyComparison(),
            start_date: dates[0]!,
            end_date: date,
            requested_days: 4,
            plan_comparison: {
                ...summary,
                compared_hour_days: 2,
                compared_plan_days: 2,
            },
            days: dates.map((day, index) => ({
                ...scoredDay,
                date: day,
                hours: hours.map((hour) => ({
                    ...hour,
                    start: hour.start.replace(date, day),
                    end: hour.end.replace(date, day),
                })),
                plan_comparison:
                    index % 2
                        ? {
                              ...plan,
                              hours: plan.hours.map((hour) => ({
                                  ...hour,
                                  start: hour.start.replace(date, day),
                                  end: hour.end.replace(date, day),
                              })),
                          }
                        : null,
            })),
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(`${comparison}&start=${dates[0]}&end=${date}`);
        const hourly = page.locator(".comparison-hours");
        await expect(hourly.getByRole("columnheader")).toHaveCount(4);
        await page
            .locator(".comparison-list tbody tr")
            .nth(1)
            .getByRole("button")
            .click();
        await expect(hourly.getByRole("columnheader")).toHaveCount(3);
        await expect(
            hourly.locator("tbody tr").first().locator("td").first(),
        ).toHaveText(tr ? "0,000" : "0.000");
        await expect(
            hourly
                .locator("tbody tr")
                .first()
                .locator(".comparison-hour-difference"),
        ).toHaveText(tr ? "Gerçekleşenden fark +0,050" : "From actual +0.050");
    });

    test(`whole-day pairs have their own range score in ${language}`, async ({
        page,
    }) => {
        const first = "2026-12-02";
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...hourlyComparison(),
            start_date: first,
            end_date: date,
            requested_days: 2,
            plan_comparison: {
                ...summary,
                compared_hour_days: 0,
                compared_plan_days: 1,
                matched_hours: 0,
                forecast_hourly_mae_mwh: null,
                plan_hourly_mae_mwh: null,
            },
            days: [
                { ...scoredDay, date: first, hours: [], plan_comparison: null },
                {
                    ...scoredDay,
                    hours: [],
                    matched_intervals: 0,
                    interval_mae_mw: null,
                    plan_comparison: {
                        ...plan,
                        hours: [],
                        matched_hours: 0,
                        forecast_hourly_mae_mwh: null,
                        plan_hourly_mae_mwh: null,
                        hourly_verdict: null,
                    },
                },
            ],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(`${comparison}&start=${first}&end=${date}`);
        const scores = page.locator(
            ".comparison-results > .comparison-score-grid",
        );
        await expect(scores.getByRole("heading")).toHaveText([
            tr ? "Ortalama günlük hata" : "Average daily error",
        ]);
        await expect(scores.locator("dd")).toHaveText(
            tr
                ? ["34,07 MWh daha yakın", "49,77 MWh"]
                : ["34.07 MWh closer", "49.77 MWh"],
        );
    });

    test(`half a percent less hourly error displays as one percent in ${language}`, async ({
        page,
    }) => {
        const first = "2026-12-02";
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...hourlyComparison(),
            start_date: first,
            end_date: date,
            requested_days: 2,
            plan_comparison: {
                ...summary,
                forecast_hourly_mae_mwh: 57.71,
                plan_hourly_mae_mwh: 58,
                hourly_verdict: mockVerdict(57.71, 58),
            },
            days: [
                { ...scoredDay, date: first, hours: [], plan_comparison: null },
                scoredDay,
            ],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(`${comparison}&start=${first}&end=${date}`);
        await expect(
            page.getByText(tr ? "(%1 daha az hata)" : "(1% less error)"),
        ).toBeVisible();
    });

    test(`a single day with no plant plan names that day in ${language}`, async ({
        page,
    }) => {
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...hourlyComparison(),
            start_date: date,
            end_date: date,
            plan_comparison: { ...summary, availability: "missing_plan" },
            days: [{ ...scoredDay, plan_comparison: null }],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(comparison);
        await expect(
            page.getByText(
                tr
                    ? "Bu gün için santral planı (KGÜP) bulunamadı."
                    : "No plant plan (KGÜP) is available for this day.",
                { exact: true },
            ),
        ).toBeVisible();
    });

    for (const basis of ["unconfirmed", "after cutoff"] as const) {
        test(`the plant plan values remain visible with ${basis} in ${language}`, async ({
            page,
        }) => {
            await mockHourlyComparison(page, language, "viewer", () => ({
                ...hourlyComparison(),
                start_date: date,
                end_date: date,
                requested_days: 1,
                plan_comparison: summary,
                days: [
                    {
                        ...scoredDay,
                        plan_comparison: {
                            ...plan,
                            measurement_basis_matches: basis !== "unconfirmed",
                            forecast_slot_at: null,
                            plan_error_mwh:
                                basis === "unconfirmed" ? null : 10.94,
                            forecast_hourly_mae_mwh: null,
                            plan_hourly_mae_mwh: null,
                            hourly_verdict: null,
                            daily_verdict: null,
                            matched_hours: 0,
                        },
                    },
                ],
            }));
            await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
            await page.goto(`${comparison}&start=${date}&end=${date}`);
            await expect(
                page.locator(".comparison-totals tbody tr").last(),
            ).toContainText(tr ? "179,69" : "179.69");
            await expect(
                page.locator(".comparison-hours tbody td:nth-child(4)").first(),
            ).toContainText(tr ? "0,27" : "0.27");
            await expect(
                page.locator(
                    ".comparison-hours strong,.comparison-totals strong",
                ),
            ).toHaveCount(0);
            await expect(
                page.getByText(
                    tr
                        ? "Bu gün Pyracast planla karşılaştırılmadı."
                        : "Pyracast was not compared with the plan on this day.",
                ),
            ).toHaveCount(basis === "unconfirmed" ? 0 : 1);
        });
    }
}

test("day totals and the daily verdict follow a late night reading", async ({
    page,
}) => {
    const first = "2026-12-02";
    let lateReading = 0;
    const measuredHours = hours.map(({ start, end }) => {
        const midday = start === endpoint(12);
        return {
            start,
            end,
            measured_energy_mwh: midday ? 5 : 0,
            predicted_energy_mwh: midday ? 6 : 0,
            error_mwh: midday ? 1 : 0,
            provisional_production: true,
            scored: true,
        };
    });
    const planHours = measuredHours.map((hour) =>
        mockPlanHour(
            hour.start,
            hour.end,
            hour.measured_energy_mwh,
            hour.predicted_energy_mwh,
            hour.start === endpoint(12) ? 8 : 0,
            hour.provisional_production,
        ),
    );
    await mockHourlyComparison(page, "en", "viewer", () => ({
        ...hourlyComparison(),
        start_date: first,
        end_date: date,
        requested_days: 2,
        matched_days: 2,
        plan_comparison: {
            ...singleDaySummary,
            forecast_closer_days: 1,
            plan_closer_days: 0,
            forecast_hourly_mae_mwh: 0.09,
            plan_hourly_mae_mwh: 0.27,
            forecast_daily_mae_mwh: 1,
            plan_daily_mae_mwh: 3 - lateReading,
            hourly_verdict: mockVerdict(0.09, 0.27),
            daily_verdict: mockVerdict(1, 3 - lateReading),
        },
        days: [
            { ...scoredDay, date: first, hours: [], plan_comparison: null },
            {
                ...scoredDay,
                measured_energy_mwh: 5 + lateReading,
                predicted_energy_mwh: 6,
                error_mwh: 1 - lateReading,
                interval_mae_mw: 0.09,
                hours: measuredHours,
                plan_comparison: {
                    ...plan,
                    planned_energy_mwh: 8,
                    plan_error_mwh: 3 - lateReading,
                    forecast_hourly_mae_mwh: 0.09,
                    plan_hourly_mae_mwh: 0.27,
                    hourly_verdict: mockVerdict(0.09, 0.27),
                    daily_verdict: mockVerdict(
                        1 - lateReading,
                        3 - lateReading,
                    ),
                    hours: planHours,
                },
            },
        ],
    }));
    await page.clock.install({ time: new Date("2026-12-04T12:00:00Z") });
    await page.goto(`${comparison}&start=${first}&end=${date}`);

    const dayTotals = page.getByRole("table", { name: "Day total (MWh)" });
    const planDifference = dayTotals
        .getByRole("row")
        .filter({
            has: page.getByRole("rowheader", { name: "Plant plan (KGÜP)" }),
        })
        .getByRole("cell")
        .last();
    const daily = page.getByRole("table").filter({
        has: page.getByRole("columnheader", {
            name: "Closer · day total (MWh)",
        }),
    });
    await expect(planDifference).toHaveText("+3.00");
    await expect(
        daily.getByRole("cell", { name: "Pyracast by 2.00", exact: true }),
    ).toBeVisible();

    lateReading = 2;
    await page.clock.runFor(5_000);
    await page.evaluate(() =>
        document.dispatchEvent(
            new Event("visibilitychange", { bubbles: true }),
        ),
    );
    await expect(planDifference).toHaveText("+1.00");
    await expect(
        daily.getByRole("cell", { name: "Equal", exact: true }),
    ).toBeVisible();
});

for (const availability of [
    "missing_mapping",
    "missing_plan",
    "not_applicable",
] as const) {
    test(`comparison retains its forecast when plan availability is ${availability}`, async ({
        page,
    }) => {
        await mockHourlyComparison(page, "en", "viewer", () => ({
            ...hourlyComparison(),
            plan_comparison: {
                ...summary,
                availability,
                compared_hour_days: 0,
            },
        }));
        await page.goto(`${comparison}&start=2026-11-09&end=${methodDate}`);
        await expect(page.locator(".comparison-list thead")).toHaveText(
            /Average hourly error \(MW\).*Pyracast − actual \(MWh\)/s,
        );
        await expect(
            page.getByText(
                "No plant plan (KGÜP) is available for these dates.",
            ),
        ).toHaveCount(availability === "missing_plan" ? 1 : 0);
    });
}

function licensedCountedDay(
    day: string,
    { planAvailable = true }: { planAvailable?: boolean } = {},
) {
    const start = `${day}T10:00:00+03:00`;
    const end = `${day}T11:00:00+03:00`;
    const saleSlot = "2026-12-02T06:50:00Z";
    const planSlot = "2026-12-02T09:50:00Z";
    const lateSlot = "2026-12-02T14:50:00Z";
    return {
        ...scoredDay,
        date: day,
        forecast_slot_at: lateSlot,
        measured_energy_mwh: 100,
        predicted_energy_mwh: 101,
        error_mwh: 1,
        interval_mae_mw: 1,
        matched_intervals: 1,
        provisional_production: "none" as const,
        hours: [
            {
                start,
                end,
                measured_energy_mwh: 10,
                predicted_energy_mwh: 11,
                error_mwh: 1,
                provisional_production: false,
                scored: true,
            },
        ],
        counted_forecasts: {
            sale: {
                gate: "sale" as const,
                gate_at: "2026-12-02T09:30:00Z",
                availability_limit_at: "2026-12-02T09:25:00Z",
                forecast_slot_at: saleSlot,
                energy_mwh: 104,
                reason: null,
                hours: [{ start, end, energy_mwh: 14 }],
            },
            plan: planAvailable
                ? {
                      gate: "plan" as const,
                      gate_at: "2026-12-02T12:30:00Z",
                      availability_limit_at: "2026-12-02T12:25:00Z",
                      forecast_slot_at: planSlot,
                      energy_mwh: 105,
                      reason: null,
                      hours: [{ start, end, energy_mwh: 15 }],
                  }
                : {
                      gate: "plan" as const,
                      gate_at: "2026-12-02T12:30:00Z",
                      availability_limit_at: "2026-12-02T12:25:00Z",
                      forecast_slot_at: null,
                      energy_mwh: null,
                      reason: "forecast_not_available" as const,
                      hours: [],
                  },
        },
        plan_comparison: planAvailable
            ? {
                  ...plan,
                  forecast_slot_at: planSlot,
                  forecast_energy_mwh: 105,
                  forecast_error_mwh: 5,
                  planned_energy_mwh: 103,
                  plan_error_mwh: 3,
                  forecast_hourly_mae_mwh: 5,
                  plan_hourly_mae_mwh: 3,
                  hourly_verdict: mockVerdict(5, 3),
                  daily_verdict: mockVerdict(5, 3),
                  matched_hours: 1,
                  planned_hours: 1,
                  hours: [mockPlanHour(start, end, 10, 15, 13, false)],
              }
            : {
                  ...plan,
                  forecast_slot_at: null,
                  forecast_energy_mwh: null,
                  forecast_error_mwh: null,
                  planned_energy_mwh: 103,
                  plan_error_mwh: 3,
                  forecast_hourly_mae_mwh: null,
                  plan_hourly_mae_mwh: null,
                  hourly_verdict: null,
                  daily_verdict: null,
                  matched_hours: 0,
                  planned_hours: 1,
                  hours: [mockPlanHour(start, end, 10, null, 13, false)],
              },
    };
}

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";
    const firstPlan = tr ? "İlk plan (KGÜP)" : "First plan (KGÜP)";
    const saleGate = tr ? "GÖP tahmini · 12:30" : "Forecast at sale · 12:30";
    const planGate = tr
        ? "Plan bildirimi tahmini · 15:30"
        : "Forecast at plan submission · 15:30";
    const saleTime = tr
        ? "Kaynak tahmin: 2 Aralık 2026, 09:50"
        : "Source forecast: 2 Dec 2026, 09:50";
    const planTime = tr
        ? "Kaynak tahmin: 2 Aralık 2026, 12:50"
        : "Source forecast: 2 Dec 2026, 12:50";
    const planHeading = tr
        ? "Plan karşılaştırması · saatlik (MWh)"
        : "Plan comparison · hourly (MWh)";
    const hourlyHeading = tr
        ? "Saatlik karşılaştırma (MWh)"
        : "Hourly comparison (MWh)";
    const dayTotalTitle = tr ? "Gün toplamı (MWh)" : "Day total (MWh)";
    const mixedCaption = tr
        ? "Lisanslı günler 15:30 plan bildirimi tahminini, diğer günler günün seçili tahminini kullanır."
        : "Licensed days use the 15:30 plan-submission forecast; other days use the day's selected forecast.";

    test(`licensed counted gates keep plan head-to-head separate from ordinary accuracy in ${language}`, async ({
        page,
    }) => {
        const earlier = "2026-12-02";
        const licensed = licensedCountedDay(date);
        const nonLicensed = {
            ...partialRangeDay(earlier),
            counted_forecasts: null,
        };
        await page.setViewportSize({ width: 1280, height: 844 });
        await mockHourlyComparison(page, language, "admin", () => ({
            ...hourlyComparison(),
            start_date: earlier,
            end_date: date,
            requested_days: 2,
            matched_days: 2,
            matched_intervals: 12,
            interval_mae_mw: 0.75,
            daily_mae_mwh: 4.53,
            plan_comparison: {
                ...summary,
                compared_hour_days: 2,
                compared_plan_days: 2,
                forecast_closer_days: 0,
                plan_closer_days: 2,
                equal_days: 0,
                matched_hours: 12,
                forecast_hourly_mae_mwh: 1.09,
                plan_hourly_mae_mwh: 0.58,
                forecast_hourly_error_sum_mwh: 13.05,
                plan_hourly_error_sum_mwh: 7,
                forecast_daily_mae_mwh: 6.53,
                plan_daily_mae_mwh: 3.5,
                hourly_verdict: mockVerdict(1.09, 0.58),
                hourly_total_verdict: mockVerdict(13.05, 7),
                daily_verdict: mockVerdict(6.53, 3.5),
            },
            days: [nonLicensed, licensed],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(`${comparison}&start=${earlier}&end=${date}`);

        await expect(
            page.getByText(mixedCaption, { exact: true }),
        ).toBeVisible();

        const day = page.locator("section.comparison-day");
        const dayTotals = day.getByRole("table", { name: dayTotalTitle });
        const ordinaryRow = dayTotals.getByRole("row").filter({
            has: page.getByRole("rowheader", {
                name: "Pyracast",
                exact: true,
            }),
        });
        const saleRow = dayTotals.getByRole("row").filter({
            has: page.getByRole("rowheader", { name: saleGate }),
        });
        const planGateRow = dayTotals.getByRole("row").filter({
            has: page.getByRole("rowheader", { name: planGate }),
        });
        const firstPlanRow = dayTotals.getByRole("row").filter({
            has: page.getByRole("rowheader", {
                name: firstPlan,
                exact: true,
            }),
        });

        await expect(ordinaryRow.locator("td")).toHaveText(
            tr ? ["101,00", "+1,00"] : ["101.00", "+1.00"],
        );
        await expect(ordinaryRow.locator("strong")).toHaveCount(0);
        await expect(saleRow.getByRole("rowheader")).toContainText(saleTime);
        await expect(saleRow.locator("td")).toHaveText(
            tr ? ["104,00", ""] : ["104.00", ""],
        );
        await expect(planGateRow.getByRole("rowheader")).toContainText(
            planTime,
        );
        await expect(planGateRow.locator("td")).toHaveText(
            tr ? ["105,00", "+5,00"] : ["105.00", "+5.00"],
        );
        await expect(planGateRow.locator("strong")).toHaveCount(0);
        await expect(firstPlanRow.locator("td").first()).toHaveText(
            tr ? "103,00" : "103.00",
        );
        await expect(firstPlanRow.locator("strong")).toHaveText(
            tr ? "+3,00 daha yakın" : "+3.00 closer",
        );
        await expect(dayTotals.locator("strong")).toHaveCount(1);
        if (tr) await expect(day).not.toContainText("Satış");

        const planSection = day.locator("section.comparison-plan-hours");
        await expect(
            planSection.getByRole("heading", { name: planHeading }),
        ).toBeVisible();
        const planTable = planSection.getByRole("table");
        await expect(planTable.getByRole("columnheader")).toHaveText([
            tr ? "Saat" : "Hour",
            tr ? "Gerçekleşen" : "Actual",
            planGate,
            firstPlan,
        ]);
        const planCells = planTable.locator("tbody tr").first().locator("td");
        await expect(planCells.nth(0)).toHaveText(tr ? "10,000" : "10.000");
        await expect(planCells.nth(1)).toContainText(tr ? "15,000" : "15.000");
        await expect(planCells.nth(1)).toContainText(tr ? "+5,000" : "+5.000");
        await expect(planCells.nth(1).locator("strong")).toHaveCount(0);
        await expect(planCells.nth(2).locator("strong")).toContainText(
            tr ? "13,000" : "13.000",
        );

        const ordinarySection = day.locator("details");
        await expect(ordinarySection.locator("summary")).toHaveText(
            hourlyHeading,
        );
        const ordinaryTable = ordinarySection.getByRole("table");
        await expect(ordinaryTable.getByRole("columnheader")).toHaveText([
            tr ? "Saat" : "Hour",
            tr ? "Gerçekleşen" : "Actual",
            "Pyracast",
        ]);
        await expect(ordinaryTable.locator("strong")).toHaveCount(0);
        await expect(
            ordinaryTable.locator("tbody tr").first().locator("td").nth(1),
        ).toContainText(tr ? "11,000" : "11.000");

        const planBeforeOrdinary = await day.evaluate((root) => {
            const planEl = root.querySelector("section.comparison-plan-hours");
            const ordEl = root.querySelector("details");
            return (
                !!planEl &&
                !!ordEl &&
                Boolean(
                    planEl.compareDocumentPosition(ordEl) &
                    Node.DOCUMENT_POSITION_FOLLOWING,
                )
            );
        });
        expect(planBeforeOrdinary).toBe(true);

        await checkWidths(page);
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`licensed day with unavailable plan gate leaves head-to-head unmarked in ${language}`, async ({
        page,
    }) => {
        const unavailableDay = licensedCountedDay(date, {
            planAvailable: false,
        });
        await page.setViewportSize({ width: 1280, height: 844 });
        await mockHourlyComparison(page, language, "admin", () => ({
            ...hourlyComparison(),
            start_date: date,
            end_date: date,
            requested_days: 1,
            matched_days: 1,
            matched_intervals: 1,
            interval_mae_mw: 1,
            daily_mae_mwh: 1,
            plan_comparison: {
                ...singleDaySummary,
                compared_hour_days: 0,
                compared_plan_days: 0,
                forecast_closer_days: 0,
                plan_closer_days: 0,
                matched_hours: 0,
                forecast_hourly_mae_mwh: null,
                plan_hourly_mae_mwh: null,
                forecast_hourly_error_sum_mwh: null,
                plan_hourly_error_sum_mwh: null,
                forecast_daily_mae_mwh: null,
                plan_daily_mae_mwh: null,
                hourly_verdict: null,
                hourly_total_verdict: null,
                daily_verdict: null,
            },
            days: [unavailableDay],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(`${comparison}&start=${date}&end=${date}`);

        const day = page.locator("section.comparison-day");
        await expect(
            day.getByText(
                tr
                    ? "Bu gün Pyracast planla karşılaştırılmadı."
                    : "Pyracast was not compared with the plan on this day.",
            ),
        ).toBeVisible();
        const dayTotals = day.getByRole("table", { name: dayTotalTitle });
        const planGateRow = dayTotals.getByRole("row").filter({
            has: page.getByRole("rowheader", { name: planGate }),
        });
        await expect(planGateRow.getByRole("rowheader")).toContainText(
            tr ? "Tahmin yok" : "Forecast unavailable",
        );
        await expect(planGateRow.locator("td")).toHaveText(["—", "—"]);
        await expect(dayTotals.locator("strong")).toHaveCount(0);

        const planTable = day
            .locator("section.comparison-plan-hours")
            .getByRole("table");
        await expect(
            planTable.locator("tbody tr").first().locator("td").nth(1),
        ).toContainText("—");
        await expect(planTable.locator("strong")).toHaveCount(0);

        await checkWidths(page);
        expect(await accessibilityViolations(page)).toEqual([]);
    });

    test(`all-licensed range labels paired totals by the 15:30 gate and keeps 15-minute accuracy separate in ${language}`, async ({
        page,
    }) => {
        const earlier = "2026-12-02";
        const quarterStart = `${date}T10:00:00+03:00`;
        const quarterEnd = `${date}T10:15:00+03:00`;
        const dayOne = licensedCountedDay(earlier);
        const dayTwo = {
            ...licensedCountedDay(date),
            comparison_interval_minutes: 15 as const,
            hours: [
                {
                    start: quarterStart,
                    end: quarterEnd,
                    measured_energy_mwh: 2.5,
                    predicted_energy_mwh: 2.75,
                    error_mwh: 0.25,
                    provisional_production: false,
                    scored: true,
                },
            ],
        };
        await page.setViewportSize({ width: 1280, height: 844 });
        await mockHourlyComparison(page, language, "admin", () => ({
            ...hourlyComparison(),
            start_date: earlier,
            end_date: date,
            requested_days: 2,
            matched_days: 2,
            matched_intervals: 2,
            comparison_interval_minutes: 15,
            interval_mae_mw: 1,
            daily_mae_mwh: 1,
            plan_comparison: {
                ...summary,
                compared_hour_days: 2,
                compared_plan_days: 2,
                forecast_closer_days: 0,
                plan_closer_days: 2,
                equal_days: 0,
                matched_hours: 2,
                forecast_hourly_mae_mwh: 5,
                plan_hourly_mae_mwh: 3,
                forecast_hourly_error_sum_mwh: 10,
                plan_hourly_error_sum_mwh: 6,
                forecast_daily_mae_mwh: 5,
                plan_daily_mae_mwh: 3,
                hourly_verdict: mockVerdict(5, 3),
                hourly_total_verdict: mockVerdict(10, 6),
                daily_verdict: mockVerdict(5, 3),
            },
            days: [dayOne, dayTwo],
        }));
        await page.clock.setFixedTime(new Date("2026-12-04T12:00:00Z"));
        await page.goto(`${comparison}&start=${earlier}&end=${date}`);

        await expect(page.getByText(mixedCaption, { exact: true })).toHaveCount(
            0,
        );
        const rangeTable = page.getByRole("table", {
            name: tr ? "Saatlik hata" : "Hourly error",
            exact: true,
        });
        await expect(rangeTable.getByRole("rowheader")).toHaveText([
            planGate,
            firstPlan,
        ]);

        const day = page.locator("section.comparison-day");
        await expect(
            day
                .locator("section.comparison-plan-hours")
                .getByRole("heading", { name: planHeading }),
        ).toBeVisible();
        await expect(day.locator("details summary")).toHaveText(
            tr
                ? "15 dakikalık karşılaştırma (MWh)"
                : "15-minute comparison (MWh)",
        );

        await checkWidths(page, rangeTable);
        expect(await accessibilityViolations(page)).toEqual([]);
    });
}

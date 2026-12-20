import {
    hourlyComparison,
    methodDate,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { withFont } from "./support/font";
import { expect, test } from "./support/test";
import type { Locator } from "@playwright/test";

test.use({ hasTouch: true });

const comparison = `${plantPath}/production/?view=comparison`;
const labels = {
    en: {
        hourly: "Average hourly error",
        day: "Day total (MWh)",
        hours: "Hourly comparison (MWh)",
        daily: "Daily comparison",
        back: "Back to days",
        waiting: "Production values not in yet",
        export: "Download Excel",
        missing: "Days not compared (1)",
        previous: "Previous day",
        next: "Next day",
        provisional: "Provisional",
        partial: "Includes provisional production values.",
    },
    tr: {
        hourly: "Ortalama saatlik hata",
        day: "Gün toplamı (MWh)",
        hours: "Saatlik karşılaştırma (MWh)",
        daily: "Günlük karşılaştırma",
        back: "Günlere dön",
        waiting: "Üretim değerleri henüz gelmedi",
        export: "Excel indir",
        missing: "Karşılaştırılamayan günler (1)",
        previous: "Önceki gün",
        next: "Sonraki gün",
        provisional: "Geçici",
        partial: "Geçici üretim değerleri içerir.",
    },
} as const;

for (const language of ["en", "tr"] as const) {
    const copy = labels[language];
    test(`shows the two daily measures with the hourly values in ${language}`, async ({
        page,
    }) => {
        await mockHourlyComparison(page, language, "viewer", () => {
            const data = hourlyComparison();
            return {
                ...data,
                start_date: methodDate,
                end_date: methodDate,
                days: [data.days.at(-1)!],
            };
        });
        await page.goto(`${comparison}&start=${methodDate}&end=${methodDate}`);
        await expect(
            page.getByRole("heading", { name: copy.hourly, exact: true }),
        ).toBeVisible();
        await expect(
            page.getByRole("heading", { name: copy.day, exact: true }),
        ).toBeVisible();
        await expect(page.getByText(copy.hours, { exact: true })).toBeVisible();
        await expect(page.getByText(copy.partial, { exact: true })).toHaveCount(
            1,
        );
        await expect(page.locator(".comparison-day-heading")).not.toContainText(
            copy.provisional,
        );
    });

    test(`opens a loaded day and returns to its row in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 320, height: 740 });
        const requests = await mockHourlyComparison(
            page,
            language,
            "admin",
            () => {
                const data = hourlyComparison();
                const oldest = data.days[0]!;
                return {
                    ...data,
                    matched_days: 2,
                    days: [
                        {
                            ...oldest,
                            status: "missing",
                            reason: "forecast_not_available",
                            predicted_energy_mwh: null,
                            error_mwh: null,
                        },
                        ...data.days.slice(1),
                    ],
                };
            },
        );
        await page.goto(`${comparison}&start=2026-11-09&end=${methodDate}`);
        await expect(
            page.getByRole("heading", { name: copy.daily, exact: true }),
        ).toBeVisible();
        const button = page
            .getByRole("row")
            .filter({ hasText: language === "tr" ? "10 Kas" : "10 Nov" })
            .getByRole("button");
        const count = requests.length;
        await button.click();
        await expect(page).toHaveURL(/day=2026-11-10/);
        await expect(button).toHaveAttribute("aria-current", "true");
        await page.getByRole("button", { name: copy.back }).click();
        await expect(button).toBeFocused();
        expect(requests).toHaveLength(count);
        const previous = page.getByRole("button", { name: copy.previous });
        const next = page.getByRole("button", { name: copy.next });
        const back = page.getByRole("button", { name: copy.back });
        const heading = page.locator(".comparison-day-heading h3");
        const rows = page.locator(".comparison-list-table tbody button");
        const excel = page.getByRole("button", { name: copy.export });
        const provisional = rows
            .first()
            .getByText(copy.provisional, { exact: true });
        const history = await page.evaluate(() => window.history.length);
        for (const width of [320, 390]) {
            await page.setViewportSize({ width, height: 740 });
            for (const font of [null, "Arial, Liberation Sans, sans-serif"]) {
                await withFont(page, font, async () => {
                    expect(
                        await page.evaluate(
                            () => document.documentElement.scrollWidth,
                        ),
                    ).toBe(width);
                    for (const table of await page
                        .locator(".table-scroll")
                        .all()) {
                        expect(
                            await table.evaluate(
                                (element) =>
                                    element.scrollWidth - element.clientWidth,
                            ),
                        ).toBe(0);
                    }
                    expect(
                        await provisional.evaluate((element) => {
                            const style = getComputedStyle(element);
                            const line = parseFloat(style.lineHeight);
                            return Math.abs(
                                element.getBoundingClientRect().height - line,
                            );
                        }),
                    ).toBeLessThan(1);
                    const controls = [
                        excel,
                        page.getByText(copy.missing, { exact: true }),
                        ...(await rows.all()),
                        previous,
                        next,
                        back,
                        page.getByText(copy.hours, { exact: true }),
                    ];
                    await page.locator(".comparison-time select").focus();
                    let last: { x: number; y: number } | undefined;
                    for (const control of controls) {
                        await page.keyboard.press("Tab");
                        await expect(control).toBeFocused();
                        expect(
                            await control.evaluate((element) =>
                                element.matches(":focus-visible"),
                            ),
                        ).toBe(true);
                        if (
                            await control.evaluate((element) =>
                                element.matches(".comparison-date-button"),
                            )
                        ) {
                            await expect(control).toHaveCSS(
                                "outline-width",
                                "0px",
                            );
                            expect(
                                await control.evaluate(
                                    (element) =>
                                        getComputedStyle(element, "::after")
                                            .outlineWidth,
                                ),
                            ).toBe("2px");
                        }
                        const box = await control.evaluate((element) => {
                            const { x, y } = element.getBoundingClientRect();
                            return {
                                x: x + window.scrollX,
                                y: y + window.scrollY,
                            };
                        });
                        if (last)
                            expect(
                                box.y > last.y - 8 &&
                                    (box.y > last.y + 8 || box.x > last.x),
                            ).toBe(true);
                        last = box;
                    }
                    await rows.first().tap();
                    await expect(page).toHaveURL(/day=2026-11-11/);
                    await expect(heading).toBeFocused();
                    await expect(
                        page
                            .locator(".comparison-day-heading")
                            .getByText(copy.provisional, { exact: true }),
                    ).toBeVisible();
                    await previous.click();
                    await expect(page).toHaveURL(/day=2026-11-10/);
                    await expect(previous).toBeFocused();
                    await expect(button).toHaveAttribute(
                        "aria-current",
                        "true",
                    );
                    expect(
                        await page.evaluate(() => window.history.length),
                    ).toBe(history);
                    expect(requests).toHaveLength(count);
                });
            }
        }
        await page.setViewportSize({ width: 1280, height: 844 });
        await expect(back).toBeHidden();
    });

    test(`a row tap and an arrow bring the day into view in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 740 });
        await mockHourlyComparison(page, language, "viewer");
        await page.goto(`${comparison}&start=2026-11-09&end=${methodDate}`);
        const heading = page.locator(".comparison-day-heading h3");
        const rows = page.locator(".comparison-list-table tbody button");
        await rows.nth(1).tap();
        await expect(page).toHaveURL(/day=2026-11-10/);
        await expect(heading).toBeFocused();
        await expectDayInView(heading);
        await page.getByRole("button", { name: copy.previous }).click();
        await expect(page).toHaveURL(/day=2026-11-09/);
        await expect(heading).toBeFocused();
        await expectDayInView(heading);
    });

    test(`a row tap shows the whole short pending day in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 740 });
        await mockHourlyComparison(page, language, "viewer", () => {
            const data = hourlyComparison();
            return {
                ...data,
                matched_days: 2,
                matched_hours: 3,
                days: [
                    ...data.days.slice(0, -1),
                    pendingProductionDay(data.days.at(-1)!),
                ],
            };
        });
        await page.goto(`${comparison}&start=2026-11-09&end=${methodDate}`);
        await page.locator(".comparison-list-table tbody button").first().tap();
        await expect(page).toHaveURL(new RegExp(`day=${methodDate}`));
        const day = page.locator(".comparison-day");
        await expect(
            day.getByText(copy.waiting, { exact: true }),
        ).toBeVisible();
        await expectDayInView(day.locator(".comparison-day-heading h3"));
        const { height, bottom, viewportHeight } = await day.evaluate(
            (element) => {
                const { height, bottom } = element.getBoundingClientRect();
                return { height, bottom, viewportHeight: window.innerHeight };
            },
        );
        expect(height).toBeLessThan(viewportHeight);
        expect(bottom).toBeLessThanOrEqual(viewportHeight);
    });

    test(`shows one notice when production is pending in ${language}`, async ({
        page,
    }) => {
        await mockHourlyComparison(page, language, "viewer", () => {
            const data = hourlyComparison();
            const current = data.days.at(-1)!;
            return {
                ...data,
                start_date: methodDate,
                end_date: methodDate,
                matched_days: 0,
                matched_intervals: 0,
                interval_mae_mw: null,
                daily_mae_mwh: null,
                days: [pendingProductionDay(current)],
            };
        });
        await page.goto(comparison);
        await expect(page.getByText(copy.waiting, { exact: true })).toHaveCount(
            1,
        );
        await expect(
            page.getByRole("heading", { name: copy.day, exact: true }),
        ).toHaveCount(0);
        const dates = page.locator(".comparison-result-bar");
        await expect(dates).toHaveAttribute("role", "status");
        await expect(dates).toHaveText(
            language === "tr" ? "11 Kasım 2026" : "11 Nov 2026",
        );
        expect((await dates.boundingBox())!.width).toBeGreaterThan(1);
    });
    test(`pending production rows keep their reason when opened in ${language}`, async ({
        page,
    }) => {
        const start = "2026-11-09";
        let allWaiting = false;
        await mockHourlyComparison(page, language, "viewer", () => {
            const data = hourlyComparison();
            const hour = data.days.at(-1)!.hours[0]!;
            return {
                ...data,
                matched_days: allWaiting ? 0 : 1,
                plan_comparison: {
                    availability: "available",
                    mode: "automatic",
                },
                days: data.days.map((day, index) =>
                    index === 1 && !allWaiting
                        ? day
                        : {
                              ...day,
                              status: "missing",
                              matched_intervals: 0,
                              interval_mae_mw: null,
                              provisional_production: "none",
                              measured_energy_mwh: null,
                              error_mwh: null,
                              hours: [],
                              plan_comparison:
                                  index === 2
                                      ? {
                                            measurement_basis_matches: true,
                                            forecast_slot_at: null,
                                            planned_energy_mwh: 8,
                                            matched_hours: 0,
                                            hours: [
                                                {
                                                    start: hour.start,
                                                    end: hour.end,
                                                    planned_energy_mwh: 2,
                                                    forecast_energy_mwh: null,
                                                    actual_energy_mwh: null,
                                                },
                                            ],
                                        }
                                      : null,
                              reason:
                                  index === 2 || allWaiting
                                      ? "production_not_in_yet"
                                      : "incomplete_or_invalid_day",
                          },
                ),
            };
        });
        await page.setViewportSize({ width: 320, height: 844 });
        await page.goto(`${comparison}&start=${start}&end=${methodDate}`);
        const waiting = page.locator(".comparison-list-table tbody tr").first();
        await expect(waiting.locator("td")).toHaveText(copy.waiting);
        await expect(waiting.locator("td")).toHaveAttribute("colspan", "2");
        await waiting.getByRole("button").click();
        await expect(page.locator(".comparison-day")).toContainText(
            copy.waiting,
        );
        await expect(
            page.locator(".comparison-day .comparison-score"),
        ).toHaveCount(0);
        await expect(page.locator(".comparison-day > p")).toHaveText([
            copy.waiting,
        ]);
        await page
            .getByText(
                language === "tr"
                    ? /^Karşılaştırılamayan günler/
                    : /^Days not compared/,
            )
            .click();
        await expect(
            page.getByText(
                language === "tr"
                    ? /^Üretim değerleri eksik veya kullanılamıyor:/
                    : /^Production values are missing or not usable:/,
            ),
        ).toBeVisible();
        for (const font of ["", "Arial, Liberation Sans, sans-serif"]) {
            await withFont(page, font || null, async () => {
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBe(320);
                for (const region of await page
                    .locator(".comparison-results .table-scroll")
                    .all()) {
                    expect(
                        await region.evaluate(
                            (element) =>
                                element.scrollWidth - element.clientWidth,
                        ),
                    ).toBe(0);
                }
            });
        }
        allWaiting = true;
        await page.reload();
        await expect(page.getByText(copy.waiting, { exact: true })).toHaveCount(
            1,
        );
        await expect(
            page.locator(".comparison-list-table,.comparison-day"),
        ).toHaveCount(0);
    });

    test(`range dates remain an announcement after applying custom dates in ${language}`, async ({
        page,
    }) => {
        await mockHourlyComparison(page, language, "viewer");
        await page.goto(`${comparison}&start=2026-11-05&end=${methodDate}`);
        const dates = page.locator(".comparison-result-bar");
        await expect(dates).toHaveAttribute("role", "status");
        expect((await dates.boundingBox())!.width).toBeGreaterThan(1);
        await page.goto(`${comparison}&start=2026-11-09&end=${methodDate}`);
        await expect(dates).toHaveAttribute("role", "status");
        await expect(dates).toHaveText(
            language === "tr"
                ? "9 Kasım 2026 – 11 Kasım 2026"
                : "9 Nov 2026 – 11 Nov 2026",
        );
        expect((await dates.boundingBox())!.width).toBe(1);
    });

    test(`a refreshed range clamps an old page to the remaining days in ${language}`, async ({
        page,
    }) => {
        const first = "2026-10-12";
        let firstDayMissing = false;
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
                requested_days: 31,
                days: firstDayMissing
                    ? [
                          {
                              ...days[0]!,
                              status: "missing",
                              measured_energy_mwh: null,
                              predicted_energy_mwh: null,
                              reason: "incomplete_or_invalid_day",
                              matched_intervals: 0,
                              hours: [],
                          },
                          ...days.slice(1),
                      ]
                    : days,
            };
        });
        await page.clock.install({ time: new Date("2026-11-12T12:00:00Z") });
        await page.goto(`${comparison}&start=${first}&end=${methodDate}`);
        const list = page.locator(".comparison-list-table tbody tr");
        await page
            .getByRole("button", {
                name: language === "tr" ? "Sonraki sayfa" : "Next page",
            })
            .click();
        await expect(list).toHaveCount(1);
        firstDayMissing = true;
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
}

function pendingProductionDay(
    day: ReturnType<typeof hourlyComparison>["days"][number],
): ReturnType<typeof hourlyComparison>["days"][number] {
    return {
        ...day,
        status: "missing",
        matched_intervals: 0,
        interval_mae_mw: null,
        provisional_production: "none",
        reason: "production_not_in_yet",
        measured_energy_mwh: null,
        error_mwh: null,
        hours: [],
    };
}

async function expectDayInView(heading: Locator) {
    await expect
        .poll(() =>
            heading.evaluate((element) => {
                const { innerHeight, scrollY } = window;
                const { top } = element.getBoundingClientRect();
                const bottom = element
                    .closest(".comparison-day")
                    ?.getBoundingClientRect().bottom;
                const atPageEnd =
                    Math.ceil(scrollY + innerHeight) >=
                    document.documentElement.scrollHeight;
                return (
                    top >= 0 &&
                    (top <= innerHeight * 0.1 ||
                        (atPageEnd &&
                            bottom !== undefined &&
                            bottom <= innerHeight))
                );
            }),
        )
        .toBe(true);
}

const planDayCounts = {
    en: {
        partial: "2 of 3 days compared",
        one: "1 day compared",
        all: "3 days compared",
    },
    tr: {
        partial: "3 günün 2 günü karşılaştırıldı",
        one: "1 gün karşılaştırıldı",
        all: "3 gün karşılaştırıldı",
    },
} as const;

function planDays(planned: readonly string[], compared: number) {
    const data = hourlyComparison();
    const extra = ["2026-11-07", "2026-11-08"].map((date) => ({
        ...data.days[0]!,
        date,
        plan_comparison: null,
    }));
    const days = [...extra, ...data.days].map((day) => ({
        ...day,
        plan_comparison: planned.includes(day.date ?? "")
            ? {
                  measurement_basis_matches: true,
                  forecast_slot_at: null,
                  planned_energy_mwh: 8,
                  matched_hours: 0,
                  hours: [],
              }
            : null,
    }));
    return {
        ...data,
        start_date: days[0]!.date,
        requested_days: days.length,
        days,
        plan_comparison: {
            mode: "automatic",
            source: "first_kgup",
            availability: "available",
            compared_hour_days: 2,
            compared_plan_days: compared,
            forecast_closer_days: 1,
            plan_closer_days: 1,
            equal_days: 0,
            matched_hours: 12,
            forecast_hourly_mae_mwh: 3.5,
            plan_hourly_mae_mwh: 4,
            forecast_daily_mae_mwh: 5,
            plan_daily_mae_mwh: 6,
            hourly_verdict: {
                closer: "forecast",
                margin_mwh: 0.5,
                error_reduction_percent: 13,
            },
            hourly_total_verdict: null,
            daily_verdict: {
                closer: "forecast",
                margin_mwh: 1,
                error_reduction_percent: 17,
            },
        },
    } as unknown as ReturnType<typeof hourlyComparison>;
}

for (const language of ["en", "tr"] as const) {
    test(`the daily score says how many of the plan days were compared in ${language}`, async ({
        page,
    }) => {
        const counts = planDayCounts[language];
        const cases = [
            [["2026-11-09", "2026-11-10", "2026-11-11"], 2, counts.partial],
            [["2026-11-11"], 1, counts.one],
            [["2026-11-09", "2026-11-10", "2026-11-11"], 3, counts.all],
            [["2026-11-08", "2026-11-10", "2026-11-11"], 2, counts.partial],
        ] as const;
        let current: (typeof cases)[number] = cases[0];
        await mockHourlyComparison(page, language, "viewer", () =>
            planDays(current[0], current[1]),
        );
        for (const scenario of cases) {
            current = scenario;
            await page.goto(`${comparison}&start=2026-11-07&end=${methodDate}`);
            await expect(
                page.getByText(scenario[2], { exact: true }),
            ).toBeVisible();
            await expect(
                page.getByText(
                    language === "tr"
                        ? "Seçilen 5 günün 2 gününde 12 saat karşılaştırıldı"
                        : "12 hours on 2 of 5 days compared",
                    { exact: true },
                ),
            ).toBeVisible();
        }
    });
}

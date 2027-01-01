import { accessibilityViolations } from "./support/accessibility";
import { errorBody } from "./support/errors";
import {
    comparisonHour,
    hourlyComparison,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { expect, test } from "./support/test";

const address = `${plantPath}/production/?view=comparison&start=2026-11-09&end=2026-11-11`;
const labels = {
    en: {
        hourly: "Hours (MWh)",
        days: "Error / output",
        missing: "No value.",
        excel: "Download Excel",
        provisional: "Provisional",
        difference: "Difference",
        smallNumbers:
            "Small numbers show output − forecast and output − KGÜP. Bold marks the closer value.",
        outage: "Outage",
        lowerError: "lower error",
        first: "11 Nov 2026",
        second: "10 Nov 2026",
        back: "Back to days",
        previous: "Previous day",
    },
    tr: {
        hourly: "Saatler (MWh)",
        days: "Hata / üretim",
        missing: "Değer yok.",
        excel: "Excel indir",
        provisional: "Geçici",
        difference: "Fark",
        smallNumbers:
            "Küçük sayılar üretim − tahmin ve üretim − KGÜP farklarıdır. Kalın değer üretime daha yakındır.",
        outage: "Kesinti",
        lowerError: "daha az hata",
        first: "11 Kasım 2026",
        second: "10 Kasım 2026",
        back: "Günlere dön",
        previous: "Önceki gün",
    },
};

test("a wide hourly table with a missing value scrolls within the phone viewport", async ({
    page,
}) => {
    await page.setViewportSize({ width: 320, height: 844 });
    const data = hourlyComparison();
    const latest = data.days.at(-1)!;
    const wideValue = 123456789012.01;
    await mockHourlyComparison(page, "tr", "viewer", () => ({
        ...data,
        days: [
            ...data.days.slice(0, -1),
            {
                ...latest,
                hours: latest.hours.map((hour) => ({
                    ...hour,
                    forecast_energy_mwh: wideValue,
                    actual_energy_mwh:
                        hour.actual_energy_mwh == null ? null : wideValue,
                    forecast_error_mwh:
                        hour.forecast_error_mwh == null ? null : wideValue,
                })),
            },
        ],
    }));
    await page.goto(`${address}&day=2026-11-11`);
    const region = page.getByRole("region", {
        name: labels.tr.hourly,
        exact: true,
    });
    await expect(
        region.locator("tbody tr").first().locator("td").first(),
    ).toContainText(labels.tr.missing);
    expect(
        await region.evaluate(
            ({ scrollWidth, clientWidth }) => scrollWidth - clientWidth,
        ),
    ).toBeGreaterThan(0);
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(320);
});

for (const language of ["en", "tr"] as const) {
    for (const role of ["admin", "viewer"] as const) {
        test(`daylight hours render in an open section with flat difference column for ${role} in ${language}`, async ({
            page,
        }) => {
            const words = labels[language];
            await page.setViewportSize({ width: 1280, height: 844 });
            const requests = await mockHourlyComparison(page, language, role);
            await page.goto(address);
            await expect(page.locator(".comparison-day details")).toHaveCount(
                0,
            );
            const section = page.locator(".comparison-hours-section");
            await expect(
                section.getByRole("heading", {
                    name: words.hourly,
                    exact: true,
                }),
            ).toBeVisible();
            const table = page.locator(".comparison-hours");
            await expect(table.locator("tbody tr")).toHaveCount(10);
            await expect(table.getByRole("columnheader")).toHaveText(
                language === "tr"
                    ? ["Saat", "Üretim", "Tahmin", "Fark"]
                    : ["Hour", "Output", "Forecast", "Difference"],
            );
            await expect(table.locator("caption")).toHaveText(words.first);
            await expect(
                table.locator("tbody tr").first().locator("td").first(),
            ).toContainText(words.missing);
            await expect(
                table.locator("tbody tr").first().locator("td").last(),
            ).toContainText(words.missing);
            await expect(
                page.getByText(
                    /means no value|değer olmadığını gösterir|Includes provisional|Geçici üretim değerleri/,
                ),
            ).toHaveCount(0);

            const before = requests.length;
            const earlier = page.getByRole("button", {
                name: language === "tr" ? "10 Kas" : "10 Nov",
                exact: true,
            });
            await earlier.focus();
            await page.keyboard.press("Enter");
            await expect(
                page.locator(".comparison-day-heading h3"),
            ).toBeFocused();
            await expect(table.locator("caption")).toHaveText(words.second);
            await expect(table.locator("tbody tr")).toHaveCount(3);
            expect(requests).toHaveLength(before);
            await expect(earlier).toHaveAttribute("aria-current", "true");
            await expect(
                page.locator(".comparison-day .archive-date-nav"),
            ).toHaveCount(0);
            const download = page.getByRole("button", {
                name: words.excel,
                exact: true,
            });
            await download.focus();
            await earlier.click();
            await expect(
                page.locator(".comparison-day-heading h3"),
            ).toBeFocused();
            expect(requests).toHaveLength(before);
            expect(await accessibilityViolations(page)).toEqual([]);
        });
    }
}

test("a forecast day with missing production keeps its open hourly values", async ({
    page,
}) => {
    const date = "2026-11-11";
    await mockHourlyComparison(page, "en", "viewer", () => {
        const data = hourlyComparison();
        const forecast = data.days.find((day) => day.date === date)!;
        return {
            ...data,
            start_date: date,
            end_date: date,
            requested_days: 1,
            compared_days: 0,
            compared_intervals: 0,
            forecast_error_total_mwh: null,
            forecast_error_average_mwh: null,
            days: [
                {
                    ...forecast,
                    reason: "incomplete_or_invalid_day",
                    forecast_slot_at: "2026-11-10T06:00:00Z",
                    compared_intervals: 0,
                    forecast_error_total_mwh: null,
                    forecast_error_average_mwh: null,
                    hours: forecast.hours.map((hour) => ({
                        ...hour,
                        actual_energy_mwh: null,
                        forecast_error_mwh: null,
                        provisional_production: false,
                        scored: false,
                    })),
                },
            ],
        };
    });
    await page.goto(
        `${plantPath}/production/?view=comparison&start=${date}&end=${date}`,
    );
    const hourly = page.locator(".comparison-hours-section");
    await expect(
        hourly.getByRole("heading", { name: "Hours (MWh)", exact: true }),
    ).toBeVisible();
    await expect(hourly.locator("caption")).toHaveText("11 Nov 2026");
    const row = hourly.getByRole("row").filter({
        has: page.getByRole("rowheader", { name: "07:00–08:00", exact: true }),
    });
    await expect(
        row.getByRole("cell", { name: "No value.", exact: true }),
    ).toHaveCount(2);
    await expect(
        row.getByRole("cell", { name: "1.000", exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText("Production missing", { exact: true }),
    ).toBeVisible();
});

test("a refused comparison range clears the range and hourly day from the address", async ({
    page,
}) => {
    await mockHourlyComparison(page, "en", "viewer", () => {
        const data = hourlyComparison();
        return {
            ...data,
            start_date: "2026-11-11",
            end_date: "2026-11-11",
            requested_days: 1,
            compared_days: 1,
            days: data.days.filter((day) => day.date === "2026-11-11"),
        };
    });
    await page.route("**/plants/21/performance/**", (route) => {
        if (!new URL(route.request().url()).searchParams.has("start_date"))
            return route.fallback();
        return route.fulfill({
            status: 400,
            json: errorBody(
                "invalid_request",
                "Check the dates and try again.",
                {
                    fields: {
                        start_date: "Choose a start date within the past year.",
                    },
                },
            ),
        });
    });
    await page.goto(`${address}&day=2026-11-10`);
    await expect(page).toHaveURL(`${plantPath}/production/?view=comparison`);
    await expect(
        page.getByRole("table", { name: /^11 Nov 2026/ }),
    ).toBeVisible();
});

for (const language of ["en", "tr"] as const) {
    test(`comparison column headings keep whole words at phone width in ${language}`, async ({
        page,
    }) => {
        const words = labels[language];
        await page.setViewportSize({ width: 390, height: 844 });
        await mockHourlyComparison(page, language, "viewer");
        await page.goto(address);
        await expect(
            page.getByRole("heading", { name: words.days, exact: true }),
        ).toBeVisible();

        const checkTable = async (selector: string, columnCount: number) => {
            const table = page.locator(selector);
            const headers = table.getByRole("columnheader");
            await expect(headers).toHaveCount(columnCount);
            const splitWords = await headers.evaluateAll((elements) =>
                elements.flatMap((header) => {
                    const text = header.firstChild;
                    if (!(text instanceof Text))
                        throw new Error("Expected a text heading.");
                    const range = document.createRange();
                    return [...text.data.matchAll(/\S+/g)].flatMap(
                        ({ 0: word, index }) => {
                            range.setStart(text, index);
                            range.setEnd(text, index + word.length);
                            return range.getClientRects().length === 1
                                ? []
                                : [word];
                        },
                    );
                }),
            );
            expect(splitWords, selector).toEqual([]);
            const cells = await table
                .locator("tbody tr")
                .first()
                .locator("th, td")
                .evaluateAll((elements) =>
                    elements.map((cell) => {
                        const { left, right } = cell.getBoundingClientRect();
                        return left >= 0 && right <= window.innerWidth;
                    }),
                );
            expect(cells, selector).toEqual(
                Array.from({ length: columnCount }, () => true),
            );
            expect(
                await table.evaluate((element) => {
                    const region = element.parentElement!;
                    return region.scrollWidth - region.clientWidth;
                }),
                selector,
            ).toBe(0);
        };

        await checkTable(".comparison-list-table", 2);
        await page
            .locator(".comparison-list-table tbody button")
            .first()
            .click();
        await checkTable(".comparison-hours", 4);
    });
}

test("the Excel download fits the viewport and keeps the results in place", async ({
    page,
}) => {
    await mockHourlyComparison(page, "en", "viewer");
    await page.goto(address);
    const download = page.getByRole("button", {
        name: labels.en.excel,
        exact: true,
    });
    const result = page.locator(".comparison-list");

    await expect(result).toBeVisible();
    await expect(download).toHaveCount(1);

    const resultPosition = () =>
        result.evaluate((element) => {
            const { left, top, width, height } =
                element.getBoundingClientRect();
            return [left + window.scrollX, top + window.scrollY, width, height];
        });
    for (const width of [1440, 390, 320]) {
        await page.setViewportSize({ width, height: 844 });
        await download.scrollIntoViewIfNeeded();
        const before = await resultPosition();
        const button = (await download.boundingBox())!;
        expect(button.x).toBeGreaterThanOrEqual(0);
        expect(button.x + button.width).toBeLessThanOrEqual(width);
        expect(button.y).toBeGreaterThanOrEqual(0);
        expect(button.y + button.height).toBeLessThanOrEqual(844);

        const filters = page.locator(".comparison-disclosure");
        if (width < 600) {
            await filters.focus();
            await page.keyboard.press("Enter");
            await expect(
                page.getByLabel("Date range", { exact: true }),
            ).toBeVisible();
            await page.keyboard.press("Escape");
            await expect(filters).toBeFocused();
        } else {
            await page.getByLabel("Date range", { exact: true }).focus();
        }
        await page.keyboard.press("Tab");
        await expect(download).toBeFocused();
        expect(await resultPosition()).toEqual(before);
    }
});

for (const language of ["en", "tr"] as const) {
    test(`hourly comparison with KGÜP displays fixed decimals, marks lower error and leaves ties unmarked in ${language}`, async ({
        page,
    }) => {
        const words = labels[language];
        const date = "2026-11-11";
        await mockHourlyComparison(page, language, "viewer", () => {
            const data = hourlyComparison();
            const base = data.days.find((day) => day.date === date)!;
            return {
                ...data,
                start_date: date,
                end_date: date,
                requested_days: 1,
                compared_days: 1,
                compared_intervals: 2,
                plan_state: "paired" as const,
                forecast_error_total_mwh: 0.006,
                forecast_error_average_mwh: 0.003,
                plan_error_total_mwh: 0.004,
                plan_error_average_mwh: 0.002,
                lower_error: "plan" as const,
                days: [
                    {
                        ...base,
                        plan_state: "paired" as const,
                        compared_intervals: 2,
                        forecast_error_total_mwh: 0.006,
                        forecast_error_average_mwh: 0.003,
                        plan_error_total_mwh: 0.004,
                        plan_error_average_mwh: 0.002,
                        lower_error: "plan" as const,
                        hours: [
                            comparisonHour(date, 11, 1.24, 1.234, {
                                planned: 1.23,
                                lowerError: "plan",
                            }),
                            comparisonHour(date, 12, 1, 1, {
                                planned: 1,
                                lowerError: null,
                            }),
                        ],
                    },
                ],
            };
        });
        await page.goto(
            `${plantPath}/production/?view=comparison&start=${date}&end=${date}`,
        );
        const rows = page.locator(".comparison-hours tbody tr");
        await expect(page.locator(".comparison-hours thead th")).toHaveText(
            language === "tr"
                ? ["Saat", "Üretim", "KGÜP tahmini", "KGÜP"]
                : ["Hour", "Output", "KGÜP forecast", "KGÜP"],
        );
        const firstCells = rows.nth(0).locator("td");
        await expect(
            page.locator(".comparison-hours-section > p.fine"),
        ).toHaveText(words.smallNumbers);
        await expect(
            rows.nth(0).locator("th .comparison-hour-difference"),
        ).toHaveCount(0);
        await expect(firstCells.nth(0)).toHaveText(
            language === "en" ? "1.234" : "1,234",
        );
        await expect(firstCells.nth(1)).toContainText(
            language === "en" ? "1.240" : "1,240",
        );
        await expect(firstCells.nth(1)).toContainText(
            language === "en" ? "−0.006" : "−0,006",
        );
        await expect(firstCells.nth(2)).toContainText(
            language === "en" ? "1.230" : "1,230",
        );
        await expect(firstCells.nth(2)).toContainText(
            language === "en" ? "+0.004" : "+0,004",
        );
        await expect(firstCells.nth(2).locator("strong")).toHaveCount(1);
        await expect(
            firstCells.nth(2).locator("strong .sr-only"),
        ).toContainText(words.lowerError);
        await expect(firstCells.nth(1).locator("strong")).toHaveCount(0);

        const secondCells = rows.nth(1).locator("td");
        await expect(
            secondCells.nth(1).locator(".comparison-hour-difference"),
        ).toContainText(language === "en" ? "0.000" : "0,000");
        await expect(
            secondCells.nth(1).locator(".comparison-hour-difference"),
        ).not.toContainText("−");
        await expect(rows.nth(1).locator("strong")).toHaveCount(0);
    });

    test(`non-plan hourly comparison keeps the difference beside a marked outage in ${language}`, async ({
        page,
    }) => {
        const words = labels[language];
        const date = "2026-11-11";
        await mockHourlyComparison(page, language, "viewer", () => {
            const data = hourlyComparison();
            const base = data.days.find((day) => day.date === date)!;
            return {
                ...data,
                start_date: date,
                end_date: date,
                requested_days: 1,
                compared_days: 1,
                compared_intervals: 2,
                plan_state: "none" as const,
                forecast_error_total_mwh: 1,
                forecast_error_average_mwh: 0.5,
                plan_error_total_mwh: null,
                plan_error_average_mwh: null,
                lower_error: null,
                days: [
                    {
                        ...base,
                        plan_state: "none" as const,
                        compared_intervals: 2,
                        forecast_update_state: "updating" as const,
                        forecast_error_total_mwh: 1,
                        forecast_error_average_mwh: 0.5,
                        plan_error_total_mwh: null,
                        plan_error_average_mwh: null,
                        lower_error: null,
                        hours: [
                            comparisonHour(date, 10, 11, 10),
                            comparisonHour(date, 11, 0, 0, {
                                outage: true,
                                scored: true,
                            }),
                            comparisonHour(date, 12, null, 9, {
                                outage: true,
                                scored: false,
                            }),
                        ],
                    },
                ],
            };
        });
        await page.goto(
            `${plantPath}/production/?view=comparison&start=${date}&end=${date}`,
        );
        const rows = page.locator(".comparison-hours tbody tr");
        await expect(rows).toHaveCount(3);
        await expect(rows.nth(0).locator("td").nth(2)).toHaveText(
            language === "en" ? "−1.000" : "−1,000",
        );
        await expect(rows.nth(1).locator("th")).toHaveText(
            `11:00–12:00 ${words.outage}`,
        );
        await expect(rows.nth(1).locator("td").nth(2)).toHaveText(
            language === "en" ? "0.000" : "0,000",
        );
        await expect(rows.nth(2).locator("th")).toHaveText(
            `12:00–13:00 ${words.outage}`,
        );
        await expect(rows.nth(2).locator("td").nth(1)).toContainText(
            words.missing,
        );
        await expect(rows.nth(2).locator("td").nth(2)).toContainText(
            words.missing,
        );
        await expect(
            page.getByText(
                language === "en"
                    ? "Forecast updating"
                    : "Tahmin güncelleniyor",
                { exact: true },
            ),
        ).toBeVisible();
        expect(await accessibilityViolations(page)).toEqual([]);
    });
}

for (const [language, curtailed, columns] of [
    ["en", "Curtailed", "plan"],
    ["tr", "Kısıldı", "plan"],
    ["tr", "Kısıldı", "difference"],
] as const)
    test(`a curtailed hour shows its production and the word for it in place of an error beside the ${columns} in ${language}`, async ({
        page,
    }) => {
        const day = "2026-11-10";
        const planned = columns === "plan" ? 11 : null;
        const data = hourlyComparison();
        const base = data.days.at(-1)!;
        const state = {
            plan_state:
                columns === "plan" ? ("paired" as const) : ("none" as const),
            compared_intervals: 1,
            forecast_error_total_mwh: 1,
            forecast_error_average_mwh: 1,
            plan_error_total_mwh: planned && 1,
            plan_error_average_mwh: planned && 1,
            lower_error: null,
        };
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...data,
            ...state,
            start_date: day,
            end_date: day,
            requested_days: 1,
            compared_days: 1,
            days: [
                {
                    ...base,
                    ...state,
                    date: day,
                    hours: [
                        comparisonHour(day, 10, 11, 10, { planned }),
                        comparisonHour(day, 11, 12, 4, {
                            planned,
                            curtailed: true,
                            scored: false,
                        }),
                    ],
                },
            ],
        }));
        await page.goto(
            `${plantPath}/production/?view=comparison&start=${day}&end=${day}`,
        );
        const limited = page.locator(".comparison-hours tbody tr").nth(1);
        const number = (text: string) =>
            language === "tr" ? text.replace(".", ",") : text;
        await expect(limited.locator("th, td")).toHaveText(
            columns === "plan"
                ? [
                      `11:00–12:00 ${curtailed}`,
                      number("4.000"),
                      number("12.000"),
                      number("11.000"),
                  ]
                : [
                      `11:00–12:00 ${curtailed}`,
                      number("4.000"),
                      number("12.000"),
                      `—${labels[language].missing}`,
                  ],
        );
        expect(await accessibilityViolations(page)).toEqual([]);
    });

for (const { language, price, outage } of [
    { language: "tr", price: "fiyat 0 TL", outage: "Kesinti" },
    { language: "en", price: "price 0 TL", outage: "Outage" },
] as const)
    test(`an hour that earned nothing carries one mark at its time (${language})`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        const day = "2026-11-11";
        const data = hourlyComparison();
        const stopped = { outage: true, scored: true };
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...data,
            days: data.days.map((row) =>
                row.date === day
                    ? {
                          ...row,
                          hours: [
                              comparisonHour(day, 8, 3, 4),
                              {
                                  ...comparisonHour(day, 9, 12, 11),
                                  zero_price: true,
                              },
                              {
                                  ...comparisonHour(day, 10, 0, 0, stopped),
                                  price_stop: true,
                                  zero_price: true,
                              },
                              {
                                  ...comparisonHour(day, 11, 0, 0, stopped),
                                  zero_price: true,
                              },
                              {
                                  ...comparisonHour(day, 12, 0, 0, stopped),
                                  price_stop: true,
                              },
                              {
                                  ...comparisonHour(day, 13, 0, 0, stopped),
                                  price_stop: true,
                                  rejected_price: 273.61,
                              },
                          ],
                      }
                    : row,
            ),
        }));
        await page.goto(`${address}&day=${day}`);
        for (const name of [
            "08:00–09:00",
            `09:00–10:00 ${price}`,
            `10:00–11:00 ${price}`,
            `11:00–12:00 ${outage} ${price}`,
            `12:00–13:00 ${outage}`,
            language === "tr"
                ? "13:00–14:00 fiyat 273,61 TL"
                : "13:00–14:00 price 273.61 TL",
        ])
            await expect(
                page.getByRole("rowheader", { name, exact: true }),
            ).toBeVisible();
        expect(await accessibilityViolations(page)).toEqual([]);
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(390);
    });

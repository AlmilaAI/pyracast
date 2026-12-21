import { accessibilityViolations } from "./support/accessibility";
import { errorBody } from "./support/errors";
import {
    hourlyComparison,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { expect, test } from "./support/test";

const address = `${plantPath}/production/?view=comparison&start=2026-11-09&end=2026-11-11`;
const labels = {
    en: {
        hourly: "Hourly comparison (MWh)",
        hourlyError: "Average hourly error",
        dailyError: "Average daily error",
        count: "12 hours compared",
        day: "Day",
        time: "Forecast time",
        range: "Date range",
        start: "Start date",
        show: "Show",
        missing: "No value.",
        note: "— means no value.",
        unavailable: "No hourly data for 9 Nov 2026.",
        notCompared: "Days not compared",
        compared: "Days compared",
        dailyOverview: "Daily comparison",
        excel: "Download Excel",
        provisional: "Provisional",
        provisionalWarning: "Includes provisional production values.",
        first: "11 Nov 2026",
        second: "10 Nov 2026",
    },
    tr: {
        hourly: "Saatlik karşılaştırma (MWh)",
        hourlyError: "Ortalama saatlik hata",
        dailyError: "Ortalama günlük hata",
        count: "12 saat karşılaştırıldı",
        day: "Gün",
        time: "Tahmin saati",
        range: "Tarih aralığı",
        start: "Başlangıç tarihi",
        show: "Göster",
        missing: "Değer yok.",
        note: "— değer olmadığını gösterir.",
        unavailable: "9 Kasım 2026 için saatlik veri yok.",
        notCompared: "Karşılaştırılamayan günler",
        compared: "Karşılaştırılan günler",
        dailyOverview: "Günlük karşılaştırma",
        excel: "Excel indir",
        provisional: "Geçici",
        provisionalWarning: "Geçici üretim değerleri içerir.",
        first: "11 Kasım 2026",
        second: "10 Kasım 2026",
    },
};

test("a wide hourly table with a missing last value scrolls within the phone viewport", async ({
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
                    predicted_energy_mwh: wideValue,
                    measured_energy_mwh:
                        hour.measured_energy_mwh == null ? null : wideValue,
                    error_mwh: hour.error_mwh == null ? null : wideValue,
                })),
            },
        ],
    }));
    await page.goto(address);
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
        test(`daylight hours start open for a ${role} in ${language}`, async ({
            page,
        }) => {
            const words = labels[language];
            await page.setViewportSize({ width: 390, height: 844 });
            const requests = await mockHourlyComparison(page, language, role);
            await page.goto(address);
            const table = page.locator(".comparison-hours");
            const details = table.locator("xpath=../..");
            await expect(details).toHaveJSProperty("open", true);
            await expect(table.locator("tbody tr")).toHaveCount(10);
            await expect(table.getByRole("columnheader")).toHaveCount(3);
            await expect(table.locator("caption")).toHaveText(words.first);
            await expect(
                page.getByText(words.provisionalWarning),
            ).toBeVisible();
            await expect(
                table.getByRole("cell", { name: words.missing, exact: true }),
            ).toHaveCount(1);
            await expect(
                page.getByRole("region", { name: words.hourly }),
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
            await page.keyboard.press("Tab");
            await expect(
                page.getByRole("button", {
                    name: language === "tr" ? "Önceki gün" : "Previous day",
                }),
            ).toBeFocused();
            expect(await accessibilityViolations(page)).toEqual([]);
        });
    }
}

test("a historical forecast keeps its hourly values when production is missing", async ({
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
            matched_days: 0,
            matched_intervals: 0,
            interval_mae_mw: null,
            days: [
                {
                    ...forecast,
                    status: "missing",
                    reason: "incomplete_or_invalid_day",
                    issue: null,
                    forecast_slot_at: "2026-11-10T06:00:00Z",
                    measured_energy_mwh: null,
                    error_mwh: null,
                    hours: forecast.hours.map((hour) => ({
                        ...hour,
                        measured_energy_mwh: null,
                        error_mwh: null,
                        provisional_production: false,
                    })),
                },
            ],
        };
    });
    await page.goto(
        `${plantPath}/production/?view=comparison&start=${date}&end=${date}`,
    );
    const hourly = page.locator("details", {
        has: page.locator("summary", { hasText: "Hourly comparison" }),
    });
    await expect(hourly).toHaveJSProperty("open", true);
    await expect(hourly.locator("caption")).toHaveText("11 Nov 2026");
    await expect(page.locator(".comparison-day-heading")).toContainText(
        "Forecast time: 10 Nov 2026, 09:00",
    );
    const row = hourly.getByRole("row").filter({
        has: page.getByRole("rowheader", { name: "07:00–08:00", exact: true }),
    });
    await expect(
        row.getByRole("cell", { name: "No value.", exact: true }),
    ).toHaveCount(1);
    await expect(
        row.getByRole("cell", { name: "1.000", exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText("No forecast to compare", {
            exact: true,
        }),
    ).toHaveCount(0);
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
            matched_days: 1,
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
            page.getByRole("heading", { name: words.dailyOverview }),
        ).toBeVisible();
        for (const selector of [
            ".comparison-hours",
            ".comparison-list-table",
        ]) {
            const summary = selector;
            const columnCount = 3;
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
            expect(splitWords, summary).toEqual([]);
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
            expect(cells, summary).toEqual(
                Array.from({ length: columnCount }, () => true),
            );
            expect(
                await table.evaluate((element) => {
                    const region = element.parentElement!;
                    return region.scrollWidth - region.clientWidth;
                }),
                summary,
            ).toBe(0);
        }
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
    await expect(
        page.getByRole("button", { name: /download.*csv/i }),
    ).toHaveCount(0);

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

        await page.getByLabel(labels.en.time, { exact: true }).focus();
        await page.keyboard.press("Tab");
        await expect(download).toBeFocused();
        expect(await resultPosition()).toEqual(before);
    }
});

test("the day heading uses the clock of the comparison answer", async ({
    page,
}) => {
    await mockHourlyComparison(page, "en", "viewer", () => ({
        ...hourlyComparison(),
        timezone: "Europe/Berlin",
    }));
    await page.goto(`${address}&day=2026-11-10`);
    const heading = page.locator(".comparison-day-heading");
    await expect(heading).toContainText("07:00");
    await expect(heading).not.toContainText("09:00");
});

for (const language of ["en", "tr"] as const) {
    test(`hourly comparison displays fixed hourly decimals and marks closer hour in ${language}`, async ({
        page,
    }) => {
        const date = "2026-11-11";
        await mockHourlyComparison(page, language, "viewer", () => {
            const data = hourlyComparison();
            const base = data.days.find((day) => day.date === date)!;
            return {
                ...data,
                start_date: date,
                end_date: date,
                requested_days: 1,
                matched_days: 1,
                days: [
                    {
                        ...base,
                        measured_energy_mwh: 2.23,
                        predicted_energy_mwh: 2.24,
                        error_mwh: 0.01,
                        hours: [
                            {
                                start: "2026-11-11T08:00:00Z",
                                end: "2026-11-11T09:00:00Z",
                                measured_energy_mwh: 1.234,
                                predicted_energy_mwh: 1.24,
                                error_mwh: 0.006,
                                provisional_production: false,
                                scored: true,
                            },
                            {
                                start: "2026-11-11T09:00:00Z",
                                end: "2026-11-11T10:00:00Z",
                                measured_energy_mwh: 1,
                                predicted_energy_mwh: 1,
                                error_mwh: 0,
                                provisional_production: false,
                                scored: true,
                            },
                        ],
                        plan_comparison: {
                            source: "first_kgup" as const,
                            measurement_basis: "net_export" as const,
                            measurement_basis_matches: true,
                            decision_at: null,
                            comparison_cutoff_at: "2026-11-10T11:00:00Z",
                            forecast_id: 1,
                            forecast_basis: null,
                            forecast_slot_at: "2026-11-10T06:00:00Z",
                            forecast_issued_at: "2026-11-10T06:15:00Z",
                            forecast_calculated_at: null,
                            forecast_configuration_assumed: false,
                            planned_hours: 2,
                            matched_hours: 2,
                            planned_energy_mwh: 2.23,
                            plan_error_mwh: 0,
                            plan_hourly_mae_mwh: 0,
                            forecast_hourly_mae_mwh: 0,
                            hourly_verdict: {
                                closer: "equal" as const,
                                margin_mwh: 0,
                                error_reduction_percent: null,
                            },
                            daily_verdict: {
                                closer: "equal" as const,
                                margin_mwh: 0,
                                error_reduction_percent: null,
                            },
                            hours: [
                                {
                                    start: "2026-11-11T08:00:00Z",
                                    end: "2026-11-11T09:00:00Z",
                                    planned_energy_mwh: 1.23,
                                    forecast_energy_mwh: 1.24,
                                    actual_energy_mwh: 1.234,
                                    plan_error_mwh: -0.004,
                                    forecast_error_mwh: 0.006,
                                    closer: "plan" as const,
                                    provisional_production: false,
                                    scored: true,
                                    plan_cost: null,
                                    pyracast_cost: null,
                                    savings: null,
                                    currency: null,
                                },
                                {
                                    start: "2026-11-11T09:00:00Z",
                                    end: "2026-11-11T10:00:00Z",
                                    planned_energy_mwh: 1,
                                    forecast_energy_mwh: 1,
                                    actual_energy_mwh: 1,
                                    plan_error_mwh: 0,
                                    forecast_error_mwh: 0,
                                    closer: "equal" as const,
                                    provisional_production: false,
                                    scored: true,
                                    plan_cost: null,
                                    pyracast_cost: null,
                                    savings: null,
                                    currency: null,
                                },
                            ],
                        },
                    },
                ],
            };
        });
        await page.goto(
            `${plantPath}/production/?view=comparison&start=${date}&end=${date}`,
        );
        const rows = page.locator(".comparison-hours tbody tr");
        const firstCells = rows.nth(0).locator("td");
        await expect(firstCells.nth(0)).toHaveText(
            language === "en" ? "1.234" : "1,234",
        );
        await expect(firstCells.nth(1)).toContainText(
            language === "en" ? "1.240" : "1,240",
        );
        await expect(firstCells.nth(1)).toContainText(
            language === "en" ? "+0.006" : "+0,006",
        );
        await expect(firstCells.nth(2)).toContainText(
            language === "en" ? "1.230" : "1,230",
        );
        await expect(firstCells.nth(2)).toContainText(
            language === "en" ? "−0.004" : "−0,004",
        );
        await expect(firstCells.nth(2).locator("strong")).toHaveCount(1);
        await expect(firstCells.nth(1).locator("strong")).toHaveCount(0);

        const secondCells = rows.nth(1).locator("td");
        await expect(
            secondCells.nth(1).locator(".comparison-hour-difference"),
        ).toContainText(language === "en" ? "0.000" : "0,000");
        await expect(
            secondCells.nth(1).locator(".comparison-hour-difference"),
        ).not.toContainText("−");
    });
}

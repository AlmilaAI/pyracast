import { expect, test, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import {
    methodDate,
    mockPublishedForecast,
    plantPath,
    publishedForecast,
} from "./support/forecast-series";

const labels = {
    en: {
        day: "Tomorrow, Wednesday 11 November",
        data: "Updated 09:15",
        total: "12.000\u00a0MWh",
        chart: "Hourly production (MWh)",
        interval: "Interval",
        time: "Forecast time",
        hourly: "Hourly values",
    },
    tr: {
        day: "Yarın, 11 Kasım Çarşamba",
        data: "Güncellendi 09:15",
        total: "12,000\u00a0MWh",
        chart: "Saatlik üretim (MWh)",
        interval: "Aralık",
        time: "Tahmin saati",
        hourly: "Saatlik değerler",
    },
};

async function openForecast(page: Page, language: "en" | "tr") {
    await mockPublishedForecast(page, language);
    await page.goto(`${plantPath}/forecast/?date=${methodDate}`);
    return page.locator("section.panel");
}

for (const language of ["en", "tr"] as const) {
    const words = labels[language];

    test(`a forecast with one update shows hourly figures without an interval or time select in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        const panel = await openForecast(page, language);
        await expect(
            panel.getByRole("img", { name: words.chart }),
        ).toBeVisible();
        await expect(panel.locator(".day-total strong")).toHaveText(
            words.total,
        );
        await expect(
            page.getByLabel(words.interval, { exact: true }),
        ).toHaveCount(0);
        await expect(page.getByLabel(words.time, { exact: true })).toHaveCount(
            0,
        );
        await expect(
            panel.getByRole("table", { name: words.hourly }).getByRole("row"),
        ).toHaveCount(3);
        const violations = await accessibilityViolations(page);
        expect(
            violations.filter(
                ({ impact }) => impact === "critical" || impact === "serious",
            ),
        ).toEqual([]);
    });

    test(`the forecast data line shows the published update time in ${language}`, async ({
        page,
    }) => {
        const panel = await openForecast(page, language);
        await expect(
            panel.getByRole("heading", { name: words.day, level: 2 }),
        ).toBeVisible();
        await expect(panel.locator(".day-totals")).toContainText(words.data);
    });

    for (const [day, date] of [
        ["yesterday", "2026-11-09"],
        ["today", "2026-11-10"],
        ["tomorrow", methodDate],
    ]) {
        test(`a missing forecast for ${day} shows one line in ${language}`, async ({
            page,
        }) => {
            await mockPublishedForecast(page, language);
            await page.route("**/plants/21/forecast/**", (route) =>
                route.fulfill({
                    json: {
                        ...publishedForecast(60),
                        date,
                        issue: null,
                        selection: null,
                        freshness: "missing",
                        unavailable_reason: "forecast_unavailable",
                        result: null,
                    },
                }),
            );
            await page.goto(`${plantPath}/forecast/?date=${date}`);
            await expect(
                page
                    .locator(".panel")
                    .getByText(
                        language === "tr"
                            ? "Bu gün için tahmin yok."
                            : "No forecast for this day.",
                        { exact: true },
                    ),
            ).toBeVisible();
            await expect(
                page.getByLabel(words.time, { exact: true }),
            ).toHaveCount(0);
        });
    }

    for (const status of ["estimated", "unknown_impact"] as const) {
        test(`a stale published forecast keeps the ${status === "estimated" ? "outage estimate" : "unknown outage notice"} in ${language}`, async ({
            page,
        }) => {
            await mockPublishedForecast(page, language);
            const forecast = publishedForecast(60);
            const known = status === "estimated";
            await page.route("**/plants/21/forecast/**", (route) =>
                route.fulfill({
                    json: {
                        ...forecast,
                        freshness: "stale",
                        stale_reason: "collection_overdue",
                        outage_scenario: {
                            status,
                            incidents: [],
                            result: {
                                complete: known,
                                energy_mwh: known ? 6 : null,
                                intervals: known
                                    ? forecast.result!.intervals!.map(
                                          (row) => ({
                                              ...row,
                                              mean_power_mw: 6,
                                              energy_mwh: 6,
                                          }),
                                      )
                                    : [],
                            },
                        },
                    },
                }),
            );
            await page.goto(`${plantPath}/forecast/?date=${methodDate}`);
            await expect(
                page.getByText(
                    language === "tr"
                        ? "Önceki tahmin gösteriliyor; yenisi hazır olunca kendiliğinden güncellenir."
                        : "Showing the previous forecast; it updates by itself once the new one is ready.",
                    { exact: true },
                ),
            ).toBeVisible();
            await expect(
                page.getByRole("img", { name: words.chart }),
            ).toBeVisible();
            if (known) {
                await expect(page.locator(".day-total strong")).toHaveText(
                    language === "tr" ? "6,000\u00a0MWh" : "6.000\u00a0MWh",
                );
            } else {
                await expect(
                    page.getByText(
                        language === "tr"
                            ? /Etkisi bilinmeyen kesinti tahmine dahil değil/
                            : /An outage of unknown effect is not included/,
                    ),
                ).toBeVisible();
            }
        });
    }
}

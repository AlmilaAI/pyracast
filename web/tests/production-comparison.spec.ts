import { withFont } from "./support/font";
import { expect, test } from "./support/test";
import type { Locator, Page } from "@playwright/test";
import { readFile } from "node:fs/promises";
import { accessibilityViolations } from "./support/accessibility";
import {
    answer,
    comparisonEvidence,
    firstAccount,
    missingPerformanceDay,
    mockApi,
    sessionIdentity,
    type Mock,
} from "./support/workspace";
import type { components } from "../src/lib/schema";
import { errorBody } from "./support/errors";
import {
    comparisonHour,
    hourlyComparison,
    methodComparison,
    methodDate,
    mockHourlyComparison,
    plantPath,
    publishedForecast,
} from "./support/forecast-series";

type PerformanceDay = Mock<components["schemas"]["PerformanceDay"]>;

const day = (index: number) =>
    `2026-${index < 20 ? "10" : "11"}-${String(index < 20 ? index + 12 : index - 19).padStart(2, "0")}`;

async function openComparison(
    page: Page,
    names = { production: "Production", comparison: "Comparison" },
) {
    await page.goto("/app/");
    await page
        .getByRole("link", { name: /East array|Antalya solar park/ })
        .click();
    await page
        .getByRole("button", { name: names.production, exact: true })
        .click();
    await page
        .getByRole("button", { name: names.comparison, exact: true })
        .click();
    return page.locator("section").filter({
        has: page.getByRole("heading", {
            name: names.comparison,
            exact: true,
        }),
    });
}

function comparisonWithPlan(length: 1 | 7 | 30) {
    const base = hourlyComparison();
    const days = Array.from({ length }, (_, index) =>
        missingPerformanceDay(
            new Date(Date.UTC(2026, 10, 12 - length + index))
                .toISOString()
                .slice(0, 10),
        ),
    );
    const hours = Array.from({ length: 10 }, (_, idx) =>
        comparisonHour(methodDate, idx + 7, 10 + (idx % 3), 10, {
            planned: 13,
        }),
    );
    return {
        ...base,
        start_date: days[0]!.date,
        end_date: methodDate,
        requested_days: length,
        compared_days: 1,
        compared_intervals: 10,
        plan_state: "paired" as const,
        all_provisional: false,
        forecast_error_total_mwh: 10,
        forecast_error_average_mwh: 1,
        plan_error_total_mwh: 30,
        plan_error_average_mwh: 3,
        lower_error: "forecast" as const,
        days: [
            ...days.slice(0, -1),
            {
                date: methodDate,
                reason: null,
                forecast_slot_at: "2026-11-10T06:50:00Z",
                provisional_production: "none" as const,
                plan_state: "paired" as const,
                compared_intervals: 10,
                forecast_error_total_mwh: 10,
                forecast_error_average_mwh: 1,
                plan_error_total_mwh: 30,
                plan_error_average_mwh: 3,
                lower_error: "forecast" as const,
                hours,
            },
        ],
    };
}

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";
    for (const length of [1, 7, 30] as const) {
        test(`comparison scores and units fit at phone width for ${length} days in ${language}`, async ({
            page,
        }) => {
            const data = comparisonWithPlan(length);
            await mockHourlyComparison(page, language, "viewer", () => data);
            await page.goto(
                `${plantPath}/production/?view=comparison&start=${data.start_date}&end=${data.end_date}`,
            );
            const values = page.locator(".comparison-error-card tbody td");
            await expect(values.first()).toBeVisible();
            for (const width of [320, 390, 1280]) {
                await page.setViewportSize({ width, height: 844 });
                for (const font of ["", "Arial, Liberation Sans, sans-serif"]) {
                    await withFont(page, font || null, async () => {
                        expect(
                            await page.evaluate(
                                () => document.documentElement.scrollWidth,
                            ),
                        ).toBeLessThanOrEqual(width);
                        expect(
                            await values.evaluateAll((elements) =>
                                elements
                                    .filter(
                                        (el) =>
                                            el.getBoundingClientRect().width >
                                            0,
                                    )
                                    .every((element) => {
                                        const walker =
                                            document.createTreeWalker(
                                                element,
                                                NodeFilter.SHOW_TEXT,
                                            );
                                        const rects: DOMRect[] = [];
                                        const range = document.createRange();
                                        while (walker.nextNode()) {
                                            const text = walker.currentNode;
                                            if (
                                                text.parentElement?.closest(
                                                    ".sr-only",
                                                ) ||
                                                !text.textContent?.trim()
                                            )
                                                continue;
                                            range.selectNodeContents(text);
                                            rects.push(
                                                ...range.getClientRects(),
                                            );
                                        }
                                        return (
                                            rects.length === 0 ||
                                            Math.max(
                                                ...rects.map(
                                                    (rect) => rect.top,
                                                ),
                                            ) <
                                                Math.min(
                                                    ...rects.map(
                                                        (rect) => rect.bottom,
                                                    ),
                                                )
                                        );
                                    }),
                            ),
                        ).toBe(true);
                    });
                }
            }
        });
    }

    test(`only the selected day's heading shows forecast time in ${language}`, async ({
        page,
    }) => {
        const data = comparisonWithPlan(7);
        await mockHourlyComparison(page, language, "viewer", () => data);
        await page.setViewportSize({ width: 1280, height: 844 });
        await page.goto(
            `${plantPath}/production/?view=comparison&start=${data.start_date}&end=${data.end_date}`,
        );
        const label = tr ? "Tahmin saati:" : "Forecast time:";
        await expect(
            page.locator(".comparison-timestamps time").last(),
        ).toContainText(label);
        await expect(
            page.locator(".comparison-timestamps time").last(),
        ).toContainText("09:50");
        await expect(page.locator(".comparison-list")).not.toContainText(label);
        await expect(
            page.locator(".comparison-hours caption"),
        ).not.toContainText(label);
    });

    test(`daily dates show years only when the listed days span years in ${language}`, async ({
        page,
    }) => {
        const november = hourlyComparison();
        const start = "2025-12-02";
        const end = "2026-01-01";
        const newYear = {
            ...november,
            start_date: start,
            end_date: end,
            requested_days: 31,
            compared_days: 0,
            compared_intervals: 0,
            forecast_error_total_mwh: null,
            forecast_error_average_mwh: null,
            days: Array.from({ length: 31 }, (_, index) => {
                const d = new Date(Date.UTC(2025, 11, index + 2))
                    .toISOString()
                    .slice(0, 10);
                return {
                    ...missingPerformanceDay(
                        d,
                        index === 0
                            ? "incomplete_or_invalid_day"
                            : "forecast_not_available",
                    ),
                    hours: [comparisonHour(d, 11, null, 20, { scored: false })],
                };
            }),
        };
        await mockHourlyComparison(page, language, "viewer", (query) =>
            query.get("start_date") === start ? newYear : november,
        );
        const address = `${plantPath}/production/?view=comparison`;
        const rowHeaders = page
            .locator(".comparison-list-table")
            .getByRole("rowheader");
        const dates = rowHeaders.locator("time");
        await page.goto(
            `${address}&start=${november.start_date}&end=${november.end_date}`,
        );
        await expect(
            rowHeaders.locator('time[datetime="2026-11-10"]'),
        ).toHaveText(tr ? "10 Kas" : "10 Nov");

        await page.goto(`${address}&start=${start}&end=${end}`);
        await expect(dates.first()).toHaveText(
            tr ? "1 Oca 2026" : "1 Jan 2026",
        );
        await page.setViewportSize({ width: 390, height: 844 });
        const selectedRow = rowHeaders.last().getByRole("button");
        await selectedRow.click();
        const previous = page.getByRole("button", {
            name: tr ? "Önceki gün" : "Previous day",
        });
        await previous.click();
        await expect(previous).toBeDisabled();
        await expect(page.locator(".comparison-day-heading h3")).toBeFocused();
        await page
            .getByRole("button", { name: tr ? "Sonraki gün" : "Next day" })
            .click();
        await page
            .getByRole("button", { name: tr ? "Günlere dön" : "Back to days" })
            .click();
        await expect(selectedRow).toBeFocused();
    });
}

test("hourly intervals stay on one line on a phone", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const data = comparisonWithPlan(1);
    await mockHourlyComparison(page, "tr", "viewer", () => data);
    await page.goto(
        `${plantPath}/production/?view=comparison&start=${data.start_date}&end=${data.end_date}`,
    );
    const intervals = page.locator(".comparison-hours").getByRole("rowheader");
    await expect(intervals).toHaveCount(10);
    await expect(intervals.first()).toContainText("07:00–08:00");
    const onOneLine = await intervals.evaluateAll((cells) =>
        cells.map((cell) => {
            const [start, end] = cell.querySelectorAll("time");
            return (
                start?.getBoundingClientRect().top ===
                end?.getBoundingClientRect().top
            );
        }),
    );
    expect(onOneLine).toEqual(onOneLine.map(() => true));
});

test("an unlinked plant shows only Forecast in both partial months", async ({
    page,
}) => {
    const base = methodComparison();
    const dates = ["2026-10-31", "2026-11-01"] as const;
    const days = dates.map((date) => ({
        ...base.days![1]!,
        date,
        forecast_slot_at: null,
        hours: [comparisonHour(date, 11, 12, 10)],
    }));
    await mockHourlyComparison(page, "en", "viewer", () => ({
        ...base,
        start_date: dates[0],
        end_date: dates[1],
        forecast_error_total_mwh: 4,
        forecast_error_average_mwh: 2,
        forecast_error_share: 0.2,
        days,
        months: days.map(({ date }) => ({
            start_date: date,
            end_date: date,
            requested_days: 1,
            compared_days: 1,
            daylight_intervals: 1,
            compared_intervals: 1,
            forecast_error_share: 0.2,
            plan_error_share: null,
            plan_state: "none" as const,
            lower_error: null,
        })),
    }));
    await page.goto(
        `${plantPath}/production/?view=comparison&start=${dates[0]}&end=${dates[1]}`,
    );
    const months = page.locator(".comparison-months");
    await expect(months.getByRole("columnheader")).toHaveText([
        "Month",
        "Forecast",
    ]);
    await expect(months.getByRole("cell")).toHaveText(["20.0%", "20.0%"]);
});

test("comparison keeps the published forecast beside actual production", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
    await page.setViewportSize({ width: 390, height: 844 });
    await mockApi(page);
    await page.route("**/plants/21/performance/**", (route) =>
        route.fulfill({ json: methodComparison() }),
    );
    const comparison = await openComparison(page);
    const list = comparison.locator(".comparison-list-table");
    await expect(list.locator("tbody tr")).toHaveCount(2);
    await expect(list.getByRole("columnheader")).toHaveText([
        "Date",
        "Forecast",
    ]);
    await expect(
        list.getByRole("row", { name: /^11 Nov/ }).locator("th,td"),
    ).toHaveText(["11 Nov", "20.0%"]);
    await expect(
        comparison.getByText(
            /Daily error rate|Absolute error as % of production|Closest to actual of recent forecasts/,
        ),
    ).toHaveCount(0);
    await expect(
        comparison.getByRole("img", { name: "Absolute error by day" }),
    ).toHaveCount(0);
    await page.setViewportSize({ width: 1280, height: 900 });
    const tableBox = (await list.boundingBox())!;
    const dayBox = (await comparison.locator(".comparison-day").boundingBox())!;
    expect(dayBox.x).toBeGreaterThanOrEqual(tableBox.x + tableBox.width);
});

for (const language of ["en", "tr"] as const) {
    test(`the latest compared day and quick periods use the shown dates in ${language}`, async ({
        page,
    }) => {
        const tr = language === "tr";
        await page.clock.setFixedTime(new Date("2026-11-12T22:30:00Z"));
        await mockApi(page);
        if (tr)
            await page.route("**/api/session/", (route) =>
                route.fulfill({
                    json: { ...sessionIdentity(firstAccount), language },
                }),
            );
        const requests: string[] = [];
        const release = Promise.withResolvers<void>();
        await page.route("**/plants/21/performance/**", async (route) => {
            const query = new URL(route.request().url()).searchParams;
            requests.push(query.toString());
            const response = methodComparison();
            const single =
                !query.has("start_date") || query.has("forecast_time");
            if (!query.has("start_date")) await release.promise;
            return route.fulfill({
                json: {
                    ...response,
                    first_forecast_date: "2026-04-04",
                    start_date: query.get("start_date") ?? "2026-11-10",
                    end_date: query.get("end_date") ?? "2026-11-10",
                    forecast_time: query.get("forecast_time"),
                    ...(single && {
                        days: [
                            {
                                ...response.days![1]!,
                                date: "2026-11-10",
                                forecast_slot_at: "2026-11-09T06:50:00Z",
                            },
                        ],
                        requested_days: 1,
                        compared_days: 1,
                        compared_intervals: 1,
                    }),
                },
            });
        });
        await page.route("**/plants/21/performance/export/**", (route) =>
            route.fulfill({
                contentType:
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                body: "mock-workbook",
            }),
        );
        const comparison = await openComparison(
            page,
            tr
                ? { production: "Üretim", comparison: "Karşılaştırma" }
                : undefined,
        );
        const range = comparison.getByLabel(
            tr ? "Tarih aralığı" : "Date range",
            { exact: true },
        );
        const start = comparison.getByLabel(
            tr ? "Başlangıç tarihi" : "Start date",
        );
        const end = comparison.getByLabel(tr ? "Bitiş tarihi" : "End date");
        try {
            await expect.poll(() => requests).toEqual([""]);
            await range.selectOption("custom_range");
            await start.fill("2026-11-04");
            await end.fill("2026-11-09");
        } finally {
            release.resolve();
        }
        const date = comparison.locator(".comparison-day-heading h3");
        await expect(date).toHaveText(tr ? "10 Kasım 2026" : "10 Nov 2026");
        await expect(start).toHaveValue("2026-11-04");
        await expect(end).toHaveValue("2026-11-09");
        await comparison
            .getByRole("button", {
                name: tr ? "Vazgeç" : "Cancel",
                exact: true,
            })
            .click();
        const latest = tr ? "Karşılaştırılan son gün" : "Latest compared day";
        await expect(range.locator("option:checked")).toHaveText(latest);
        await expect(range.getByRole("option")).toHaveText(
            tr
                ? [
                      latest,
                      "Son 7 gün",
                      "Son 30 gün",
                      "Geçen ay",
                      "Tüm kayıt",
                      "Özel aralık",
                  ]
                : [
                      latest,
                      "Last 7 days",
                      "Last 30 days",
                      "Last month",
                      "Whole record",
                      "Custom range",
                  ],
        );
        await expect(start).toHaveCount(0);
        await expect(
            comparison.locator(".comparison-error-card tbody tr").first(),
        ).toContainText(tr ? "2,00" : "2.00");
        const download = comparison.getByRole("button", {
            name: tr ? "Excel indir" : "Download Excel",
            exact: true,
        });
        const exportRequest = page.waitForRequest((request) =>
            request.url().includes("/performance/export/"),
        );
        await download.click();
        expect(
            new URL((await exportRequest).url()).searchParams.toString(),
        ).toBe("start_date=2026-11-10&end_date=2026-11-10");
        await range.focus();
        await range.press("ArrowDown");
        await expect(range).toHaveValue("last_week");
        await expect(range).toBeFocused();
        await expect(page).toHaveURL(/start=2026-11-06&end=2026-11-12/);
        await expect
            .poll(() => requests.at(-1))
            .toBe("start_date=2026-11-06&end_date=2026-11-12");
        await range.selectOption("last_month");
        await expect
            .poll(() => requests.slice(-2))
            .toEqual([
                "start_date=2026-11-06&end_date=2026-11-12",
                "start_date=2026-10-14&end_date=2026-11-12",
            ]);
        await expect(
            comparison.getByRole("table", {
                name: tr
                    ? "14 Ekim 2026 – 12 Kasım 2026"
                    : "14 Oct 2026 – 12 Nov 2026",
                exact: true,
            }),
        ).toBeVisible();
        await page.reload();
        await expect(range).toHaveValue("last_month");
        await range.selectOption("last_week");
        await expect
            .poll(() => requests.at(-1))
            .toBe("start_date=2026-11-06&end_date=2026-11-12");
        await range.selectOption({ label: latest });
        await expect.poll(() => requests.at(-1)).toBe("");
        await expect(page).not.toHaveURL(/[?&](start|end)=/);
        await expect(date).toHaveText(tr ? "10 Kasım 2026" : "10 Nov 2026");
        await comparison
            .getByLabel(tr ? "Tahmin saati" : "Forecast time", { exact: true })
            .selectOption("08:50");
        await expect
            .poll(() => requests.at(-1))
            .toBe(
                "start_date=2026-11-10&end_date=2026-11-10&forecast_time=08%3A50",
            );
    });
}

for (const { record, name, now, first, start, end } of [
    {
        record: "a few weeks",
        name: "Whole record",
        now: "2026-11-12",
        first: "2026-10-20",
        start: "2026-10-20",
        end: "2026-11-11",
    },
    {
        record: "more than a year",
        name: "Last 12 months",
        now: "2026-11-12",
        first: "2025-02-03",
        start: "2025-11-12",
        end: "2026-11-11",
    },
    {
        record: "more than a year read on a leap day",
        name: "Last 12 months",
        now: "2028-02-29",
        first: "2026-04-04",
        start: "2027-03-01",
        end: "2028-02-28",
    },
    {
        record: "more than a year that crosses a leap day",
        name: "Last 12 months",
        now: "2028-11-12",
        first: "2026-04-04",
        start: "2027-11-12",
        end: "2028-11-11",
    },
])
    test(`the whole record of ${record} stays chosen and is the range of the file`, async ({
        page,
    }) => {
        await page.clock.setFixedTime(new Date(`${now}T12:00:00Z`));
        await mockApi(page);
        const requests: string[] = [];
        let held = Promise.withResolvers<void>();
        await page.route("**/plants/21/performance/**", async (route) => {
            const query = new URL(route.request().url()).searchParams;
            requests.push(query.toString());
            if (query.has("start_date")) await held.promise;
            const answered = methodComparison();
            return route.fulfill({
                json: {
                    ...answered,
                    first_forecast_date: first,
                    start_date: query.get("start_date") ?? answered.start_date,
                    end_date: query.get("end_date") ?? answered.end_date,
                },
            });
        });
        await page.route("**/plants/21/performance/export/**", (route) =>
            route.fulfill({
                contentType:
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                body: "mock-workbook",
            }),
        );
        await page.goto(`${plantPath}/production/?view=comparison`);
        const range = page.getByLabel("Date range", { exact: true });
        const chosen = range.locator("option:checked");
        const dates = `start_date=${start}&end_date=${end}`;
        await range.selectOption({ label: name });
        await expect.poll(() => requests).toEqual(["", dates]);
        await expect(chosen).toHaveText(name);
        held.resolve();
        const download = page.getByRole("button", {
            name: "Download Excel",
            exact: true,
        });
        await expect(download).toBeVisible();
        await expect(chosen).toHaveText(name);

        held = Promise.withResolvers<void>();
        await page.reload();
        await expect.poll(() => requests).toEqual(["", dates, dates]);
        await expect(chosen).toHaveText(name);
        held.resolve();
        const file = page.waitForRequest((request) =>
            request.url().includes("/performance/export/"),
        );
        await download.click();
        expect(new URL((await file).url()).searchParams.toString()).toBe(dates);
        await expect(chosen).toHaveText(name);
    });

test("a whole record as long as a ready range keeps the chosen name", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
    await mockApi(page);
    await page.route("**/plants/21/performance/**", (route) => {
        const query = new URL(route.request().url()).searchParams;
        const answered = methodComparison();
        return route.fulfill({
            json: {
                ...answered,
                first_forecast_date: "2026-10-13",
                start_date: query.get("start_date") ?? answered.start_date,
                end_date: query.get("end_date") ?? answered.end_date,
            },
        });
    });
    await page.goto(`${plantPath}/production/?view=comparison`);
    const range = page.getByLabel("Date range", { exact: true });
    await range.selectOption("last_month");
    await expect(page).toHaveURL(/start=2026-10-13&end=2026-11-11/);
    await range.selectOption("whole_record");
    await expect(page).toHaveURL(/whole=1/);
    await expect(range).toHaveValue("whole_record");
    await page.reload();
    await expect(page.locator(".comparison-results")).toBeVisible();
    await expect(range).toHaveValue("whole_record");
    await range.selectOption("last_month");
    await expect(page).not.toHaveURL(/whole=1/);
    await expect(range).toHaveValue("last_month");
    await page.reload();
    await expect(page.locator(".comparison-results")).toBeVisible();
    await expect(range).toHaveValue("last_month");
});

for (const { record, first } of [
    { record: "no past forecasts", first: null },
    {
        record: "a first forecast after the page's yesterday",
        first: "2026-11-12",
    },
])
    test(`a plant with ${record} is not offered a whole record`, async ({
        page,
    }) => {
        await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
        await mockApi(page);
        await page.route("**/plants/21/performance/**", (route) =>
            route.fulfill({
                json: { ...methodComparison(), first_forecast_date: first },
            }),
        );
        await page.goto(`${plantPath}/production/?view=comparison`);
        await expect(page.locator(".comparison-results")).toBeVisible();
        await expect(
            page.getByLabel("Date range", { exact: true }).getByRole("option"),
        ).toHaveText([
            "Latest compared day",
            "Last 7 days",
            "Last 30 days",
            "Last month",
            "Custom range",
        ]);
    });

test("a one-year custom period paginates the daily table without hiding forecast-only days", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
    await page.setViewportSize({ width: 390, height: 844 });
    await mockApi(page);
    const baseline = methodComparison();
    const start = "2024-02-29";
    const end = "2025-02-28";
    await page.route("**/plants/21/performance/**", (route) => {
        if (
            new URL(route.request().url()).searchParams.get("start_date") !==
            start
        )
            return route.fulfill({ json: baseline });
        const days = Array.from({ length: 366 }, (_, index): PerformanceDay => {
            const d = new Date(Date.UTC(2024, 1, 29 + index))
                .toISOString()
                .slice(0, 10);
            if (index === 0) {
                return {
                    ...missingPerformanceDay(d, "incomplete_or_invalid_day"),
                    forecast_slot_at: "2024-02-28T06:00:00Z",
                    hours: [comparisonHour(d, 10, 12, null, { scored: false })],
                };
            }
            if (index === 1) {
                return missingPerformanceDay(d, "forecast_not_available");
            }
            return {
                ...baseline.days![1]!,
                date: d,
                forecast_slot_at: null,
                hours: [comparisonHour(d, 11, 12, 10)],
            };
        });
        return route.fulfill({
            json: {
                ...baseline,
                start_date: start,
                end_date: end,
                days,
                compared_days: 364,
                compared_intervals: 364,
                requested_days: 366,
            },
        });
    });
    await page.goto(`${plantPath}/production/?view=comparison`);
    await page.locator(".comparison-disclosure").click();
    const range = page.getByLabel("Date range", { exact: true });
    await range.selectOption("custom_range");
    await expect(range).toHaveValue("custom_range");
    await page.getByLabel("Start date").fill(start);
    await page.getByLabel("End date").fill("2025-03-01");
    await page.getByRole("button", { name: "Show", exact: true }).click();
    await expect(page.getByLabel("End date")).toHaveAttribute(
        "aria-invalid",
        "true",
    );
    await page.getByLabel("End date").fill(end);
    await page.getByRole("button", { name: "Show", exact: true }).click();
    await expect(page).toHaveURL(new RegExp(`start=${start}&end=${end}`));
    const table = page.getByRole("table", {
        name: "29 Feb 2024 – 28 Feb 2025",
    });
    await expect(table.getByRole("row")).toHaveCount(31);
    await expect(table.locator("tbody tr").first()).toContainText(
        "28 Feb 2025",
    );
    const next = page.getByRole("button", { name: "Next page" });
    await next.press("Enter");
    await expect(next).toBeFocused();
    await expect(
        page.getByRole("status").filter({ hasText: "Days 31–60 of 366" }),
    ).toBeVisible();

    // Open forecast-only day directly -> phone displays ComparisonDay with forecast time; Back reveals table with inline reasons.
    await page.goto(
        `${plantPath}/production/?view=comparison&start=${start}&end=${end}&day=${start}`,
    );
    await expect(page.locator(".comparison-timestamps")).toContainText(
        "28 Feb 2024, 09:00",
    );
    await page
        .getByRole("button", { name: "Back to days", exact: true })
        .click();
    const forecastOnly = table.getByRole("row", { name: /^29 Feb 2024/ });
    await expect(forecastOnly.locator("th,td")).toHaveText([
        "29 Feb 2024",
        "Production missing",
    ]);
    await expect(
        table.getByRole("row", { name: /^1 Mar 2024/ }).locator("th,td"),
    ).toHaveText(["1 Mar 2024", "No forecast"]);
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(390);
    expect(await accessibilityViolations(page)).toEqual([]);
});

test("Excel uses the shown range and chosen update time and can retry without moving focus", async ({
    page,
}) => {
    await mockHourlyComparison(page, "tr", "viewer");
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: {
                ...sessionIdentity(firstAccount),
                language: "tr",
                session_tag: firstAccount.tag,
            },
        }),
    );
    const release = Promise.withResolvers<void>();
    let accesses = 0;
    const permission = "Bu santrale erişim izniniz yok.";
    const filename =
        "pyracast-east_array-2026-11-09-2026-11-11-karsilastirma.xlsx";
    const payload = Buffer.from("mock-workbook");
    await page.route("**/plants/21/performance/export/**", async (route) => {
        accesses++;
        const request = route.request();
        expect(new URL(request.url()).searchParams.toString()).toBe(
            "start_date=2026-11-09&end_date=2026-11-11&forecast_time=08%3A50",
        );
        expect(request.headers()["accept-language"]).toBe("tr");
        expect(request.headers()["x-session-tag"]).toBe(firstAccount.tag);
        if (accesses === 1) {
            await release.promise;
            return route.fulfill({
                contentType: "text/html",
                body: "<p>Invalid response</p>",
            });
        }
        if (accesses === 2)
            return route.fulfill({
                status: 403,
                json: errorBody("permission_denied", permission),
            });
        if (accesses === 3) return route.abort("internetdisconnected");
        return route.fulfill({
            contentType:
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers: {
                "Content-Disposition": `attachment; filename="${filename}"`,
            },
            body: payload,
        });
    });
    await page.setViewportSize({ width: 1280, height: 844 });
    await page.goto(
        `${plantPath}/production/?view=comparison&start=2026-11-09&end=2026-11-11&time=08%3A50&day=2026-11-10`,
    );
    const button = page.getByRole("button", {
        name: "Excel indir",
        exact: true,
    });
    await expect(button).toBeVisible();
    const result = page.locator(".comparison-result-bar");
    const position = await result.boundingBox();
    await button.press("Enter");
    await expect(button).toBeFocused();
    await expect(button).toHaveAttribute("aria-disabled", "true");
    await expect(
        page
            .getByRole("status")
            .filter({ hasText: "Excel dosyası hazırlanıyor…" }),
    ).toHaveText("Excel dosyası hazırlanıyor…");
    expect(await result.boundingBox()).toEqual(position);
    await button.press("Enter");
    release.resolve();
    const error = page.getByRole("main").getByRole("alert");
    await expect(error).toHaveText("Bir sorun oluştu. Tekrar deneyin.");
    await expect(error).toBeVisible();
    expect(accesses).toBe(1);
    await expect(button).toBeFocused();

    await button.press("Enter");
    await expect(error).toHaveText(permission);
    await expect(button).toBeFocused();
    await button.press("Space");
    await expect(error).toHaveText(
        "Pyracast'e ulaşılamadı. Bağlantınızı kontrol edip tekrar deneyin.",
    );
    await expect(button).toBeFocused();

    const download = page.waitForEvent("download");
    await button.press("Enter");
    const file = await download;
    expect(file.suggestedFilename()).toBe(filename);
    expect(await readFile(await file.path())).toEqual(payload);
    await expect(
        page
            .getByRole("status")
            .filter({ hasText: "Excel dosyası indirilmeye başladı." }),
    ).toHaveText("Excel dosyası indirilmeye başladı.");
    expect(await result.boundingBox()).toEqual(position);
    await expect(error).toBeEmpty();
    await expect(button).toBeEnabled();
    await expect(button).toBeFocused();
    await page.clock.runFor(1_000);
});

test("available forecast days and inline reasons appear in one table without days-not-compared", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-11T12:00:00Z"));
    await page.setViewportSize({ width: 320, height: 844 });
    await mockApi(page);
    let query = "";
    await page.route("**/plants/21/performance/**", async (route) => {
        query = new URL(route.request().url()).search;
        await route.fulfill({
            json: answer("PerformanceOutput", {
                start_date: "2026-10-12",
                end_date: "2026-11-10",
                comparison_interval_minutes: 60,
                requested_days: 30,
                compared_days: 8,
                compared_intervals: 8,
                plan_state: "none",
                all_provisional: true,
                evidence: comparisonEvidence("all"),
                forecast_error_total_mwh: 16,
                forecast_error_average_mwh: 2,
                plan_error_total_mwh: null,
                plan_error_average_mwh: null,
                lower_error: null,
                days: Array.from({ length: 30 }, (_, index): PerformanceDay => {
                    const d = day(index);
                    if (index < 22) {
                        return missingPerformanceDay(
                            d,
                            index === 0
                                ? "invalid_forecast_data"
                                : "forecast_not_available",
                        );
                    }
                    return {
                        date: d,
                        reason: null,
                        forecast_slot_at: "2026-11-09T06:00:00Z",
                        provisional_production: "all",
                        evidence: comparisonEvidence("all"),
                        plan_state: "none",
                        compared_intervals: 1,
                        forecast_error_total_mwh: 2,
                        forecast_error_average_mwh: 2,
                        plan_error_total_mwh: null,
                        plan_error_average_mwh: null,
                        lower_error: null,
                        hours: [
                            comparisonHour(d, 11, 12, 10, {
                                provisional: true,
                            }),
                        ],
                    };
                }),
            }),
        });
    });
    const comparison = await openComparison(page);
    await expect(
        comparison.locator(".comparison-list-table").getByRole("row"),
    ).toHaveCount(31);
    expect(query).toBe("");
    await page.locator(".comparison-disclosure").click();
    await comparison
        .getByLabel("Date range", { exact: true })
        .selectOption("last_month");
    await expect
        .poll(() => query)
        .toBe("?start_date=2026-10-12&end_date=2026-11-10");
    await expect(comparison.getByText("Advanced", { exact: true })).toHaveCount(
        0,
    );
    await expect(
        comparison.getByRole("heading", {
            level: 3,
            name: "Hourly error (MWh)",
            exact: true,
        }),
    ).toBeVisible();
    await expect(comparison.getByText(/Days not compared/)).toHaveCount(0);
    await expect(comparison.locator(".comparison-coverage")).toHaveText(
        "8 of 30 days · 8 hours · Provisional output",
    );
    await expect(
        comparison.getByRole("rowheader").filter({
            hasText: /^\d{1,2} (?:Oct|Nov)\s*Provisional$/,
        }),
    ).toHaveCount(0);
    await expect(
        comparison.locator(".comparison-list-table tbody"),
    ).toContainText("Data unusable");
    await expect(
        comparison.locator(".comparison-list-table tbody"),
    ).toContainText("No forecast");
    await page.locator(".comparison-disclosure").click();
    await comparison
        .getByLabel("Date range", { exact: true })
        .selectOption("custom_range");
    await expect(
        comparison.getByLabel("Start date"),
    ).toHaveAccessibleDescription("Up to one year. 12 October 2026");
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(320);
    expect(await accessibilityViolations(page)).toEqual([]);
    await comparison.getByLabel("Start date").fill("2026-10-22");
    await comparison.getByRole("button", { name: "Show", exact: true }).click();
    await expect
        .poll(() => new URLSearchParams(query).get("start_date"))
        .toBe("2026-10-22");
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(320);
});

test("the two dates and the button sit on one line with the range's limit under them", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1280, height: 900 });
    await mockApi(page);
    const comparison = await openComparison(page);
    await comparison
        .getByLabel("Date range", { exact: true })
        .selectOption("custom_range");
    const start = comparison.getByLabel("Start date");
    const end = comparison.getByLabel("End date");
    const limit = comparison.getByText("Up to one year.", { exact: true });
    await expect(start).toHaveAccessibleDescription(
        "Up to one year. 1 January 2026",
    );
    await expect(end).toHaveAccessibleDescription(
        "Up to one year. 1 January 2026",
    );
    await expect(limit).toHaveCount(1);

    const box = async (element: Locator) => (await element.boundingBox())!;
    const bottom = async (element: Locator) => {
        const { y, height } = await box(element);
        return y + height;
    };
    const show = comparison.getByRole("button", { name: "Show", exact: true });
    const line = await bottom(start);
    expect(await bottom(end)).toBeCloseTo(line, 0);
    expect(await bottom(show)).toBeCloseTo(line, 0);
    expect((await box(limit)).y).toBeGreaterThanOrEqual(line);
});

test("a range with measured production and no forecast offers Excel and shows one uniform reason notice", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/plants/21/performance/**", async (route) => {
        await route.fulfill({
            json: answer("PerformanceOutput", {
                start_date: "2026-10-12",
                end_date: "2026-11-10",
                comparison_interval_minutes: 60,
                requested_days: 30,
                compared_days: 0,
                compared_intervals: 0,
                plan_state: "none",
                all_provisional: false,
                forecast_error_total_mwh: null,
                forecast_error_average_mwh: null,
                plan_error_total_mwh: null,
                plan_error_average_mwh: null,
                lower_error: null,
                days: Array.from(
                    { length: 30 },
                    (_, index): PerformanceDay => ({
                        ...missingPerformanceDay(
                            day(index),
                            "forecast_not_available",
                        ),
                        hours: [
                            comparisonHour(day(index), 11, null, 20, {
                                scored: false,
                            }),
                        ],
                    }),
                ),
            }),
        });
    });
    const comparison = await openComparison(page);
    await expect(comparison.locator(".comparison-score")).toHaveCount(0);
    await expect(
        comparison.getByRole("button", { name: "Download Excel", exact: true }),
    ).toBeVisible();
    await expect(comparison.locator(".comparison-list-table")).toHaveCount(0);
    await expect(comparison.locator(".notice")).toHaveText("No forecast");
    await expect(comparison.getByText(/^Days not compared\b/)).toHaveCount(0);
});

test("the comparison toolbar aligns on desktop and wraps inside a narrow phone", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
    await mockApi(page);
    await page.route("**/plants/21/performance/**", (route) =>
        route.fulfill({
            json: { ...methodComparison(), forecast_times: ["09:50", "08:50"] },
        }),
    );
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto(`${plantPath}/production/?view=comparison`);
    const range = page.getByLabel("Date range", { exact: true });
    const time = page.getByLabel("Forecast time", { exact: true });
    const download = page.getByRole("button", {
        name: "Download Excel",
        exact: true,
    });
    await expect(download).toBeVisible();
    const desktop = await Promise.all(
        [range, time, download].map((control) => control.boundingBox()),
    );
    const [desktopRange, desktopTime, desktopDownload] = desktop;
    expect(desktopRange!.x + desktopRange!.width).toBeLessThanOrEqual(
        desktopTime!.x,
    );
    expect(desktopTime!.x + desktopTime!.width).toBeLessThanOrEqual(
        desktopDownload!.x,
    );
    expect(desktopRange!.y + desktopRange!.height).toBeCloseTo(
        desktopTime!.y + desktopTime!.height,
        0,
    );
    expect(desktopTime!.y + desktopTime!.height).toBeCloseTo(
        desktopDownload!.y + desktopDownload!.height,
        0,
    );

    await page.setViewportSize({ width: 320, height: 844 });
    const disclosure = page.getByRole("button", {
        name: /Period and forecast/,
    });
    await expect(range).toBeHidden();
    const [filters, excel] = await Promise.all([
        disclosure.boundingBox(),
        download.boundingBox(),
    ]);
    expect(filters!.x + filters!.width).toBeLessThanOrEqual(excel!.x);
    await disclosure.press("Enter");
    await expect(range).toBeVisible();
    await time.press("Escape");
    await expect(disclosure).toBeFocused();
    await expect(time).toBeHidden();
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBe(320);
});

test("a long Turkish date range and its editor fit a narrow phone", async ({
    page,
}) => {
    await page.setViewportSize({ width: 320, height: 844 });
    await mockHourlyComparison(page, "tr", "viewer", () => ({
        ...hourlyComparison(),
        start_date: "2025-12-31",
        end_date: "2026-09-30",
        forecast_times: [],
        days: [
            {
                ...missingPerformanceDay("2026-09-30"),
                hours: [
                    comparisonHour("2026-09-30", 11, 12, null, {
                        scored: false,
                    }),
                ],
            },
        ],
        compared_days: 0,
        compared_intervals: 0,
        forecast_error_total_mwh: null,
        forecast_error_average_mwh: null,
        requested_days: 274,
    }));
    await page.goto(
        `${plantPath}/production/?view=comparison&start=2025-12-31&end=2026-09-30`,
    );
    const disclosure = page.getByRole("button", {
        name: /Tarih aralığı · 31 Ara 2025/,
    });
    await expect(disclosure).not.toContainText("Otomatik");
    await disclosure.click();
    const range = page.getByRole("combobox", {
        name: "Tarih aralığı",
        exact: true,
    });
    await expect(range.locator("option:checked")).toHaveText(
        "31 Ara 2025 – 30 Eyl 2026",
    );
    const download = page.getByRole("button", {
        name: "Excel indir",
        exact: true,
    });
    await expect(download).toBeVisible();
    const rangeBox = (await range.boundingBox())!;
    const downloadBox = (await download.boundingBox())!;
    expect(downloadBox.y + downloadBox.height).toBeLessThanOrEqual(rangeBox.y);
    expect(rangeBox.x + rangeBox.width).toBeCloseTo(
        downloadBox.x + downloadBox.width,
        0,
    );
    await range.selectOption("custom_range");
    const start = page.getByLabel("Başlangıç tarihi", { exact: true });
    const end = page.getByLabel("Bitiş tarihi", { exact: true });
    await expect(start).toHaveValue("2025-12-31");
    await expect(end).toHaveValue("2026-09-30");
    const startBox = (await start.boundingBox())!;
    const endBox = (await end.boundingBox())!;
    expect(startBox.y + startBox.height).toBeLessThanOrEqual(endBox.y);
    for (const box of [startBox, endBox]) {
        expect(box.x).toBeGreaterThanOrEqual(0);
        expect(box.x + box.width).toBeLessThanOrEqual(320);
    }
    await page.getByRole("button", { name: "Göster", exact: true }).click();
    await expect(page.locator(".comparison-range select")).toHaveValue(
        "applied_custom",
    );
    await expect(disclosure).toBeFocused();
    await expect(start).toBeHidden();
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBe(320);
});

test("the forecast time select stands beside the date and fills its row on a phone", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
    await mockApi(page);
    await page.route("**/plants/21/forecast/**", (route) => {
        const forecast = publishedForecast(60);
        const options = forecast.selection!.options!;
        return route.fulfill({
            json: {
                ...forecast,
                selection: {
                    ...forecast.selection,
                    options: [...options, { ...options[0], forecast_id: 2 }],
                },
            },
        });
    });
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto(`${plantPath}/forecast/?date=2026-11-11`);
    const date = page.getByLabel("Day", { exact: true });
    const select = page.getByLabel("Forecast time", { exact: true });
    await expect(select).toBeVisible();
    expect((await select.boundingBox())!.y).toBeCloseTo(
        (await date.boundingBox())!.y,
        0,
    );
    await page.setViewportSize({ width: 390, height: 844 });
    const row = await page.locator(".forecast-controls").boundingBox();
    expect((await select.boundingBox())!.width).toBeCloseTo(row!.width, 0);
});

test("a failed refresh on return keeps the comparison until a retry loads it", async ({
    page,
}) => {
    const hours = hourlyComparison().days.find(
        ({ date }) => date === "2026-11-10",
    )!.hours;
    await page.clock.install({ time: new Date("2026-11-11T12:00:00Z") });
    await page.setViewportSize({ width: 1280, height: 844 });
    await mockApi(page);
    let unavailable = false;
    await page.route("**/plants/21/performance/**", (route) =>
        unavailable
            ? route.fulfill({
                  status: 503,
                  json: errorBody("busy", "Comparison service is busy."),
              })
            : route.fulfill({
                  json: answer("PerformanceOutput", {
                      start_date: "2026-11-09",
                      end_date: "2026-11-10",
                      comparison_interval_minutes: 60,
                      requested_days: 2,
                      compared_days: 1,
                      compared_intervals: 3,
                      plan_state: "none",
                      all_provisional: false,
                      forecast_error_total_mwh: 10.5,
                      forecast_error_average_mwh: 3.5,
                      plan_error_total_mwh: null,
                      plan_error_average_mwh: null,
                      lower_error: null,
                      days: [
                          missingPerformanceDay(
                              "2026-11-09",
                              "forecast_not_available",
                          ),
                          {
                              date: "2026-11-10",
                              reason: null,
                              forecast_slot_at: "2026-11-09T06:00:00Z",
                              provisional_production: "none",
                              plan_state: "none",
                              compared_intervals: 3,
                              forecast_error_total_mwh: 10.5,
                              forecast_error_average_mwh: 3.5,
                              plan_error_total_mwh: null,
                              plan_error_average_mwh: null,
                              lower_error: null,
                              hours,
                          },
                      ],
                  }),
              }),
    );
    await openComparison(page);
    const missingRow = page.locator(".comparison-list-table tbody tr").nth(1);
    const hourly = page.getByRole("table", { name: /^10 Nov 2026/ });
    const download = page.getByRole("button", {
        name: "Download Excel",
        exact: true,
    });
    await expect(missingRow).toContainText("No forecast");
    await expect(hourly).toBeVisible();
    await expect(hourly.locator("tbody tr")).toHaveCount(3);
    await expect(download).toBeVisible();
    await page.clock.runFor(5_000);
    unavailable = true;
    const failed = page.waitForResponse(
        (response) =>
            response.url().includes("/performance/") &&
            response.status() === 503,
    );
    await page.evaluate(() =>
        document.dispatchEvent(
            new Event("visibilitychange", { bubbles: true }),
        ),
    );
    await failed;
    const notice = page
        .getByRole("alert")
        .filter({ hasText: "Could not refresh" });
    await expect(notice).toContainText("Comparison service is busy.");
    await expect(missingRow).toContainText("No forecast");
    await expect(hourly).toBeVisible();
    await expect(hourly.locator("tbody tr")).toHaveCount(3);
    await expect(download).toBeVisible();
    unavailable = false;
    await notice
        .getByRole("button", { name: "Try again", exact: true })
        .click();
    await expect(notice).toHaveCount(0);
    await expect(missingRow).toContainText("No forecast");
});

test("a provisional day before final ones is marked beside its date", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-11T12:00:00Z"));
    await mockApi(page);
    await page.route("**/plants/21/performance/**", (route) =>
        route.fulfill({
            json: answer("PerformanceOutput", {
                start_date: "2026-11-09",
                end_date: "2026-11-10",
                comparison_interval_minutes: 60,
                requested_days: 2,
                compared_days: 2,
                compared_intervals: 2,
                plan_state: "none",
                all_provisional: false,
                forecast_error_total_mwh: 2,
                forecast_error_average_mwh: 1,
                plan_error_total_mwh: null,
                plan_error_average_mwh: null,
                lower_error: null,
                evidence: comparisonEvidence("some"),
                days: ["2026-11-09", "2026-11-10"].map(
                    (d, index): PerformanceDay => ({
                        date: d,
                        reason: null,
                        forecast_slot_at: "2026-11-08T06:00:00Z",
                        provisional_production: index === 0 ? "all" : "none",
                        evidence: comparisonEvidence(
                            index === 0 ? "all" : "none",
                        ),
                        plan_state: "none",
                        compared_intervals: 1,
                        forecast_error_total_mwh: 1,
                        forecast_error_average_mwh: 1,
                        plan_error_total_mwh: null,
                        plan_error_average_mwh: null,
                        lower_error: null,
                        hours: [
                            comparisonHour(d, 11, 9, 10, {
                                provisional: index === 0,
                            }),
                        ],
                    }),
                ),
            }),
        }),
    );
    const comparison = await openComparison(page);
    await expect(
        comparison.getByRole("heading", {
            level: 3,
            name: "Hourly error (MWh)",
            exact: true,
        }),
    ).toBeVisible();
    await expect(comparison.getByText(/^Days not compared\b/)).toHaveCount(0);
    await expect(
        comparison.getByRole("table", {
            name: "9 Nov 2026 – 10 Nov 2026",
        }),
    ).toBeVisible();
    for (const name of ["Date", "Forecast"])
        await expect(
            comparison
                .locator(".comparison-list-table")
                .getByRole("columnheader", { name, exact: true }),
        ).toBeVisible();
    await expect(
        comparison.locator(".comparison-list-table").getByRole("rowheader"),
    ).toHaveText(["10 Nov", "9 Nov Provisional"]);
    await expect(comparison.locator(".comparison-coverage")).toHaveText(
        "2 days · 2 hours · Partly provisional output",
    );
});

test("a range with no usable production shows its reason once", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/plants/21/performance/**", (route) =>
        route.fulfill({
            json: answer("PerformanceOutput", {
                start_date: "2026-10-12",
                end_date: "2026-11-10",
                comparison_interval_minutes: 60,
                requested_days: 30,
                compared_days: 0,
                compared_intervals: 0,
                plan_state: "none",
                all_provisional: false,
                forecast_error_total_mwh: null,
                forecast_error_average_mwh: null,
                plan_error_total_mwh: null,
                plan_error_average_mwh: null,
                lower_error: null,
                days: Array.from({ length: 30 }, (_, index) =>
                    missingPerformanceDay(day(index)),
                ),
            }),
        }),
    );
    const comparison = await openComparison(page);
    await expect(comparison.locator(".notice")).toHaveText([
        "Production missing",
    ]);
    await expect(comparison.getByRole("table")).toHaveCount(0);
    await expect(comparison.locator(".comparison-score")).toHaveCount(0);
    await expect(
        comparison.getByRole("button", { name: "Download Excel", exact: true }),
    ).toHaveCount(0);
    await expect(comparison.getByText(/^Days not compared\b/)).toHaveCount(0);
});

test("uncompared days with mixed reasons show inline reasons in the Days table", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/plants/21/performance/**", (route) =>
        route.fulfill({
            json: answer("PerformanceOutput", {
                start_date: day(0),
                end_date: day(29),
                comparison_interval_minutes: 60,
                requested_days: 30,
                compared_days: 0,
                compared_intervals: 0,
                plan_state: "none",
                all_provisional: false,
                forecast_error_total_mwh: null,
                forecast_error_average_mwh: null,
                plan_error_total_mwh: null,
                plan_error_average_mwh: null,
                lower_error: null,
                days: Array.from({ length: 30 }, (_, index): PerformanceDay =>
                    missingPerformanceDay(
                        day(index),
                        index === 0
                            ? "forecast_not_available"
                            : "incomplete_or_invalid_day",
                    ),
                ),
            }),
        }),
    );
    const comparison = await openComparison(page);
    await expect(comparison.locator(".notice")).toHaveCount(0);
    await expect(
        comparison.locator(".comparison-list-table tbody tr").first(),
    ).toContainText("Production missing");
    await expect(
        comparison.locator(".comparison-list-table tbody tr").last(),
    ).toContainText("No forecast");
});

test("one compared hour leads the results and can be downloaded", async ({
    page,
}) => {
    const data = hourlyComparison();
    const date = methodDate;
    await mockHourlyComparison(page, "en", "viewer", () => ({
        ...data,
        start_date: date,
        end_date: date,
        requested_days: 1,
        compared_days: 1,
        compared_intervals: 1,
        forecast_error_total_mwh: 1,
        forecast_error_average_mwh: 1,
        days: [
            {
                ...missingPerformanceDay(date),
                reason: null,
                compared_intervals: 1,
                forecast_error_total_mwh: 1,
                forecast_error_average_mwh: 1,
                hours: [data.days.at(-1)!.hours[1]!],
            },
        ],
    }));
    await page.goto(
        `${plantPath}/production/?view=comparison&start=${date}&end=${date}`,
    );
    await expect(page.locator(".comparison-score")).toContainText(
        "Hourly error (MWh)",
    );
    await expect(
        page.getByRole("button", { name: "Download Excel", exact: true }),
    ).toBeVisible();
});

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";
    const reasons = {
        forecast_not_available: tr ? "Tahmin yok" : "No forecast",
        no_forecast_at_time: tr
            ? "Bu saatte tahmin yok"
            : "No forecast at this time",
        no_forecast_before_1530: tr
            ? "15:30 öncesi tahmin yok"
            : "No forecast before 15:30",
        incomplete_or_invalid_day: tr ? "Üretim eksik" : "Production missing",
        production_not_in_yet: tr
            ? "Üretim henüz gelmedi"
            : "Production not in yet",
        invalid_forecast_data: tr ? "Veri kullanılamıyor" : "Data unusable",
        forecast_updating: tr ? "Tahmin güncelleniyor" : "Forecast updating",
    } as const;
    for (const reason of Object.keys(reasons) as (keyof typeof reasons)[]) {
        test(`comparison shows the reason for ${reason} once in ${language}`, async ({
            page,
        }) => {
            const date = "2026-11-09";
            await mockHourlyComparison(page, language, "viewer", () => ({
                ...hourlyComparison(),
                start_date: date,
                end_date: date,
                requested_days: 1,
                compared_days: 0,
                compared_intervals: 0,
                forecast_error_total_mwh: null,
                forecast_error_average_mwh: null,
                days: [missingPerformanceDay(date, reason)],
            }));
            const query =
                reason === "no_forecast_at_time" ? "&time=09%3A50" : "";
            await page.goto(
                `${plantPath}/production/?view=comparison&start=${date}&end=${date}${query}`,
            );
            await expect(page.locator(".notice")).toHaveText([reasons[reason]]);
        });
    }
}

test("forecast explains the issued basis while comparison omits basis lines and identifies a fallback download", async ({
    page,
}) => {
    const { routeHourlyForecast, retrospectiveForecast, retrospectiveDate } =
        await import("./support/forecast-series");
    const basis = {
        panel_capacity_mwp: 90,
        limit_mw: 70,
        limit_kind: "export_limit" as const,
        measurement_basis: "net_export" as const,
        history_from: "2025-01-01",
        history_through: "2026-10-31",
        meter_days: 28,
        simulated: false,
        configuration_assumed: null,
    };
    for (const language of ["en", "tr"] as const) {
        const data = comparisonWithPlan(1);
        const tr = language === "tr";
        const limit = tr
            ? "Şebekeye veriş sınırı: 70 MW"
            : "Grid export limit: 70 MW";
        await mockHourlyComparison(page, language, "viewer", () => data);
        await page.route("**/plants/21/performance/export/**", (route) =>
            route.fulfill({
                contentType:
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                body: Buffer.from("workbook"),
            }),
        );
        await page.goto(
            `${plantPath}/production/?view=comparison&start=${data.start_date}&end=${data.end_date}`,
        );
        await expect(page.getByText(limit, { exact: false })).toHaveCount(0);
        const download = page.waitForEvent("download");
        await page
            .getByRole("button", {
                name: tr ? "Excel indir" : "Download Excel",
                exact: true,
            })
            .click();
        expect((await download).suggestedFilename()).toBe(
            `pyracast-w1-sunfield-energy-p11-east-array-${data.start_date}-${data.end_date}-${tr ? "karsilastirma" : "comparison"}.xlsx`,
        );
        const assumed_state = {
            panels_mwp: 90,
            whole_plant: true,
            stations_in_service: null,
            station_count: null,
            since: null,
        };
        const past = retrospectiveForecast(retrospectiveDate, 60);
        await routeHourlyForecast(page, (query) =>
            query.get("date") === retrospectiveDate
                ? {
                      ...past,
                      retrospective: {
                          ...past.retrospective,
                          assumed_state,
                          forecast_basis: {
                              ...basis,
                              simulated: true,
                              configuration_assumed: true,
                          },
                      },
                  }
                : {
                      ...publishedForecast(60),
                      assumed_state,
                      forecast_basis: basis,
                  },
        );
        for (const date of [methodDate, retrospectiveDate]) {
            await page.goto(`${plantPath}/forecast/?date=${date}`);
            await expect(
                page.getByRole("heading", {
                    level: 2,
                    name: tr ? "Üretim tahmini" : "Production forecast",
                }),
            ).toBeVisible();
            await expect(page.getByText(limit, { exact: false })).toHaveCount(
                0,
            );
            expect(
                (await page.locator("main").innerText()).match(/90\s*MWp/g),
            ).toBeNull();
        }
    }
});

test("a stopped whole plant shows capacity once on Forecast", async ({
    page,
}) => {
    const { routeHourlyForecast } = await import("./support/forecast-series");
    const basis = {
        panel_capacity_mwp: 90,
        limit_mw: 70,
        limit_kind: "inverter_capacity" as const,
        measurement_basis: "ac_generation" as const,
        history_from: "2025-01-01",
        history_through: null,
        meter_days: null,
        simulated: false,
        configuration_assumed: null,
    };
    const forecast = publishedForecast(60);
    await mockApi(page);
    await routeHourlyForecast(page, () => ({
        ...forecast,
        forecast_basis: basis,
        assumed_state: {
            panels_mwp: 90,
            whole_plant: true,
            station_count: 1,
            stations_in_service: 1,
            since: "2026-09-01",
        },
        outage_scenario: {
            status: "estimated",
            incidents: [],
            result: {
                ...forecast.result,
                energy_mwh: 0,
                intervals: forecast.result!.intervals!.map((row) => ({
                    ...row,
                    mean_power_mw: 0,
                    energy_mwh: 0,
                })),
            },
        },
        other_figure: { assumption: "no_outage", result: forecast.result },
    }));
    await page.goto(`${plantPath}/forecast/?date=${methodDate}`);
    await expect(page.getByText(/In service:|Assumes:/)).toHaveCount(0);
    await expect(
        page.getByText(/Inverter capacity:|History from:/),
    ).toHaveCount(0);
    await expect(page.locator(".day-total")).toHaveCount(2);
    await expect(page.locator(".day-total > span")).toHaveText([
        "Forecast",
        "Without an outage",
    ]);
});

test("approval landing opens Comparison when scored history exists and Back does not loop", async ({
    page,
}) => {
    let performanceReads = 0;
    const data = comparisonWithPlan(1);
    await mockHourlyComparison(page, "en", "admin", () => {
        performanceReads += 1;
        return data;
    });
    await page.goto("/app/w/1/");
    await expect(
        page.getByRole("link", { name: /East array|Antalya solar park/ }),
    ).toBeVisible();
    await page.goto(`${plantPath}/forecast/?from=approval`);
    await expect(
        page.getByRole("heading", { name: "Comparison", exact: true }),
    ).toBeVisible();
    expect(new URL(page.url()).pathname).toBe(`${plantPath}/production/`);
    expect(new URL(page.url()).searchParams.get("view")).toBe("comparison");
    expect(new URL(page.url()).searchParams.has("from")).toBe(false);
    expect(performanceReads).toBe(1);

    await page.goBack();
    await expect(
        page.getByRole("link", { name: /East array|Antalya solar park/ }),
    ).toBeVisible();
    expect(new URL(page.url()).pathname).toBe("/app/w/1/");
});

test("approval landing falls back to Forecast when no compared intervals exist or API fails", async ({
    page,
}) => {
    const empty = {
        ...hourlyComparison(),
        compared_days: 0,
        compared_intervals: 0,
        plan_state: "none" as const,
        forecast_error_total_mwh: null,
        forecast_error_average_mwh: null,
        forecast_error_share: null,
        days: [missingPerformanceDay(methodDate)],
    };
    await mockHourlyComparison(page, "en", "admin", () => empty);
    await page.goto(`${plantPath}/forecast/?from=approval`);
    await expect(
        page.getByRole("heading", { level: 2, name: "Production forecast" }),
    ).toBeVisible();
    expect(new URL(page.url()).pathname).toBe(`${plantPath}/forecast/`);
    expect(new URL(page.url()).searchParams.has("from")).toBe(false);

    await page.route("**/performance/**", (route) =>
        route.fulfill({
            status: 503,
            json: errorBody("busy", "Comparison service is busy."),
        }),
    );
    await page.goto(`${plantPath}/forecast/?from=approval`);
    await expect(
        page.getByRole("heading", { level: 2, name: "Production forecast" }),
    ).toBeVisible();
    expect(new URL(page.url()).searchParams.has("from")).toBe(false);
});

test("approval landing keeps ReviewNotice when approval was withdrawn", async ({
    page,
}) => {
    const { paged, plant, region } = await import("./support/workspace");
    let performanceReads = 0;
    await mockApi(page);
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    status: "suspended",
                    review_reason: "Meter mismatch",
                    plant,
                    reminder: null,
                },
            ]),
        }),
    );
    await page.route("**/performance/**", (route) => {
        performanceReads += 1;
        return route.fulfill({
            json: answer("PerformanceOutput", comparisonWithPlan(1)),
        });
    });
    await page.goto(`${plantPath}/forecast/?from=approval`);
    await expect(page.getByText("Meter mismatch")).toBeVisible();
    expect(new URL(page.url()).pathname).toBe(`${plantPath}/forecast/`);
    expect(new URL(page.url()).searchParams.has("from")).toBe(false);
    expect(performanceReads).toBe(0);
});

test("approval landing survives sign-in and opens Comparison", async ({
    page,
}) => {
    const account: { current: typeof firstAccount | null } = { current: null };
    await mockApi(page, { account });
    await page.route("**/performance/**", (route) =>
        route.fulfill({
            json: answer("PerformanceOutput", comparisonWithPlan(1)),
        }),
    );
    await page.goto(`${plantPath}/forecast/?from=approval`);
    await expect(
        page.locator("form").getByRole("button", { name: "Sign in" }),
    ).toBeVisible();
    await page.route("**/api/auth/browser/v1/auth/login", (route) => {
        account.current = firstAccount;
        return route.fallback();
    });
    await page
        .getByLabel("Email", { exact: true })
        .fill(firstAccount.user.email);
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await page.locator("form").getByRole("button", { name: "Sign in" }).click();
    await expect(
        page.getByRole("heading", { name: "Comparison", exact: true }),
    ).toBeVisible();
    expect(new URL(page.url()).pathname).toBe(`${plantPath}/production/`);
    expect(new URL(page.url()).searchParams.get("view")).toBe("comparison");
    expect(new URL(page.url()).searchParams.has("from")).toBe(false);
});

test("approval landing does not override navigation to Settings while performance is pending", async ({
    page,
}) => {
    let releasePerformance!: () => void;
    const performanceBlocked = new Promise<void>(
        (resolve) => (releasePerformance = resolve),
    );
    let performanceStarted!: () => void;
    const performanceRequested = new Promise<void>(
        (resolve) => (performanceStarted = resolve),
    );
    let holdChunks = false;
    const heldChunks: Array<() => void> = [];
    await mockApi(page);
    await page.route("**/performance/**", async (route) => {
        performanceStarted();
        await performanceBlocked;
        return route.fulfill({
            json: answer("PerformanceOutput", comparisonWithPlan(1)),
        });
    });
    await page.route("**/_next/static/chunks/**", async (route) => {
        if (holdChunks) {
            await new Promise<void>((resolve) => heldChunks.push(resolve));
        }
        return route.continue();
    });

    await page.goto(`${plantPath}/forecast/?from=approval`);
    await performanceRequested;
    holdChunks = true;
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await expect
        .poll(() => new URL(page.url()).pathname)
        .toBe(`${plantPath}/settings/`);

    const performanceDone = page.waitForResponse("**/performance/**");
    releasePerformance();
    await performanceDone;
    expect(new URL(page.url()).pathname).toBe(`${plantPath}/settings/`);

    holdChunks = false;
    for (const release of heldChunks.splice(0)) release();
    await expect(
        page.getByRole("button", { name: "Settings", exact: true }),
    ).toHaveAttribute("aria-current", "page");
    expect(new URL(page.url()).pathname).toBe(`${plantPath}/settings/`);
    expect(new URL(page.url()).searchParams.has("view")).toBe(false);
});

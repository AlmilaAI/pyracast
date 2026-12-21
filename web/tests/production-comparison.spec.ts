import { withFont } from "./support/font";
import { expect, test } from "./support/test";
import type { Locator, Page } from "@playwright/test";
import { readFile } from "node:fs/promises";
import { accessibilityViolations } from "./support/accessibility";
import {
    answer,
    firstAccount,
    missingPerformanceDay,
    mockApi,
    sessionIdentity,
    type Mock,
} from "./support/workspace";
import type { components } from "../src/lib/schema";
import { errorBody } from "./support/errors";
import {
    forecastIssue,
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
const shownDay = (index: number) =>
    `${index < 20 ? index + 12 : index - 19} ${index < 20 ? "Oct" : "Nov"} 2026`;

async function openComparison(
    page: Page,
    names = { production: "Production", comparison: "Comparison" },
) {
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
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
    const latest = base.days.at(-1)!;
    const paired = latest.hours[1]!;
    const days = Array.from({ length }, (_, index) =>
        missingPerformanceDay(
            new Date(Date.UTC(2026, 10, 12 - length + index))
                .toISOString()
                .slice(0, 10),
        ),
    );
    return {
        ...base,
        start_date: days[0]!.date,
        end_date: methodDate,
        requested_days: length,
        matched_days: 1,
        matched_intervals: 11,

        daily_mae_mwh: 1.3,

        days: [
            ...days.slice(0, -1),
            {
                ...latest,
                provisional_production: "none" as const,
                measured_energy_mwh: 86.03,
                predicted_energy_mwh: 87.33,
                error_mwh: 1.3,
                interval_mae_mw: 3.5,
                matched_intervals: 9,
                forecast_slot_at: "2026-11-10T06:50:00Z",
                plan_comparison: {
                    source: "first_kgup" as const,
                    measurement_basis_matches: true,
                    forecast_slot_at: "2026-11-10T06:50:00Z",
                    forecast_hourly_mae_mwh: 1,
                    plan_hourly_mae_mwh: 3,
                    plan_error_mwh: 5.3,
                    planned_energy_mwh: 91.33,
                    planned_hours: 1,
                    matched_hours: 1,
                    hourly_verdict: {
                        closer: "forecast" as const,
                        margin_mwh: 2,
                        error_reduction_percent: 67,
                    },
                    daily_verdict: {
                        closer: "forecast" as const,
                        margin_mwh: 4,
                        error_reduction_percent: 75,
                    },
                    hours: [
                        {
                            start: paired.start,
                            end: paired.end,
                            planned_energy_mwh: 10,
                            actual_energy_mwh: paired.measured_energy_mwh,
                            forecast_energy_mwh: paired.predicted_energy_mwh,
                            plan_error_mwh: 3,
                            forecast_error_mwh: -1,
                            closer: "forecast" as const,
                            provisional_production: false,
                        },
                    ],
                },
            },
        ],
        plan_comparison: {
            mode: "automatic" as const,
            source: "first_kgup" as const,
            availability: "available" as const,
            planned_hours: 1,
            matched_hours: 1,
            compared_hour_days: 1,
            compared_plan_days: 1,
            forecast_closer_days: 1,
            plan_closer_days: 0,
            equal_days: 0,
            forecast_hourly_mae_mwh: 1,
            plan_hourly_mae_mwh: 3,
            forecast_daily_mae_mwh: 1.3,
            plan_daily_mae_mwh: 5.3,
            hourly_verdict: {
                closer: "forecast" as const,
                margin_mwh: 2,
                error_reduction_percent: 67,
            },
            hourly_total_verdict: null,
            daily_verdict: {
                closer: "forecast" as const,
                margin_mwh: 4,
                error_reduction_percent: 75,
            },
        },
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
            const values = page.locator(".comparison-score-values dd");
            await expect(values.first()).toBeVisible();
            for (const width of [320, 390, 1280]) {
                await page.setViewportSize({ width, height: 844 });
                for (const font of ["", "Arial, Liberation Sans, sans-serif"]) {
                    await withFont(page, font || null, async () => {
                        expect(
                            await page.evaluate(
                                () => document.documentElement.scrollWidth,
                            ),
                        ).toBe(width);
                        expect(
                            await values.evaluateAll((elements) =>
                                elements.every((element) => {
                                    const walker = document.createTreeWalker(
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
                                        rects.push(...range.getClientRects());
                                    }
                                    return (
                                        Math.max(
                                            ...rects.map((rect) => rect.top),
                                        ) <
                                        Math.min(
                                            ...rects.map((rect) => rect.bottom),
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
        await page.goto(
            `${plantPath}/production/?view=comparison&start=${data.start_date}&end=${data.end_date}`,
        );
        const label = tr ? "Tahmin saati:" : "Forecast time:";
        await expect(
            page.locator(".comparison-day-heading time").last(),
        ).toContainText(label);
        await expect(
            page.locator(".comparison-day-heading time").last(),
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
            matched_days: 0,
            matched_intervals: 0,
            days: Array.from({ length: 31 }, (_, index) => ({
                ...missingPerformanceDay(
                    new Date(Date.UTC(2025, 11, index + 2))
                        .toISOString()
                        .slice(0, 10),
                ),
                measured_energy_mwh: 20,
            })),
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
        await expect(dates).toHaveText([tr ? "2 Ara 2025" : "2 Dec 2025"]);
        await expect(previous).toHaveCount(0);
        await expect(page.locator(".comparison-day-heading h3")).toBeFocused();
        await page
            .getByRole("button", { name: tr ? "Sonraki gün" : "Next day" })
            .click();
        await expect(selectedRow).toHaveAttribute("aria-current", "true");
        await page
            .getByRole("button", { name: tr ? "Sonraki sayfa" : "Next page" })
            .click();
        await expect(dates).toHaveText([tr ? "2 Ara 2025" : "2 Dec 2025"]);
        await page
            .getByRole("button", { name: tr ? "Günlere dön" : "Back to days" })
            .click();
        await expect(selectedRow).toBeFocused();
        await expect(selectedRow).toHaveAttribute("aria-current", "true");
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
    await expect(intervals.first()).toHaveText("07:00–08:00");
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
        "Average hourly error (MW)",
        "Pyracast − actual (MWh)",
    ]);
    await expect(
        list.getByRole("row", { name: /^11 Nov/ }).locator("th,td"),
    ).toHaveText(["11 Nov", "—", "+2.00"]);
    const totals = comparison.locator(".comparison-totals");
    await expect(
        totals.getByRole("row", { name: /Actual production/ }),
    ).toContainText("10.00");
    await expect(totals.getByRole("row", { name: /Pyracast/ })).toContainText(
        "12.00",
    );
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
    expect((await totals.boundingBox())!.x).toBeGreaterThanOrEqual(
        tableBox.x + tableBox.width,
    );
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
                    start_date: query.get("start_date") ?? "2026-11-10",
                    end_date: query.get("end_date") ?? "2026-11-10",
                    forecast_time: query.get("forecast_time"),
                    ...(single && {
                        days: [
                            {
                                ...response.days![1],
                                date: "2026-11-10",
                                forecast_slot_at: "2026-11-09T06:50:00Z",
                            },
                        ],
                        requested_days: 1,
                        matched_days: 1,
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
            await expect.poll(() => requests).toEqual(["plan_mode=automatic"]);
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
                ? [latest, "Son 7 gün", "Son 30 gün", "Geçen ay", "Özel aralık"]
                : [
                      latest,
                      "Last 7 days",
                      "Last 30 days",
                      "Last calendar month",
                      "Custom range",
                  ],
        );
        await expect(start).toHaveCount(0);
        await expect(
            comparison.locator(".comparison-totals tbody tr").last(),
        ).toContainText(tr ? "+2,00" : "+2.00");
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
        ).toBe("start_date=2026-11-10&end_date=2026-11-10&plan_mode=automatic");
        await range.focus();
        await range.press("ArrowDown");
        await expect(range).toHaveValue("last_week");
        await expect(range).toBeFocused();
        await expect(page).toHaveURL(/start=2026-11-06&end=2026-11-12/);
        await expect
            .poll(() => requests.at(-1))
            .toBe(
                "start_date=2026-11-06&end_date=2026-11-12&plan_mode=automatic",
            );
        await range.selectOption("last_month");
        await expect
            .poll(() => requests.slice(-2))
            .toEqual([
                "start_date=2026-11-06&end_date=2026-11-12&plan_mode=automatic",
                "start_date=2026-10-14&end_date=2026-11-12&plan_mode=automatic",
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
            .toBe(
                "start_date=2026-11-06&end_date=2026-11-12&plan_mode=automatic",
            );
        await range.selectOption({ label: latest });
        await expect.poll(() => requests.at(-1)).toBe("plan_mode=automatic");
        await expect(page).not.toHaveURL(/[?&](start|end)=/);
        await expect(date).toHaveText(tr ? "10 Kasım 2026" : "10 Nov 2026");
        await comparison
            .getByLabel(tr ? "Tahmin saati" : "Forecast time", { exact: true })
            .selectOption("08:50");
        await expect
            .poll(() => requests.at(-1))
            .toBe(
                "start_date=2026-11-10&end_date=2026-11-10&forecast_time=08%3A50&plan_mode=automatic",
            );
    });
}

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
            const date = new Date(Date.UTC(2024, 1, 29 + index))
                .toISOString()
                .slice(0, 10);
            return {
                ...baseline.days![1]!,
                date,
                issue: null,
                forecast_slot_at: index === 0 ? "2024-02-28T06:00:00Z" : null,
                hours: [],
                ...(index === 0 && {
                    status: "missing",
                    reason: "incomplete_or_invalid_day",
                    measured_energy_mwh: null,
                    error_mwh: null,
                }),
                ...(index === 1 && {
                    status: "missing",
                    reason: "forecast_not_available",
                    predicted_energy_mwh: null,
                    error_mwh: null,
                }),
            };
        });
        return route.fulfill({
            json: {
                ...baseline,
                start_date: start,
                end_date: end,
                days,
                matched_days: 364,
                requested_days: 366,
            },
        });
    });
    await page.goto(`${plantPath}/production/?view=comparison`);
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
    await page.goto(
        `${plantPath}/production/?view=comparison&start=${start}&end=${end}&day=${start}`,
    );
    const forecastOnly = table.getByRole("row", { name: /^29 Feb 2024/ });
    await expect(forecastOnly.locator("th,td")).toHaveText([
        "29 Feb 2024",
        "Production values are missing or not usable",
    ]);
    await expect(forecastOnly.getByRole("button")).toHaveAttribute(
        "aria-current",
        "true",
    );
    await expect(
        table.getByRole("row", { name: /^1 Mar 2024/ }).locator("th,td"),
    ).toHaveText(["1 Mar 2024", "No forecast to compare"]);
    await expect(page.locator(".comparison-day-heading")).toContainText(
        "28 Feb 2024, 09:00",
    );
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBe(390);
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
            "start_date=2026-11-09&end_date=2026-11-11&forecast_time=08%3A50&plan_mode=automatic",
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
});

test("available forecast days appear without empty grid rows", async ({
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
                matched_days: 8,
                matched_intervals: 0,
                interval_mae_mw: null,
                requested_days: 30,

                daily_mae_mwh: 2,

                days: Array.from(
                    { length: 30 },
                    (_, index): PerformanceDay => ({
                        date: day(index),
                        status: index < 22 ? "missing" : "matched",
                        reason:
                            index === 0
                                ? "invalid_forecast_data"
                                : index < 22
                                  ? "forecast_not_available"
                                  : null,
                        measured_energy_mwh: index < 22 ? null : 10,
                        predicted_energy_mwh: index < 22 ? null : 12,
                        error_mwh: index < 22 ? null : 2,
                        hours: [],
                        provisional_production: index >= 22 ? "all" : "none",
                    }),
                ),
            }),
        });
    });
    const comparison = await openComparison(page);
    await expect(
        comparison.locator(".comparison-list-table").getByRole("row"),
    ).toHaveCount(9);
    expect(query).toBe("?plan_mode=automatic");
    await comparison
        .getByLabel("Date range", { exact: true })
        .selectOption("last_month");
    await expect
        .poll(() => query)
        .toBe("?start_date=2026-10-12&end_date=2026-11-10&plan_mode=automatic");
    await expect(comparison.getByText("Advanced", { exact: true })).toHaveCount(
        0,
    );
    await expect(
        comparison.locator(".comparison-list-table").getByRole("row"),
    ).toHaveCount(9);
    await expect(
        comparison.getByRole("heading", { name: "Average daily error" }),
    ).toBeVisible();
    await expect(comparison.getByText(/Days not compared/)).toHaveText(
        "Days not compared (22)",
    );
    await comparison
        .getByLabel("Date range", { exact: true })
        .selectOption("custom_range");
    await expect(
        comparison.getByLabel("Start date"),
    ).toHaveAccessibleDescription("Up to one year.");
    for (const name of ["Average hourly error (MW)", "Pyracast − actual (MWh)"])
        await expect(
            comparison.getByRole("columnheader", { name, exact: true }),
        ).toBeVisible();
    await expect(
        comparison.getByRole("table", {
            name: "12 Oct 2026 – 10 Nov 2026",
        }),
    ).toBeVisible();
    await expect(
        comparison
            .getByRole("rowheader")
            .filter({ hasText: /^\d{1,2} (?:Oct|Nov)\s*Provisional$/ }),
    ).toHaveCount(0);
    await expect(
        comparison.getByText("All production values are provisional.", {
            exact: true,
        }),
    ).toBeVisible();
    await comparison
        .getByText("Days not compared (22)", { exact: true })
        .click();
    await expect(comparison.getByRole("listitem")).toHaveText([
        `The data to compare with cannot be used: ${shownDay(0)}`,
        `No forecast to compare: ${Array.from({ length: 21 }, (_, index) =>
            shownDay(index + 1),
        ).join(", ")}`,
    ]);
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(320);
    const scan = await accessibilityViolations(page);
    expect(scan).toEqual([]);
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
    await expect(start).toHaveAccessibleDescription("Up to one year.");
    await expect(end).toHaveAccessibleDescription("Up to one year.");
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

test("a range with measured production and no forecast shows one reason and offers Excel", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/plants/21/performance/**", async (route) => {
        await route.fulfill({
            json: answer("PerformanceOutput", {
                start_date: "2026-10-12",
                end_date: "2026-11-10",
                comparison_interval_minutes: 60,
                matched_days: 0,
                matched_intervals: 0,
                interval_mae_mw: null,
                requested_days: 30,

                daily_mae_mwh: null,

                days: Array.from(
                    { length: 30 },
                    (_, index): PerformanceDay => ({
                        date: day(index),
                        status: "missing",
                        reason: "forecast_not_available",
                        measured_energy_mwh: 20,
                        predicted_energy_mwh: null,
                        error_mwh: null,
                        hours: [],
                    }),
                ),
            }),
        });
    });
    const comparison = await openComparison(page);
    await expect(comparison.locator(".notice")).toHaveText([
        "No forecast to compare",
    ]);
    await expect(comparison.locator(".comparison-score")).toHaveCount(0);
    await expect(
        comparison.getByRole("button", { name: "Download Excel", exact: true }),
    ).toBeVisible();
    await expect(comparison.getByText(/^Days not compared\b/)).toHaveCount(0);
    await expect(comparison.getByRole("listitem")).toHaveCount(0);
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
    const phone = await Promise.all(
        [range, time, download].map((control) => control.boundingBox()),
    );
    const [phoneRange, phoneTime, phoneDownload] = phone;
    expect(phoneRange!.y + phoneRange!.height).toBeLessThanOrEqual(
        phoneTime!.y,
    );
    expect(phoneTime!.x + phoneTime!.width).toBeLessThanOrEqual(
        phoneDownload!.x,
    );
    expect(phoneDownload!.x + phoneDownload!.width).toBeCloseTo(
        phoneRange!.x + phoneRange!.width,
        0,
    );
    expect(phoneTime!.y + phoneTime!.height).toBeCloseTo(
        phoneDownload!.y + phoneDownload!.height,
        0,
    );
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
                predicted_energy_mwh: 12,
            },
        ],
        matched_days: 0,
        requested_days: 274,
    }));
    await page.goto(
        `${plantPath}/production/?view=comparison&start=2025-12-31&end=2026-09-30`,
    );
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
    expect(rangeBox.y + rangeBox.height).toBeLessThanOrEqual(downloadBox.y);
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
    await expect(range).toHaveValue("applied_custom");
    await expect(range).toBeFocused();
    await expect(start).toBeHidden();
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBe(320);
});

test("the forecast time select matches the date width and fills its row on a phone", async ({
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
    const date = page.getByLabel("Forecast date", { exact: true });
    const select = page.getByLabel("Forecast time", { exact: true });
    await expect(select).toBeVisible();
    expect((await select.boundingBox())!.width).toBeCloseTo(
        (await date.boundingBox())!.width,
        0,
    );
    await page.setViewportSize({ width: 390, height: 844 });
    const row = await page.locator(".plant-forecast-controls").boundingBox();
    expect((await select.boundingBox())!.width).toBeCloseTo(row!.width, 0);
});

test("a failed refresh on return keeps the comparison until a retry loads it", async ({
    page,
}) => {
    const hours = hourlyComparison().days.find(
        ({ date }) => date === "2026-11-10",
    )!.hours;
    await page.clock.install({ time: new Date("2026-11-11T12:00:00Z") });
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
                      matched_days: 1,
                      matched_intervals: 3,
                      interval_mae_mw: 3.5,
                      requested_days: 2,
                      daily_mae_mwh: 2,

                      days: [
                          {
                              date: "2026-11-09",
                              status: "missing",
                              reason: "forecast_not_available",
                              measured_energy_mwh: null,
                              predicted_energy_mwh: null,
                              error_mwh: null,
                              hours: [],
                          },
                          {
                              date: "2026-11-10",
                              status: "matched",
                              reason: null,
                              measured_energy_mwh: 10,
                              predicted_energy_mwh: 12,
                              error_mwh: 2,
                              hours,
                          },
                      ],
                  }),
              }),
    );
    await openComparison(page);
    const missing = page.getByText("Days not compared (1)", { exact: true });
    const counts = page.getByText(/Days not compared/);
    const hourly = page.getByRole("table", { name: /^10 Nov 2026/ });
    const download = page.getByRole("button", {
        name: "Download Excel",
        exact: true,
    });
    await expect(missing).toBeVisible();
    await expect(counts).toHaveText(["Days not compared (1)"]);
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
    await expect(missing).toBeVisible();
    await expect(counts).toHaveText(["Days not compared (1)"]);
    await expect(hourly).toBeVisible();
    await expect(hourly.locator("tbody tr")).toHaveCount(3);
    await expect(download).toBeVisible();
    unavailable = false;
    await notice
        .getByRole("button", { name: "Try again", exact: true })
        .click();
    await expect(notice).toHaveCount(0);
    await expect(missing).toBeVisible();
    await expect(counts).toHaveText(["Days not compared (1)"]);
});

test("a fully compared range hides days not compared and marks only a provisional day", async ({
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
                matched_days: 2,
                matched_intervals: 0,
                interval_mae_mw: null,
                requested_days: 2,

                daily_mae_mwh: 1,

                days: ["2026-11-09", "2026-11-10"].map(
                    (date, index): PerformanceDay => ({
                        date,
                        status: "matched",
                        reason: null,
                        measured_energy_mwh: 10,
                        predicted_energy_mwh: 9,
                        error_mwh: -1,
                        hours: [],
                        provisional_production: index === 1 ? "some" : "none",
                    }),
                ),
            }),
        }),
    );
    const comparison = await openComparison(page);
    await expect(
        comparison.getByRole("heading", { name: "Average daily error" }),
    ).toBeVisible();
    await expect(comparison.getByText(/^Days not compared\b/)).toHaveCount(0);
    await expect(
        comparison.getByRole("table", {
            name: "9 Nov 2026 – 10 Nov 2026",
        }),
    ).toBeVisible();
    for (const name of [
        "Date",
        "Average hourly error (MW)",
        "Pyracast − actual (MWh)",
    ])
        await expect(
            comparison.getByRole("columnheader", { name, exact: true }),
        ).toBeVisible();
    await expect(
        comparison.getByRole("cell", { name: "Compared", exact: true }),
    ).toHaveCount(0);
    await expect(
        comparison
            .getByRole("row", { name: /^10 Nov\b/ })
            .getByRole("rowheader")
            .first(),
    ).toHaveText(/^10 Nov\s*Provisional$/);
    await expect(
        comparison.getByRole("img", { name: "Absolute error by day" }),
    ).toHaveCount(0);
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
                matched_days: 0,
                matched_intervals: 0,
                interval_mae_mw: null,
                requested_days: 30,

                daily_mae_mwh: null,

                days: Array.from({ length: 30 }, (_, index) =>
                    missingPerformanceDay(day(index)),
                ),
            }),
        }),
    );
    const comparison = await openComparison(page);
    await expect(comparison.locator(".notice")).toHaveText([
        "Production values are missing or not usable",
    ]);
    await expect(comparison.getByRole("table")).toHaveCount(0);
    await expect(comparison.locator(".comparison-score")).toHaveCount(0);
    await expect(
        comparison.getByRole("button", { name: "Download Excel", exact: true }),
    ).toHaveCount(0);
    await expect(comparison.getByText(/^Days not compared\b/)).toHaveCount(0);
    await expect(comparison.getByRole("listitem")).toHaveCount(0);
});

test("uncompared days with mixed reasons show only the open list", async ({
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
                matched_days: 0,
                matched_intervals: 0,
                days: Array.from(
                    { length: 30 },
                    (_, index): PerformanceDay => ({
                        ...missingPerformanceDay(day(index)),
                        ...(index === 0 && {
                            reason: "forecast_not_available",
                        }),
                    }),
                ),
            }),
        }),
    );
    const comparison = await openComparison(page);
    const reasons = comparison.locator("details").filter({
        hasText: "Days not compared (30)",
    });
    await expect(reasons).toHaveJSProperty("open", true);
    await expect(reasons.getByRole("listitem")).toHaveText([
        `No forecast to compare: ${shownDay(0)}`,
        `Production values are missing or not usable: ${Array.from({ length: 29 }, (_, index) => shownDay(index + 1)).join(", ")}`,
    ]);
    await expect(comparison.locator(".notice")).toHaveCount(0);
});

test("one compared hour without daily totals leads the results and can be downloaded", async ({
    page,
}) => {
    const data = hourlyComparison();
    const date = methodDate;
    await mockHourlyComparison(page, "en", "viewer", () => ({
        ...data,
        start_date: date,
        end_date: date,
        requested_days: 1,
        matched_days: 0,
        matched_intervals: 1,
        interval_mae_mw: 1,
        days: [
            {
                ...missingPerformanceDay(date),
                interval_mae_mw: 1,
                matched_intervals: 1,
                hours: [data.days.at(-1)!.hours[1]!],
            },
        ],
    }));
    await page.goto(
        `${plantPath}/production/?view=comparison&start=${date}&end=${date}`,
    );
    await expect(page.locator(".comparison-score")).toContainText(
        "1 hour compared",
    );
    await expect(
        page.getByRole("button", { name: "Download Excel", exact: true }),
    ).toBeVisible();
});

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";
    const reasons = {
        forecast_not_available: tr
            ? "Karşılaştırılacak tahmin yok"
            : "No forecast to compare",
        incomplete_or_invalid_day: tr
            ? "Üretim değerleri eksik veya kullanılamıyor"
            : "Production values are missing or not usable",
        production_not_in_yet: tr
            ? "Üretim değerleri henüz gelmedi"
            : "Production values not in yet",
        invalid_forecast_data: tr
            ? "Karşılaştırılacak veri kullanılamıyor"
            : "The data to compare with cannot be used",
        no_forecast_at_time: tr
            ? "Seçilen saatte tahmin yok"
            : "No forecast at the chosen time",
    } as const;
    for (const reason of [
        "forecast_not_available",
        "incomplete_or_invalid_day",
        "production_not_in_yet",
        "invalid_forecast_data",
        "no_forecast_at_time",
    ] as const) {
        test(`comparison shows the reason for ${reason} once in ${language}`, async ({
            page,
        }) => {
            const date = "2026-11-09";
            await mockHourlyComparison(page, language, "viewer", () => ({
                ...hourlyComparison(),
                start_date: date,
                end_date: date,
                requested_days: 1,
                matched_days: 0,
                matched_intervals: 0,
                interval_mae_mw: null,
                daily_mae_mwh: null,

                days: [
                    {
                        ...missingPerformanceDay(date),
                        issue:
                            reason === "incomplete_or_invalid_day"
                                ? forecastIssue
                                : null,
                        reason,
                    },
                ],
            }));
            const query =
                reason === "no_forecast_at_time" ? "&time=09%3A50" : "";
            await page.goto(
                `${plantPath}/production/?view=comparison&start=${date}&end=${date}${query}`,
            );
            await expect(page.locator(".notice")).toHaveText([reasons[reason]]);
            await expect(
                page.getByText(
                    tr
                        ? /^Karşılaştırılamayan günler\b/
                        : /^Days not compared\b/,
                ),
            ).toHaveCount(0);
        });
    }
}

test("forecast and comparison explain the issued basis and identify a fallback download", async ({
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
        await mockHourlyComparison(page, language, "viewer", () => ({
            ...data,
            days: data.days.map((day) => ({ ...day, forecast_basis: basis })),
        }));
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
        await expect(page.getByText(limit, { exact: false })).toBeVisible();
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

test("a stopped whole plant shows capacity once and the earlier plan has its own limit", async ({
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
    const data = comparisonWithPlan(1);
    await mockHourlyComparison(page, "en", "admin", () => ({
        ...data,
        days: data.days.map((day) => ({
            ...day,
            forecast_basis: basis,
            plan_comparison: day.plan_comparison && {
                ...day.plan_comparison,
                forecast_basis: { ...basis, limit_mw: 65 },
            },
        })),
    }));
    await page.goto(
        `${plantPath}/production/?view=comparison&start=${methodDate}&end=${methodDate}`,
    );
    await expect(
        page.getByText(
            /Pyracast forecast compared with the plan — Inverter capacity: 65\s*MW$/,
        ),
    ).toBeVisible();
    const forecast = publishedForecast(60);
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
    }));
    await page.goto(`${plantPath}/forecast/?date=${methodDate}`);
    await expect(page.getByText(/In service:|Assumes:/)).toHaveCount(0);
    await expect(
        page.getByText(/Inverter capacity:|History from:/),
    ).toHaveCount(0);
    await expect(page.locator(".stats .stat")).toHaveCount(2);
    await expect(page.locator(".stats .stat span")).toHaveText([
        "With full outage",
        "Without full outage",
    ]);
});

test("comparison day renders forecast basis details, assumed settings, history-from fallback and plan basis differences", async ({
    page,
}) => {
    const fullBasis = {
        panel_capacity_mwp: 90,
        limit_mw: 70,
        limit_kind: "export_limit" as const,
        measurement_basis: "net_export" as const,
        history_from: "2025-01-01",
        history_through: "2026-10-31",
        meter_days: 28,
        simulated: false,
        configuration_assumed: true,
    };
    const historyFromOnlyBasis = {
        panel_capacity_mwp: 90,
        limit_mw: null,
        limit_kind: null,
        measurement_basis: "ac_generation" as const,
        history_from: "2025-01-01",
        history_through: null,
        meter_days: null,
        simulated: false,
        configuration_assumed: null,
    };
    const differingPlanBasis = {
        panel_capacity_mwp: 80,
        limit_mw: 65,
        limit_kind: "inverter_capacity" as const,
        measurement_basis: "net_export" as const,
        history_from: "2025-02-01",
        history_through: "2026-10-31",
        meter_days: null,
        simulated: false,
        configuration_assumed: true,
    };
    const data = comparisonWithPlan(7);
    const latestDay = data.days.at(-1)!;
    const previousDay = data.days.at(-2)!;
    await mockHourlyComparison(page, "en", "viewer", () => ({
        ...data,
        days: data.days.map((day) => {
            if (day.date === latestDay.date)
                return {
                    ...day,
                    forecast_basis: fullBasis,
                    plan_comparison: day.plan_comparison && {
                        ...day.plan_comparison,
                        forecast_basis: fullBasis,
                    },
                };
            if (day.date === previousDay.date)
                return {
                    ...latestDay,
                    date: previousDay.date,
                    forecast_basis: historyFromOnlyBasis,
                    plan_comparison: latestDay.plan_comparison && {
                        ...latestDay.plan_comparison,
                        forecast_basis: differingPlanBasis,
                    },
                };
            return day;
        }),
    }));

    await page.goto(
        `${plantPath}/production/?view=comparison&start=${data.start_date}&end=${data.end_date}&day=${latestDay.date}`,
    );
    const daySection = page.locator("section.comparison-day");
    await expect(daySection).toContainText("Panel capacity: 90\u00a0MWp");
    await expect(daySection).toContainText("Grid export limit: 70\u00a0MW");
    await expect(daySection).toContainText(
        "Meter point: Energy delivered to the grid",
    );
    await expect(daySection).toContainText(
        "History used: 1 Jan 2025 – 31 Oct 2026 (28 measured days)",
    );
    await expect(daySection).toContainText(
        "Uses plant settings approved later.",
    );
    await expect(daySection).not.toContainText(
        "Pyracast forecast compared with the plan",
    );

    await daySection.getByRole("button", { name: "Previous day" }).click();
    await expect(daySection).toContainText("History from: 1 Jan 2025");
    await expect(daySection).toContainText(
        "Pyracast forecast compared with the plan — Panel capacity: 80\u00a0MWp · Inverter capacity: 65\u00a0MW · Meter point: Energy delivered to the grid · History used: 1 Feb 2025 – 31 Oct 2026. Uses plant settings approved later.",
    );
});

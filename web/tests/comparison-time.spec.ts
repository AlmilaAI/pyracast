import { accessibilityViolations } from "./support/accessibility";
import {
    comparisonHour,
    methodComparison,
    methodDate,
    plantPath,
} from "./support/forecast-series";
import { expect, test } from "./support/test";
import {
    mockApi,
    paged,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";

const address = `${plantPath}/production/?view=comparison`;
const range = "&start=2026-11-10&end=2026-11-11";
const chosen = "&time=08%3A50";
const labels = {
    en: {
        time: "Forecast time",
        auto: "Automatic",
        start: "Start date",
        reason: "No forecast at this time",
        download: "Download Excel",
        count: "2 days · 2 hours",
        partialCount: "1 of 2 days · 1 hour",
        back: "Back to days",
        after1530: "After 15:30",
        suffix: "comparison",
        closest: "Closest to actual of recent forecasts",
        range: "Date range",
    },
    tr: {
        time: "Tahmin saati",
        auto: "Otomatik",
        start: "Başlangıç tarihi",
        reason: "Bu saatte tahmin yok",
        download: "Excel indir",
        count: "2 gün · 2 saat",
        partialCount: "2 günden 1 gün · 1 saat",
        back: "Günlere dön",
        after1530: "15:30 sonrası",
        suffix: "karsilastirma",
        closest: "Son tahminlerden gerçeğe en yakın",
        range: "Tarih aralığı",
    },
};

for (const language of ["en", "tr"] as const) {
    test(`a range with one morning clock shows scores without a time chooser or a closeness tag in ${language}`, async ({
        page,
    }) => {
        const words = labels[language];
        await page.setViewportSize({ width: 390, height: 844 });
        await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
        const account = await mockApi(page);
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language },
            }),
        );
        await page.route("**/plants/21/performance/**", (route) =>
            route.fulfill({
                json: { ...methodComparison(), forecast_times: ["08:40"] },
            }),
        );
        await page.goto(address + range);
        await expect(page.locator(".comparison-list-table")).toBeVisible();
        await expect(
            page.getByText(words.count, { exact: true }),
        ).toBeVisible();
        await expect(page.getByLabel(words.time, { exact: true })).toHaveCount(
            0,
        );
        await expect(
            page.getByText(words.closest, { exact: true }),
        ).toHaveCount(0);
        expect(await accessibilityViolations(page)).toEqual([]);
    });
}

for (const language of ["en", "tr"] as const) {
    for (const role of ["admin", "viewer"] as const) {
        test(`comparison keeps a chosen update time for a ${role} in ${language}`, async ({
            page,
        }) => {
            const words = labels[language];
            const params = () => new URL(page.url()).searchParams;
            await page.setViewportSize({ width: 390, height: 844 });
            await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
            const account = await mockApi(page);
            await page.route("**/api/session/", (route) =>
                route.fulfill({
                    json: { ...sessionIdentity(account.current), language },
                }),
            );
            await page.route("**/api/tenants/", (route) =>
                route.fulfill({
                    json: paged([
                        tenantRow({ id: 1, name: "Sunfield Energy", role }),
                    ]),
                }),
            );
            let offered = ["09:50", "08:50"];
            let refuse = false;
            const requests: URLSearchParams[] = [];
            await page.route("**/plants/21/performance/**", (route) => {
                const query = new URL(route.request().url()).searchParams;
                requests.push(query);
                const time = query.get("forecast_time");
                if (time && refuse)
                    return route.fulfill({
                        status: 400,
                        json: {
                            code: "invalid_request",
                            message:
                                "Check the highlighted values and try again.",
                            fields: {
                                forecast_time:
                                    "Choose one of this range's forecast times.",
                            },
                        },
                    });
                const answer = methodComparison();
                return route.fulfill({
                    json: {
                        ...answer,
                        forecast_times: offered,
                        forecast_time: time,
                        compared_days: time ? 1 : 2,
                        compared_intervals: time ? 1 : 2,
                        days: time
                            ? answer.days?.map((day, index) =>
                                  index === 0
                                      ? {
                                            ...day,
                                            reason: "no_forecast_at_time",
                                            forecast_slot_at: null,
                                            compared_intervals: 0,
                                            forecast_error_total_mwh: null,
                                            forecast_error_average_mwh: null,
                                            hours: [],
                                        }
                                      : {
                                            ...day,
                                            forecast_slot_at:
                                                "2026-11-10T05:50:00Z",
                                        },
                              )
                            : answer.days,
                    },
                });
            });
            const exports: string[] = [];
            await page.route("**/plants/21/performance/export/**", (route) => {
                exports.push(new URL(route.request().url()).search);
                return route.fulfill({
                    contentType:
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    body: "comparison-workbook",
                });
            });
            await page.goto(address + range);
            const select = page.getByLabel(words.time);
            const rangeSelect = page.getByLabel(words.range, { exact: true });
            const start = page.getByLabel(words.start, { exact: true });
            const download = page.getByRole("button", { name: words.download });
            const fileName = async () => {
                const file = page.waitForEvent("download");
                await download.click();
                return (await file).suggestedFilename();
            };
            await expect(select.locator("option")).toHaveText([
                words.auto,
                "09:50",
                "08:50",
            ]);
            const filename = `pyracast-w1-sunfield-energy-p11-east-array-2026-11-10-2026-11-11-${words.suffix}.xlsx`;
            expect(await fileName()).toBe(filename);
            expect(exports).toEqual([
                "?start_date=2026-11-10&end_date=2026-11-11",
            ]);
            await expect(rangeSelect).toHaveValue("applied_custom");
            await expect(start).toBeHidden();
            await rangeSelect.selectOption("custom_range");
            await expect(start).toHaveValue("2026-11-10");
            await start.fill("2026-11-09");
            expect(params().get("start")).toBe("2026-11-10");
            await select.focus();
            let earlierRefusal;
            if (role === "viewer" && language === "en") {
                const pending = Promise.withResolvers<void>();
                await page.route(
                    "**/plants/21/performance/**",
                    async (route) => {
                        const query = new URL(route.request().url())
                            .searchParams;
                        if (query.get("forecast_time") !== "09:50")
                            return route.fallback();
                        await pending.promise;
                        return route.fulfill({
                            status: 400,
                            json: {
                                code: "invalid_request",
                                message:
                                    "Check the highlighted values and try again.",
                                fields: {
                                    forecast_time:
                                        "Choose one of this range's forecast times.",
                                },
                            },
                        });
                    },
                );
                const earlier = page.waitForRequest(
                    (request) =>
                        new URL(request.url()).searchParams.get(
                            "forecast_time",
                        ) === "09:50",
                );
                await select.selectOption("09:50");
                await earlier;
                earlierRefusal = pending;
            }
            await select.selectOption("08:50");
            await expect(select).toBeFocused();
            await expect.poll(() => params().get("time")).toBe("08:50");
            earlierRefusal?.resolve();
            await expect(
                page.getByText(words.closest, { exact: true }),
            ).toHaveCount(0);
            expect(requests.at(-1)?.get("start_date")).toBe("2026-11-10");
            expect(requests.at(-1)?.get("forecast_time")).toBe("08:50");
            await expect(
                page.getByText(words.partialCount, { exact: true }),
            ).toBeVisible();
            await expect(
                page.locator(".comparison-list-table tbody"),
            ).toContainText(words.reason);
            await page
                .locator(".comparison-list-table tbody button")
                .first()
                .click();
            await expect(page.locator(".comparison-day-heading")).toContainText(
                "08:50",
            );
            await page
                .getByRole("button", { name: words.back, exact: true })
                .click();
            expect(await fileName()).toBe(filename);
            expect(exports.at(-1)).toBe(
                "?start_date=2026-11-10&end_date=2026-11-11&forecast_time=08%3A50",
            );
            for (const width of [390, 320]) {
                await page.setViewportSize({ width, height: 844 });
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBeLessThanOrEqual(width);
            }
            if (role === "viewer" && language === "en") {
                expect(await accessibilityViolations(page)).toEqual([]);
            }
            offered = ["08:50"];
            await page.reload();
            await expect(select.locator("option")).toHaveText([
                words.auto,
                "08:50",
            ]);
            await expect(select).toHaveValue("08:50");
            expect(params().get("end")).toBe("2026-11-11");
            await select.focus();
            await select.press("Home");
            await expect(select).toHaveCount(0);
            await expect(rangeSelect).toBeFocused();
            refuse = true;
            await page.goto(address + range + chosen);
            await expect.poll(() => params().has("time")).toBe(false);
            await expect(select).toHaveCount(0);
            await expect(download).toBeVisible();
        });
    }
}

test("invalid drafts stay in the form and a refused address restores the default range", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
    await mockApi(page);
    const requests: URLSearchParams[] = [];
    await page.route("**/plants/21/performance/**", (route) => {
        const query = new URL(route.request().url()).searchParams;
        requests.push(query);
        if (query.has("forecast_time"))
            return route.fulfill({
                status: 400,
                json: {
                    code: "invalid_request",
                    message: "Check the highlighted values and try again.",
                    fields: {
                        start_date: "Choose a date range of up to one year.",
                    },
                },
            });
        return route.fulfill({ json: methodComparison() });
    });
    await page.goto(address + "&date=2026-11-09" + range);
    const table = page.locator(".comparison-list-table");
    await expect(table).toBeVisible();
    const displayed = await table.textContent();
    const initial = page.url();
    const rangeSelect = page.getByLabel("Date range", { exact: true });
    await expect(rangeSelect).toHaveValue("applied_custom");
    await rangeSelect.selectOption("custom_range");
    const start = page.getByLabel("Start date", { exact: true });
    const show = page.getByRole("button", { name: "Show", exact: true });
    const end = page.getByLabel("End date", { exact: true });
    for (const [first, last, field, message] of [
        ["", "2026-11-11", "start", "Enter a start date."],
        ["2026-11-10", "", "end", "Enter an end date."],
        [
            "2026-11-12",
            "2026-11-11",
            "start",
            "Choose yesterday or an earlier date.",
        ],
        [
            "2025-11-11",
            "2026-11-11",
            "end",
            "Choose an end date that keeps the range within one year.",
        ],
        [
            "2026-11-10",
            "2026-11-12",
            "end",
            "Choose yesterday or an earlier date.",
        ],
        [
            "2026-11-10",
            "2026-11-09",
            "end",
            "Choose an end date on or after the start date.",
        ],
    ] as const) {
        const target = field === "start" ? start : end;
        await end.fill(last);
        await start.fill(first);
        await show.click();
        await expect(target).toHaveAttribute("aria-invalid", "true");
        await expect(target).toHaveAccessibleDescription(message);
        await expect(target).toBeFocused();
        expect(page.url()).toBe(initial);
        expect(await table.textContent()).toBe(displayed);
        expect(requests).toHaveLength(1);
        expect(requests[0]?.has("date")).toBe(false);
    }
    await rangeSelect.selectOption("applied_custom");
    await expect(start).toBeHidden();
    await expect(rangeSelect).toBeFocused();
    await page.goto(
        address + "&date=2026-11-09&start=2026-08-13&end=2026-11-11" + chosen,
    );
    await expect(page).toHaveURL(/\?date=2026-11-09&view=comparison$/);
    await expect(rangeSelect).toHaveValue("latest_compared_day");
    await rangeSelect.selectOption("custom_range");
    await expect(start).toHaveValue("2026-11-11");
    await expect(table).toBeVisible();
    expect(requests.at(-1)?.toString()).toBe("");
});

for (const returnToRefused of [false, true]) {
    test(
        returnToRefused
            ? "a refusal clears the displayed time after navigation returns to it"
            : "a late refusal leaves the newer pending comparison time in the address",
        async ({ page }) => {
            await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
            await mockApi(page);
            const earlierRead = Promise.withResolvers<void>();
            const releaseRefusal = Promise.withResolvers<void>();
            const newerNavigation = Promise.withResolvers<void>();
            const releaseNavigation = Promise.withResolvers<void>();
            const unexpected: string[] = [];
            let refusalShown = false;
            const message = "Choose one of this range's forecast times.";
            await page.route(
                (url) =>
                    url.pathname.endsWith("/production/") &&
                    url.searchParams.has("_rsc"),
                async (route) => {
                    const url = new URL(route.request().url());
                    if (url.searchParams.get("time") === "08:50") {
                        newerNavigation.resolve();
                        await releaseNavigation.promise;
                    } else if (
                        !(returnToRefused && refusalShown) &&
                        !url.searchParams.has("time")
                    ) {
                        unexpected.push(url.search);
                        await releaseNavigation.promise;
                    }
                    return route.fallback();
                },
            );
            await page.route("**/plants/21/performance/**", async (route) => {
                const time = new URL(route.request().url()).searchParams.get(
                    "forecast_time",
                );
                if (time === "09:50") {
                    earlierRead.resolve();
                    await releaseRefusal.promise;
                    return route.fulfill({
                        status: 400,
                        json: {
                            code: "invalid_request",
                            message,
                            fields: { forecast_time: message },
                        },
                    });
                }
                return route.fulfill({
                    json: {
                        ...methodComparison(),
                        forecast_times: ["09:50", "08:50"],
                        forecast_time: time,
                    },
                });
            });
            await page.goto(address + range);
            const time = page.getByLabel("Forecast time", { exact: true });
            try {
                await time.selectOption("09:50");
                await earlierRead.promise;
                await time.selectOption("08:50");
                await newerNavigation.promise;
                await expect(
                    page.getByRole("navigation", { name: "Plant sections" }),
                ).toHaveAttribute("aria-busy", "true");
                await expect(page).toHaveURL(/time=09%3A50$/);
                releaseRefusal.resolve();
                await expect(
                    page.getByRole("alert").filter({ hasText: message }),
                ).toBeVisible();
                if (returnToRefused) {
                    refusalShown = true;
                    await expect(page).toHaveURL(/time=09%3A50$/);
                    await time.selectOption("09:50");
                }
            } finally {
                releaseRefusal.resolve();
                releaseNavigation.resolve();
            }
            await expect(page).toHaveURL(
                returnToRefused ? /&end=2026-11-11$/ : /time=08%3A50$/,
            );
            await expect(time).toHaveValue(returnToRefused ? "" : "08:50");
            await expect(page.locator(".comparison-list-table")).toBeVisible();
            expect(unexpected).toEqual([]);
        },
    );
}

for (const language of ["en", "tr"] as const) {
    test(`fixed forecast time at or after 15:30 shows after-15:30 in the KGÜP card row and hides KGÜP columns in ${language}`, async ({
        page,
    }) => {
        const words = labels[language];
        await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
        const account = await mockApi(page);
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language },
            }),
        );
        const base = methodComparison();
        const lateDay = {
            ...base.days![1]!,
            date: methodDate,
            forecast_slot_at: "2026-11-10T14:50:00Z",
            plan_state: "late" as const,
            compared_intervals: 1,
            forecast_error_total_mwh: 0.5,
            forecast_error_average_mwh: 0.5,
            plan_error_total_mwh: null,
            plan_error_average_mwh: null,
            lower_error: null,
            hours: [comparisonHour(methodDate, 11, 20.5, 20.0)],
        };
        const latePayload = {
            ...base,
            start_date: methodDate,
            end_date: methodDate,
            requested_days: 1,
            compared_days: 1,
            compared_intervals: 1,
            forecast_times: ["17:50", "09:50"],
            forecast_time: "17:50",
            plan_state: "late" as const,
            forecast_error_total_mwh: 0.5,
            forecast_error_average_mwh: 0.5,
            plan_error_total_mwh: null,
            plan_error_average_mwh: null,
            lower_error: null,
            days: [lateDay],
        };
        await page.route("**/plants/21/performance/**", (route) =>
            route.fulfill({ json: latePayload }),
        );
        for (const width of [390, 1280]) {
            await page.setViewportSize({ width, height: 844 });
            await page.goto(
                `${address}&start=${methodDate}&end=${methodDate}&time=17%3A50`,
            );
            const card = page.locator(".comparison-error-card");
            await expect(card).toBeVisible();
            const planRow = card.locator("tbody tr").nth(1);
            await expect(planRow).toContainText(words.after1530);
            const hourlyHeaders = page.locator(".comparison-hours thead th");
            await expect(hourlyHeaders).toHaveText(
                language === "tr"
                    ? ["Saat", "Gerçekleşen", "Pyracast", "Fark"]
                    : ["Hour", "Actual", "Pyracast", "Difference"],
            );
            await expect(page.locator(".comparison-hours")).not.toContainText(
                "KGÜP",
            );
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBeLessThanOrEqual(width);
            expect(await accessibilityViolations(page)).toEqual([]);
        }
    });
}

test("a chosen forecast time absent from the range's offered times stays in the picker", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
    await mockApi(page);
    await page.route("**/plants/21/performance/**", (route) =>
        route.fulfill({
            json: {
                ...methodComparison(),
                forecast_times: ["09:50", "08:50"],
                forecast_time: "07:50",
            },
        }),
    );
    await page.goto(`${address}${range}&time=07%3A50`);
    const select = page.getByLabel("Forecast time", { exact: true });
    await expect(select).toHaveValue("07:50");
    await expect(select.locator("option")).toHaveText([
        "Automatic",
        "09:50",
        "08:50",
        "07:50",
    ]);
});
// trial

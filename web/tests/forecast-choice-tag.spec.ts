import { accessibilityViolations } from "./support/accessibility";
import { expect, test, type Page } from "./support/test";
import {
    forecastIssue,
    methodComparison,
    methodDate,
    plantPath,
    publishedForecast,
} from "./support/forecast-series";
import {
    mockApi,
    paged,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";

const labels = {
    en: {
        closest: "Closest to actual of recent forecasts",
        best: "Closest to actual of all forecasts",
        time: "Forecast time",
        data: /^Prepared /,
        download: "Download Excel",
        file: "generation.xlsx",
        comparison: "Comparison",
    },
    tr: {
        closest: "Son tahminlerden gerçeğe en yakın",
        best: "Tüm tahminlerden gerçeğe en yakın",
        time: "Tahmin saati",
        data: /^Hazırlandı /,
        download: "Excel indir",
        file: "uretim.xlsx",
        comparison: "Karşılaştırma",
    },
};

async function openWorkspace(
    page: Page,
    language: "en" | "tr",
    role: "admin" | "viewer",
) {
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
            json: paged([tenantRow({ id: 1, name: "Sunfield Energy", role })]),
        }),
    );
}

async function assertNoOverflow(page: Page) {
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(390);
}

for (const language of ["en", "tr"] as const) {
    const words = labels[language];
    for (const [pattern, slots, compared] of [
        [
            "two mornings",
            ["2026-11-10T05:40:00Z", "2026-11-09T05:40:00Z"],
            false,
        ],
        ["only catch-up", ["2026-11-10T06:25:00Z"], false],
        [
            "older morning and catch-up",
            ["2026-11-10T06:25:00Z", "2026-11-09T05:40:00Z"],
            false,
        ],
        [
            "same morning and catch-up",
            ["2026-11-10T06:25:00Z", "2026-11-10T05:40:00Z"],
            true,
        ],
    ] as const) {
        test(`past forecasts keep their update time for ${pattern} in ${language}`, async ({
            page,
        }) => {
            await openWorkspace(page, language, "viewer");
            await page.route("**/plants/21/forecast/**", (route) => {
                const best =
                    new URL(route.request().url()).searchParams.get(
                        "selection_mode",
                    ) === "best";
                return route.fulfill({
                    json: {
                        ...publishedForecast(60),
                        selection: {
                            mode: best ? "best" : "auto",
                            rule:
                                best || compared
                                    ? "closest_to_production"
                                    : "latest",
                            forecast_id: 1,
                            options: slots.map((slot, index) => ({
                                forecast_id: index + 1,
                                fetched_at: slot,
                                slot_at: slot,
                            })),
                        },
                    },
                });
            });
            await page.goto(`${plantPath}/forecast/?date=${methodDate}`);
            const panel = page.locator("section.panel");
            await expect(panel.getByText(words.data)).toBeVisible();
            await expect(
                panel.getByText(words.closest, { exact: true }),
            ).toHaveCount(0);
            const select = page.getByLabel(words.time, { exact: true });
            if (slots.length === 1) {
                await expect(select).toHaveCount(0);
            } else {
                await expect(select).toBeVisible();
                if (pattern === "two mornings") {
                    const entries = select
                        .locator("option")
                        .filter({ hasText: "08:40" });
                    await expect(entries).toHaveCount(2);
                    const [first, second] = await entries.allTextContents();
                    expect(first).not.toBe(second);
                    await select.selectOption("best");
                    await expect(select).toHaveValue("best");
                    await expect(
                        panel.getByText(words.best, { exact: true }),
                    ).toHaveCount(0);
                }
            }
            await assertNoOverflow(page);
            if (pattern === "two mornings")
                expect(await accessibilityViolations(page)).toEqual([]);
        });
    }
    for (const role of ["admin", "viewer"] as const) {
        for (const mode of ["auto", "best", "manual", "past-latest"] as const) {
            test(`the data line shows the ${mode} forecast time for a ${role} in ${language}`, async ({
                page,
            }) => {
                await openWorkspace(page, language, role);
                await page.route("**/plants/21/forecast/**", (route) => {
                    const query = new URL(route.request().url()).searchParams;
                    const date = query.get("date") ?? methodDate;
                    const selectionMode = query.has("forecast_id")
                        ? "manual"
                        : query.get("selection_mode") === "best"
                          ? "best"
                          : "auto";
                    return route.fulfill({
                        json: {
                            ...publishedForecast(60),
                            date,
                            selection: {
                                mode: selectionMode,
                                rule:
                                    selectionMode === "manual"
                                        ? null
                                        : mode === "past-latest"
                                          ? "latest"
                                          : "closest_to_production",
                                forecast_id: 1,
                                options: [
                                    {
                                        forecast_id: 1,
                                        fetched_at: forecastIssue.issued_at,
                                        slot_at: forecastIssue.slot_at,
                                    },
                                    {
                                        forecast_id: 2,
                                        fetched_at: "2026-11-10T05:57:00Z",
                                        slot_at: "2026-11-10T05:50:00Z",
                                    },
                                ],
                            },
                        },
                    });
                });
                const exportQueries: string[] = [];
                await page.route("**/plants/21/forecast/export/**", (route) => {
                    exportQueries.push(new URL(route.request().url()).search);
                    return route.fulfill({
                        status: 200,
                        contentType:
                            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        body: "forecast-workbook",
                    });
                });
                await page.goto(`${plantPath}/forecast/?date=${methodDate}`);
                const panel = page.locator("section.panel");
                const select = page.getByLabel(words.time, { exact: true });
                if (mode === "manual" || mode === "best") {
                    const token =
                        mode === "manual"
                            ? "forecast_id=1"
                            : "selection_mode=best";
                    const response = page.waitForResponse((answer) =>
                        answer.url().includes(token),
                    );
                    await select.selectOption(mode === "manual" ? "1" : "best");
                    expect((await response).ok()).toBe(true);
                }
                await expect(panel.getByText(words.data)).toBeVisible();
                await expect(
                    panel.getByText(words.closest, { exact: true }),
                ).toHaveCount(0);
                await expect(
                    panel.getByText(words.best, { exact: true }),
                ).toHaveCount(0);
                if (mode === "auto" || mode === "best") {
                    const file = page.waitForEvent("download");
                    await panel
                        .getByRole("button", { name: words.download })
                        .click();
                    expect((await file).suggestedFilename()).toBe(
                        `pyracast-w1-sunfield-energy-p11-east-array-${methodDate}-20261110T0900-${words.file}`,
                    );
                    expect(exportQueries).toEqual([
                        mode === "best"
                            ? `?date=${methodDate}&resolution_minutes=60&selection_mode=best`
                            : `?date=${methodDate}&resolution_minutes=60`,
                    ]);
                }
                await assertNoOverflow(page);
            });
        }
        test(`Comparison has no closeness tag even if older data includes a selection rule for a ${role} in ${language}`, async ({
            page,
        }) => {
            await openWorkspace(page, language, role);
            await page.route("**/plants/21/performance/**", (route) => {
                const result = methodComparison();
                return route.fulfill({
                    json: {
                        ...result,
                        days: result.days?.map((day) => ({
                            ...day,
                            rule: "closest_to_production",
                        })),
                    },
                });
            });
            await page.goto(`${plantPath}/production/?view=comparison`);
            const panel = page.locator("section").filter({
                has: page.getByRole("heading", {
                    name: words.comparison,
                    exact: true,
                }),
            });
            await expect(
                panel.locator(".comparison-score").first(),
            ).toBeVisible();
            await expect(
                panel.getByText(words.closest, { exact: true }),
            ).toHaveCount(0);
            await assertNoOverflow(page);
        });
    }
}

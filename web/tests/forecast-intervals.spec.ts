import { expect, test, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import { readFile } from "node:fs/promises";
import Papa from "papaparse";
import { routeHourlyForecast } from "./support/forecast-series";
import {
    accountWith,
    mockApi,
    region,
    sessionIdentity,
} from "./support/workspace";

const start = Date.parse("2026-11-14T09:00:00Z");
function intervals() {
    return Array.from({ length: 2 }, (_, index) => ({
        start: new Date(start + index * 3_600_000).toISOString(),
        end: new Date(start + (index + 1) * 3_600_000).toISOString(),
        mean_power_mw: 2,
        energy_mwh: 2,
        quality_flags: [] as string[],
    }));
}
async function openForecast(
    page: Page,
    options: {
        scenario?: "outage";
        missing?: boolean;
        flagged?: boolean;
        language?: "en" | "tr";
        unavailable?: boolean;
        qualityFlags?: string[];
    } = {},
) {
    const { scenario, missing, flagged } = options;
    const account = await mockApi(page);
    if (options.language === "tr") {
        account.current = accountWith({ language_preference: "tr" });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language: "tr" },
            }),
        );
    }
    const requests = await routeHourlyForecast(page, () => {
        if (options.unavailable)
            return {
                date: "2026-11-14",
                timezone: region.timezone,
                freshness: "missing",
                forecast_reasons: [],
                result: null,
            };
        const rows = intervals().map((row, index) => ({
            ...row,
            mean_power_mw: missing
                ? index === 0
                    ? 0
                    : null
                : row.mean_power_mw,
            energy_mwh: missing ? (index === 0 ? 0 : null) : row.energy_mwh,
            quality_flags: flagged && index === 0 ? ["normal_test_flag"] : [],
        }));
        if (missing) {
            const [template] = rows;
            if (!template)
                throw new Error("The forecast fixture has no interval.");
            rows.push({
                ...template,
                start: "2026-11-14T11:00:00Z",
                end: "2026-11-14T12:00:00Z",
            });
        }
        const result = {
            start: "2026-11-13T21:00:00Z",
            end: "2026-11-14T21:00:00Z",
            complete: !missing,
            energy_mwh: missing ? null : 4,
            partial_energy_mwh: missing ? 0 : 4,
            quality_flags: options.qualityFlags ?? [],
            intervals: rows,
        };
        return {
            date: "2026-11-14",
            timezone: region.timezone,
            freshness: "fresh",
            issue: {
                slot_at: "2026-11-13T18:00:00Z",
                issued_at: "2026-11-13T18:10:00Z",
            },
            result,
            ...(scenario
                ? {
                      [`${scenario}_scenario`]: {
                          status: "estimated",
                          performance_ratio: 0.5,
                          window_start: "2026-11-01",
                          window_end: "2026-11-13",
                          days: [],
                          result: {
                              ...result,
                              energy_mwh: 2,
                              intervals: rows.map((row, index) => ({
                                  ...row,
                                  mean_power_mw: 1,
                                  energy_mwh: 1,
                                  quality_flags:
                                      flagged && index === 1
                                          ? ["affected_test_flag"]
                                          : [],
                              })),
                          },
                      },
                  }
                : {}),
        };
    });
    await page.goto("/app/");
    await page.getByRole("button", { name: /East array/ }).click();
    return requests;
}

const panel = (page: Page) => page.locator("section.panel");

for (const language of ["en", "tr"] as const) {
    test(`the hourly forecast rows are visible on arrival in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await openForecast(page, { language });
        const table = page.getByRole("table", {
            name: language === "tr" ? "Saatlik değerler" : "Hourly values",
        });
        await expect(table).toBeVisible();
        await expect(table.locator("tbody tr")).toHaveCount(2);
        await expect(page.locator(".interval-details > summary")).toHaveText(
            language === "tr" ? "Saatlik değerler" : "Hourly values",
        );
        await page.locator(".interval-details > summary").click();
        await expect(table).toBeHidden();
    });

    test(`a day without a forecast has no interval table in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await openForecast(page, { language, unavailable: true });
        await expect(
            panel(page).getByText(
                language === "tr"
                    ? "Bu gün için tahmin verisi yok."
                    : "No forecast data for this day.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(page.locator(".interval-details")).toHaveCount(0);
    });
}

test("an issued forecast in Turkish stays readable on mobile with only the time and forecast columns", async ({
    page,
}, testInfo) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await openForecast(page, { language: "tr" });
    await expect(
        panel(page).getByRole("heading", { name: "Üretim tahmini" }),
    ).toBeVisible();
    await expect(panel(page).getByText(/^Tahmin verisi: /)).toBeVisible();
    await expect(panel(page).locator(".tag")).toHaveCount(0);
    const table = page.getByRole("table", { name: "Saatlik değerler" });
    await expect(table.getByRole("columnheader")).toHaveText([
        "Saat",
        "Tahmin (MWh)",
    ]);
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= innerWidth,
        ),
    ).toBe(true);
    await page.screenshot({
        path: testInfo.outputPath("forecast-tr-mobile.png"),
        fullPage: true,
    });
});

const internalFlags = [
    "mixed_estimated_actual_vintages",
    "assumed_tracker_geometry",
    "provisional_production_calibration",
    "unvalidated_reference_transfer",
];

for (const language of ["en", "tr"] as const) {
    test(`the forecast tab shows no internal tags or source details in ${language === "en" ? "English" : "Turkish"}`, async ({
        page,
    }) => {
        await openForecast(page, { language, qualityFlags: internalFlags });
        await expect(
            panel(page).getByRole("heading", {
                name:
                    language === "en"
                        ? "Generation forecast"
                        : "Üretim tahmini",
            }),
        ).toBeVisible();
        await expect(panel(page).locator(".tag")).toHaveCount(0);
        await expect(panel(page).locator("details.provenance")).toHaveCount(0);
        await expect(
            panel(page).getByText(
                language === "en" ? "Source & quality" : "Kaynak ve kalite",
            ),
        ).toHaveCount(0);
        await expect(panel(page).locator(".stat")).toHaveCount(1);
    });
}

test("an issued forecast uses its update time in the CSV filename", async ({
    page,
}, testInfo) => {
    await openForecast(page);
    await expect(
        panel(page).getByRole("heading", {
            name: "Generation forecast",
        }),
    ).toBeVisible();
    await expect(panel(page).getByText(/^Forecast data: /)).toHaveText(
        "Forecast data: 13 Nov 2026, 21:00",
    );
    await expect(panel(page).getByText(/^Satellite data: /)).toHaveCount(0);
    await expect(panel(page).locator(".tag")).toHaveCount(0);
    const table = page.getByRole("table");
    await expect(table.getByRole("columnheader")).toHaveText([
        "Time",
        "Forecast (MWh)",
    ]);
    await expect(
        page.getByRole("table", { name: "Hourly values" }),
    ).toBeVisible();
    await expect(table.getByRole("row")).toHaveCount(3);
    const download = page.waitForEvent("download");
    await page
        .getByRole("button", { name: "Download CSV", exact: true })
        .click();
    const file = await download;
    expect(file.suggestedFilename()).toBe(
        "pyracast-w1-sunfield-energy-p11-east-array-2026-11-14-20261113T2100-generation.csv",
    );
    const records = Papa.parse<Record<string, string>>(
        await readFile(await file.path(), "utf8"),
        { header: true, skipEmptyLines: true },
    );
    expect(records.meta.fields).toEqual([
        "Workspace",
        "Plant",
        "Start",
        "End",
        "Forecast (MWh)",
        "Average power (MW)",
        "Panel capacity (MWp)",
        "Power limit (MW)",
        "Limit basis",
        "Meter point",
        "History from",
        "History through",
        "Measured history days",
    ]);
    expect(records.data.map((row) => row["Forecast (MWh)"])).toEqual([
        "2.000",
        "2.000",
    ]);
    await page.screenshot({
        path: testInfo.outputPath("forecast-intervals.png"),
        fullPage: true,
    });
});

test("generation intervals show energy without redundant visible power columns", async ({
    page,
}) => {
    const requests = await openForecast(page);
    await expect(page.getByLabel("Interval", { exact: true })).toHaveCount(0);
    await expect(page.getByText(/CSV includes all/)).toHaveCount(0);
    await expect(
        page.getByRole("checkbox", { name: "Show full day", exact: true }),
    ).toBeVisible();
    const table = page.getByRole("table", { name: "Hourly values" });
    await expect(table.getByRole("columnheader")).toHaveText([
        "Time",
        "Forecast (MWh)",
    ]);
    await expect(
        table.getByRole("cell").filter({ hasText: "12:00–13:00" }),
    ).toBeVisible();
    await expect(table.locator(".interval-value")).toHaveText([
        "2.000",
        "2.000",
    ]);
    await expect(table.getByRole("row").nth(1)).toContainText(
        "Average power: 2.00 MW.",
    );
    await expect(page.locator(".interval-notes")).toHaveCount(0);
    await expect(
        page.getByText("— means no value.", { exact: true }),
    ).toHaveCount(0);
    await expect(
        page.getByRole("img", { name: "Average power (MW)", exact: true }),
    ).toBeVisible();
    const download = page.waitForEvent("download");
    await page
        .getByRole("button", { name: "Download CSV", exact: true })
        .click();
    const records = Papa.parse<Record<string, string>>(
        await readFile(await (await download).path(), "utf8"),
        { header: true, skipEmptyLines: true },
    );
    expect(records.data).toHaveLength(2);
    expect(records.data[0]).toMatchObject({
        Start: "2026-11-14T12:00:00+03:00",
        End: "2026-11-14T13:00:00+03:00",
        "Average power (MW)": "2",
        "Forecast (MWh)": "2.000",
    });
    expect(
        new Set(requests.map((query) => query.get("resolution_minutes"))),
    ).toEqual(new Set(["60"]));
});

for (const scenario of ["outage"] as const) {
    test(`${scenario} keeps both energies in the table without interval notes`, async ({
        page,
    }, testInfo) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await openForecast(page, { scenario, flagged: true });
        await expect(page.getByText(/Green: normal capacity/)).toHaveCount(0);
        await expect(
            page.getByRole("img", { name: "Average power (MW)", exact: true }),
        ).toBeVisible();
        await expect(page.locator(".chart-legend")).toHaveText(
            "Without full outageWith full outage",
        );
        const table = page.getByRole("table");
        await expect(table.getByRole("columnheader")).toHaveText([
            "Time",
            "Without full outage (MWh)",
            "With full outage (MWh)",
        ]);
        await expect(table.locator(".interval-value")).toHaveText([
            "2.000",
            "1.000",
            "2.000",
            "1.000",
        ]);
        await expect(table).not.toContainText("test flag");
        await expect(page.locator(".interval-notes")).toHaveCount(0);
        await expect(page.getByText(/test flag/)).toHaveCount(0);
        expect(
            await table.evaluate(
                (element) => element.scrollWidth <= element.clientWidth,
            ),
        ).toBe(true);
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(390);
        expect(
            await table
                .locator("tbody td")
                .nth(1)
                .evaluate((element) => getComputedStyle(element).textAlign),
        ).toBe("right");
        const scan = await accessibilityViolations(page);
        expect(scan).toEqual([]);
        await page.screenshot({
            path: testInfo.outputPath("intervals-mobile-390.png"),
            fullPage: true,
        });
        await page.setViewportSize({ width: 1280, height: 900 });
        await page.screenshot({
            path: testInfo.outputPath("intervals-desktop.png"),
            fullPage: true,
        });
        await page.setViewportSize({ width: 320, height: 844 });
        expect(
            await table.evaluate(
                (element) => element.scrollWidth <= element.clientWidth,
            ),
        ).toBe(true);
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(320);
        const download = page.waitForEvent("download");
        await page
            .getByRole("button", { name: "Download CSV", exact: true })
            .click();
        const records = Papa.parse<Record<string, string>>(
            await readFile(await (await download).path(), "utf8"),
            { header: true, skipEmptyLines: true },
        );
        expect(records.meta.fields).toEqual([
            "Workspace",
            "Plant",
            "Start",
            "End",
            "Without full outage (MWh)",
            "With full outage (MWh)",
            "Average power without full outage (MW)",
            "Average power with full outage (MW)",
            "Panel capacity (MWp)",
            "Power limit (MW)",
            "Limit basis",
            "Meter point",
            "History from",
            "History through",
            "Measured history days",
        ]);
        expect(records.data[0]).toMatchObject({
            "Without full outage (MWh)": "2.000",
            "With full outage (MWh)": "1.000",
            "Average power without full outage (MW)": "2",
            "Average power with full outage (MW)": "1",
        });
    });
}

test("generation distinguishes zero from unavailable interval values and gives no total for missing hours", async ({
    page,
}) => {
    await openForecast(page, { missing: true });
    await expect(
        page.getByText("Data is missing for some hours.", { exact: true }),
    ).toBeVisible();
    await expect(
        page.locator(".stat", { hasText: "Daily total" }).locator("strong"),
    ).toHaveText("— MWh");
    const table = page.getByRole("table");
    await expect(table.getByRole("columnheader")).toHaveText([
        "Time",
        "Forecast (MWh)",
    ]);
    await expect(table.locator(".interval-value")).toHaveText([
        "0.000",
        "—",
        "0.000",
    ]);
    await expect(table.getByRole("cell", { name: /No value\./ })).toHaveCount(
        1,
    );
    await expect(
        page.getByText("— means no value.", { exact: true }),
    ).toBeVisible();
    await page
        .getByRole("checkbox", {
            name: "Show full day",
        })
        .check();
    await expect(table.getByRole("row")).toHaveCount(6);
    await expect(table.locator(".interval-value")).toHaveText([
        "—",
        "0.000",
        "—",
        "0.000",
        "—",
    ]);
    await expect(page.locator(".interval-notes")).toHaveCount(0);
});

for (const language of ["en", "tr"] as const) {
    test(`forecast hourly table renders fixed hourly decimals in ${language}`, async ({
        page,
    }) => {
        const account = await mockApi(page);
        if (language === "tr") {
            account.current = accountWith({ language_preference: "tr" });
            await page.route("**/api/session/", (route) =>
                route.fulfill({
                    json: {
                        ...sessionIdentity(account.current),
                        language: "tr",
                    },
                }),
            );
        }
        await routeHourlyForecast(page, () => ({
            date: "2026-11-14",
            timezone: region.timezone,
            freshness: "fresh",
            issue: {
                slot_at: "2026-11-13T18:00:00Z",
                issued_at: "2026-11-13T18:10:00Z",
            },
            result: {
                start: "2026-11-13T21:00:00Z",
                end: "2026-11-14T21:00:00Z",
                complete: true,
                energy_mwh: 3.5,
                partial_energy_mwh: 3.5,
                quality_flags: [],
                intervals: [
                    {
                        start: "2026-11-14T09:00:00Z",
                        end: "2026-11-14T10:00:00Z",
                        mean_power_mw: 2,
                        energy_mwh: 2,
                        quality_flags: [],
                    },
                    {
                        start: "2026-11-14T10:00:00Z",
                        end: "2026-11-14T11:00:00Z",
                        mean_power_mw: 1.5,
                        energy_mwh: 1.5,
                        quality_flags: [],
                    },
                ],
            },
        }));
        await page.goto("/app/");
        await page.getByRole("button", { name: /East array/ }).click();
        const table = page.getByRole("table", {
            name: language === "tr" ? "Saatlik değerler" : "Hourly values",
        });
        await expect(table.locator(".interval-value")).toHaveText(
            language === "en" ? ["2.000", "1.500"] : ["2,000", "1,500"],
        );
    });
}

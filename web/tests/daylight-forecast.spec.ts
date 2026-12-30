import { expect, test } from "./support/test";
import type { Page } from "@playwright/test";
import {
    accountWith,
    mockApi,
    paged,
    region,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";

const stat = (page: Page) => page.locator(".day-total").first();

function forecastResult(complete = true) {
    return {
        start: "2026-11-13T21:00:00Z",
        end: "2026-11-14T21:00:00Z",
        complete: false,
        coverage_fraction: (complete ? 20.5 : 20) / 24,
        coverage_seconds: 73800,
        quality_flags: [],
        energy_mwh: null,
        partial_energy_mwh: complete ? 30 : 28.5,
        daylight: {
            policy: "astral-3.2-sea-level-v1",
            energy_scope: "whole_native_intervals",
            status: "normal",
            sunrise: "2026-11-14T04:15:00Z",
            sunset: "2026-11-14T13:45:00Z",
            windows: [
                { start: "2026-11-14T04:15:00Z", end: "2026-11-14T13:45:00Z" },
            ],
            duration_seconds: 34200,
            coverage_seconds: 34200,
            valid_coverage_seconds: complete ? 34200 : 32400,
            coverage_fraction: complete ? 1 : 18 / 19,
            input_coverage_fraction: complete ? 1 : 18 / 19,
            complete,
            energy_mwh: complete ? 30 : null,
            partial_energy_mwh: complete ? 30 : 28.5,
        },
        intervals: Array.from({ length: 48 }, (_, index) => {
            const start =
                Date.parse("2026-11-13T21:00:00Z") + index * 1_800_000;
            const missing = index < 7 || (!complete && index === 15);
            const generating = index >= 14 && index < 34;
            return {
                start: new Date(start).toISOString(),
                end: new Date(start + 1_800_000).toISOString(),
                mean_power_mw: missing ? null : generating ? 3 : 0,
                energy_mwh: missing ? null : generating ? 1.5 : 0,
            };
        }),
    };
}

test("an outage of unknown effect leaves the day with its forecast", async ({
    page,
}) => {
    const affected = forecastResult(false);
    Object.assign(affected.daylight, {
        coverage_fraction: 0,
        valid_coverage_seconds: 0,
        partial_energy_mwh: 0,
    });
    affected.intervals = affected.intervals.map((row) => ({
        ...row,
        mean_power_mw: null,
        energy_mwh: null,
    }));
    await openForecast(page, forecastResult(), {
        outage_scenario: { status: "unknown_impact", result: affected },
    });
    await expect(page.locator(".day-total")).toHaveCount(1);
    await expect(stat(page)).toContainText("30.000");
});

test("generation preserves a complete zero energy estimate", async ({
    page,
}) => {
    const result = forecastResult();
    result.intervals = result.intervals.map((row) => ({
        ...row,
        mean_power_mw: row.mean_power_mw == null ? null : 0,
        energy_mwh: row.energy_mwh == null ? null : 0,
    }));
    Object.assign(result, {
        complete: true,
        coverage_fraction: 1,
        energy_mwh: 0,
    });
    Object.assign(result.daylight, { energy_mwh: 0 });
    await openForecast(page, result);
    await expect(stat(page)).toContainText("0.000");
    await expect(page.getByRole("status")).toHaveCount(0);
});

async function openForecast(
    page: Page,
    result: Record<string, unknown>,
    scenario: Record<string, unknown> = {},
    {
        member = false,
        language = "en",
    }: { member?: boolean; language?: "en" | "tr" } = {},
) {
    const account = await mockApi(page);
    if (language === "tr") {
        account.current = accountWith({ language_preference: "tr" });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language: "tr" },
            }),
        );
    }
    if (member)
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({
                json: paged([
                    tenantRow({
                        id: 1,
                        name: "Sunfield Energy",
                        role: "viewer",
                    }),
                ]),
            }),
        );
    await page.route("**/plants/21/forecast/**", (route) =>
        route.fulfill({
            json: {
                date: "2026-11-14",
                timezone: region.timezone,
                source_kind: "forecast",
                freshness: "fresh",
                result,
                ...scenario,
            },
        }),
    );
    await page.goto("/app/");
    await page
        .getByRole("link", { name: /East array|Antalya solar park/ })
        .click();
}

test("generation shows complete daylight energy despite missing night", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await openForecast(page, forecastResult());
    await expect(stat(page)).toContainText("30.000");
    await expect(page.getByRole("status")).toHaveCount(0);
    await expect(
        page.getByText(
            "Energy includes whole source intervals overlapping daylight.",
        ),
    ).toHaveCount(0);
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(390);
});

test("generation gives no total for missing daylight hours", async ({
    page,
}) => {
    await openForecast(page, forecastResult(false));
    await expect(page.getByRole("status")).toHaveText(
        "Data is missing for some hours.",
    );
    await expect(page.locator(".day-total")).toHaveCount(0);
    await expect(page.getByText(/Partial estimate/)).toHaveCount(0);
});

test("a past issued forecast shows its daylight total", async ({ page }) => {
    await page.clock.setFixedTime(new Date("2026-11-20T12:00:00Z"));
    await openForecast(page, forecastResult(), { freshness: "archived" });
    await page.getByLabel("Day", { exact: true }).fill("2026-11-14");
    await expect(page.getByRole("status")).toHaveCount(0);
    await expect(stat(page)).toContainText("30.000");
});

test("a missing boundary interval gives no total despite full daylight coverage", async ({
    page,
}) => {
    const result = forecastResult(false);
    Object.assign(result.daylight, {
        coverage_fraction: 1,
        valid_coverage_seconds: 34200,
    });
    await openForecast(page, result);
    await expect(page.locator(".day-total")).toHaveCount(0);
    await expect(page.getByRole("status")).toHaveText(
        "Data is missing for some hours.",
    );
});

test("polar night shows no daylight without a complete zero total", async ({
    page,
}) => {
    const result = forecastResult();
    Object.assign(result.daylight, {
        status: "polar_night",
        duration_seconds: 0,
        coverage_seconds: 0,
        valid_coverage_seconds: 0,
        coverage_fraction: null,
        complete: false,
        energy_mwh: null,
        partial_energy_mwh: 0,
    });
    await openForecast(page, result);
    await expect(
        page.getByText("No daylight on this date.", { exact: true }),
    ).toBeVisible();
    await expect(page.locator(".day-total")).toHaveCount(0);
    await expect(page.getByRole("status")).toHaveCount(0);
});

test("the forecast with a full stop and the other figure show their daylight energy", async ({
    page,
}) => {
    const affected = forecastResult();
    affected.intervals = affected.intervals.map((row) => ({
        ...row,
        mean_power_mw: row.mean_power_mw == null ? null : row.mean_power_mw / 2,
        energy_mwh: row.energy_mwh == null ? null : row.energy_mwh / 2,
    }));
    Object.assign(affected.daylight, { energy_mwh: 15 });
    await openForecast(page, forecastResult(), {
        outage_scenario: { status: "estimated", result: affected },
        other_figure: { assumption: "outage_over", result: forecastResult() },
    });
    await expect(page.locator(".day-total").nth(0)).toContainText("15.000");
    await expect(page.locator(".day-total").nth(1)).toContainText("30.000");
});

for (const member of [false, true]) {
    test(`an outage of unknown effect is named as left out and ${member ? "tells a member nothing to enter" : "links the administrator to the outage record"}`, async ({
        page,
    }) => {
        const affected = forecastResult(false);
        Object.assign(affected.daylight, { partial_energy_mwh: 12 });
        await openForecast(
            page,
            forecastResult(),
            {
                outage_scenario: {
                    status: "unknown_impact",
                    incidents: [{ id: 77, effect: "unknown" }],
                    result: affected,
                },
            },
            { member },
        );
        const notice = page.locator("section.panel").getByRole("status");
        await expect(notice).toHaveText(
            member
                ? "An outage of unknown effect is not included in the forecast."
                : "An outage of unknown effect is not included in the forecast. Enter the stations out or the panel capacity still in service in the outage record to update the forecast.",
        );
        if (!member) {
            await expect(
                notice.getByRole("link", { name: "outage record" }),
            ).toHaveAttribute("href", "/app/w/1/plants/11/outages/#outage-77");
        }
    });
}

test("an unknown-impact outage without incident ids still links administrators to the Outages tab", async ({
    page,
}) => {
    const affected = forecastResult(false);
    await openForecast(page, forecastResult(), {
        outage_scenario: {
            status: "unknown_impact",
            incidents: [],
            result: affected,
        },
    });
    const notice = page.locator("section.panel").getByRole("status");
    await expect(
        notice.getByRole("link", { name: "outage record" }),
    ).toHaveAttribute("href", "/app/w/1/plants/11/outages/");
});

test("mixed full-stop and unknown-impact outages keep full-stop zeros when complete and fall back to normal when incomplete", async ({
    page,
}) => {
    const startMs = Date.parse("2026-11-13T21:00:00Z");
    const makeRow = (hour: number, value: number | null) => ({
        start: new Date(startMs + hour * 3_600_000).toISOString(),
        end: new Date(startMs + (hour + 1) * 3_600_000).toISOString(),
        mean_power_mw: value,
        energy_mwh: value,
    });
    const normalIntervals = [
        makeRow(9, 4),
        makeRow(10, 5),
        makeRow(12, 6),
        makeRow(14, 7),
    ];
    const mixedAffectedIntervals = [
        makeRow(9, 4), // unaffected
        makeRow(10, 0), // known full stop
        makeRow(12, 6), // unaffected
        makeRow(14, null), // unknown effect
    ];
    const normal = {
        ...forecastResult(true),
        complete: true,
        energy_mwh: 22,
        daylight: { ...forecastResult(true).daylight, energy_mwh: 22 },
        intervals: normalIntervals,
    };
    const incompleteAffected = {
        ...forecastResult(false),
        complete: false,
        energy_mwh: null,
        daylight: {
            ...forecastResult(false).daylight,
            complete: false,
            energy_mwh: null,
        },
        intervals: mixedAffectedIntervals,
    };
    await openForecast(page, normal, {
        outage_scenario: {
            status: "estimated",
            incidents: [
                { id: 10, effect: "plant_stopped" },
                { id: 11, effect: "unknown" },
            ],
            result: incompleteAffected,
        },
    });
    // An incomplete outage scenario over a complete forecast falls back to the normal figure, matching mail.
    await expect(stat(page)).toContainText("22.000");
    await expect(page.locator(".chart-legend")).toHaveCount(0);
    await expect(
        page
            .getByRole("table", { name: "Hourly values" })
            .locator("tbody th")
            .first(),
    ).toHaveText("Forecast");
    await expect(
        page
            .getByRole("table", { name: "Hourly values" })
            .locator(".interval-value"),
    ).toHaveText([
        "—",
        "—",
        "4.000",
        "5.000",
        "—",
        "6.000",
        "—",
        "7.000",
        "—",
        "—",
    ]);
    await expect(
        page.locator("section.panel").getByRole("status"),
    ).toContainText(
        "An outage of unknown effect is not included in the forecast.",
    );

    // Live full stop alongside an unknown-effect outage keeps full-stop zeros and leaves unknown hours at their forecast.
    const completeAffected = {
        ...normal,
        energy_mwh: 17,
        daylight: { ...normal.daylight, complete: true, energy_mwh: 17 },
        intervals: [
            makeRow(9, 4),
            makeRow(10, 0),
            makeRow(12, 6),
            makeRow(14, 7),
        ],
    };
    await openForecast(page, normal, {
        outage_scenario: {
            status: "estimated",
            incidents: [
                { id: 10, effect: "plant_stopped" },
                { id: 12, effect: "unknown" },
            ],
            result: completeAffected,
        },
    });
    await expect(stat(page)).toContainText("17.000");
    await expect(
        page
            .getByRole("table", { name: "Hourly values" })
            .locator(".interval-value"),
    ).toHaveText([
        "—",
        "—",
        "4.000",
        "0.000",
        "—",
        "6.000",
        "—",
        "7.000",
        "—",
        "—",
    ]);
    await expect(
        page.locator("section.panel").getByRole("status"),
    ).toContainText(
        "An outage of unknown effect is not included in the forecast.",
    );
});

const rounded = {
    en: {
        totals: [/1\.235/, /3\.142/],
        tooltip: /Forecast 1\.235 · Without an outage 3\.142 MWh$/,
        described: [
            /Average power: 1\.23\u00a0MW\.$/,
            /Average power: 3\.14\u00a0MW\.$/,
        ],
    },
    tr: {
        totals: [/1,235/, /3,142/],
        tooltip: /Tahmin 1,235 · Kesintisiz 3,142 MWh$/,
        described: [
            /Ortalama güç: 1,23\u00a0MW\.$/,
            /Ortalama güç: 3,14\u00a0MW\.$/,
        ],
    },
} as const;

const hour = { start: "2026-11-14T09:00:00Z", end: "2026-11-14T10:00:00Z" };

for (const language of ["en", "tr"] as const) {
    test(`generation summaries in ${language} keep the decimals of total and hour and the unit beside the number`, async ({
        page,
    }) => {
        const text = rounded[language];
        const result = {
            start: "2026-11-13T21:00:00Z",
            end: "2026-11-14T21:00:00Z",
            complete: true,
            coverage_fraction: 1,
            energy_mwh: 237.773,
            quality_flags: [],
            intervals: [
                { ...hour, mean_power_mw: 3.14159, energy_mwh: 3.14159 },
            ],
        };
        await openForecast(
            page,
            result,
            {
                outage_scenario: {
                    status: "estimated",
                    incidents: [],
                    result: {
                        ...result,
                        energy_mwh: 120.456,
                        intervals: [
                            {
                                ...hour,
                                mean_power_mw: 1.23456,
                                energy_mwh: 1.23456,
                            },
                        ],
                    },
                },
                other_figure: { assumption: "no_outage", result },
            },
            { language },
        );
        await expect(page.locator(".day-total")).toContainText([
            ...text.totals,
        ]);
        await expect(page.locator(".chart-column")).toHaveAttribute(
            "title",
            text.tooltip,
        );
        await expect(page.locator("td .sr-only")).toHaveText([
            ...text.described,
        ]);
    });
}

test("an open forecast stays readable while the device is offline", async ({
    page,
    context,
}) => {
    await openForecast(page, forecastResult());
    const plant = page.getByRole("heading", { name: "East array", level: 1 });
    const chart = page.getByRole("img", { name: "Hourly production (MWh)" });
    const offlineStatus = page
        .getByRole("status")
        .filter({ hasText: "This device is offline." });
    await expect(chart).toBeVisible();
    await expect(offlineStatus).toHaveCount(0);
    const address = page.url();

    await context.setOffline(true);
    await expect(offlineStatus).toContainText(
        "This device is offline. Figures may be out of date.",
    );
    await expect(page).toHaveURL(address);
    await expect(plant).toBeVisible();
    await expect(chart).toBeVisible();

    await context.setOffline(false);
    await expect(offlineStatus).toHaveCount(0);
    await expect(page).toHaveURL(address);
    await expect(chart).toBeVisible();
});

import { expect, test } from "./support/test";
import { readFile } from "node:fs/promises";
import { mockApi, region } from "./support/workspace";

test("partial generation explains hidden missing hours", async ({ page }) => {
    await mockApi(page);
    await page.route("**/plants/21/forecast/**", (route) =>
        route.fulfill({
            json: {
                date: "2026-11-14",
                timezone: region.timezone,
                freshness: "fresh",
                result: {
                    start: "2026-11-13T21:00:00Z",
                    end: "2026-11-14T21:00:00Z",
                    complete: false,
                    coverage_fraction: 20.5 / 24,
                    energy_mwh: null,
                    partial_energy_mwh: 5,
                    intervals: [
                        {
                            start: "2026-11-14T00:30:00Z",
                            end: "2026-11-14T04:00:00Z",
                            mean_power_mw: 0,
                            energy_mwh: 0,
                        },
                        {
                            start: "2026-11-14T04:00:00Z",
                            end: "2026-11-14T15:00:00Z",
                            mean_power_mw: 1,
                            energy_mwh: 11,
                        },
                        {
                            start: "2026-11-14T15:00:00Z",
                            end: "2026-11-14T21:00:00Z",
                            mean_power_mw: 0,
                            energy_mwh: 0,
                        },
                    ],
                },
            },
        }),
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await expect(page.getByRole("main").getByRole("status")).toHaveText(
        "Data is missing for some hours.",
    );
    await page
        .getByRole("checkbox", {
            name: "Show full day",
        })
        .check();
    const missing = page.getByRole("row").filter({ hasText: "00:00–03:30" });
    await expect(
        missing.getByRole("cell", { name: "00:00–03:30", exact: true }),
    ).toBeVisible();
    await expect(missing.locator(".interval-value")).toHaveText(["—"]);
    await expect(page.locator(".interval-notes")).toHaveCount(0);
    const downloadPromise = page.waitForEvent("download");
    await page
        .getByRole("button", { name: "Download CSV", exact: true })
        .click();
    const csv = await readFile(await (await downloadPromise).path(), "utf8");
    expect(csv).not.toContain("missing_source_interval");
    expect(csv).toContain("2026-11-14T03:30:00+03:00");
});

for (const width of [320, 390]) {
    test(`an issued day with separate intervals shows one data line at ${width}px`, async ({
        page,
    }) => {
        await page.setViewportSize({ width, height: 800 });
        await mockApi(page);
        await page.route("**/plants/21/forecast/**", (route) =>
            route.fulfill({
                json: {
                    plant_id: 21,
                    date: "2026-11-11",
                    timezone: region.timezone,
                    freshness: "fresh",
                    issue: {
                        slot_at: "2026-11-11T05:00:00Z",
                        issued_at: "2026-11-11T05:15:00Z",
                    },
                    result: {
                        complete: true,
                        coverage_fraction: 1,
                        intervals: [
                            {
                                start: "2026-11-11T04:00:00Z",
                                end: "2026-11-11T04:30:00Z",
                                mean_power_mw: 0.1,
                            },
                            {
                                start: "2026-11-11T07:30:00Z",
                                end: "2026-11-11T08:00:00Z",
                                mean_power_mw: 0.5,
                            },
                        ],
                    },
                },
            }),
        );
        await page.goto("/app/");
        await page
            .getByRole("button", { name: /East array|Antalya solar park/ })
            .click();
        await expect(
            page.getByText("Forecast data: 11 Nov 2026, 08:00", {
                exact: true,
            }),
        ).toBeVisible();
        await expect(page.locator("section.panel .tag")).toHaveCount(0);
        await expect(page.getByRole("cell", { name: /^07:00–/ })).toBeVisible();
        await expect(page.getByRole("cell", { name: /^10:30–/ })).toBeVisible();
        await expect(page.getByText(/^Forecast update /)).toHaveCount(0);
        const downloadPromise = page.waitForEvent("download");
        await page
            .getByRole("button", { name: "Download CSV", exact: true })
            .click();
        const download = await downloadPromise;
        const csv = await readFile(await download.path(), "utf8");
        expect(csv).not.toContain("snapshot");
        expect(csv).not.toContain("provenance");
    });
}

test("outage comparison CSV writes both scenarios per interval without provenance", async ({
    page,
}) => {
    await mockApi(page);
    const interval = {
        start: "2026-11-11T04:00:00Z",
        end: "2026-11-11T04:30:00Z",
        mean_power_mw: 1,
        energy_mwh: 0.5,
    };
    await page.route("**/plants/21/forecast/**", (route) =>
        route.fulfill({
            json: {
                date: "2026-11-11",
                timezone: region.timezone,
                freshness: "fresh",
                result: { complete: true, intervals: [interval] },
                outage_scenario: {
                    status: "estimated",
                    result: { complete: true, intervals: [interval] },
                },
            },
        }),
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    const downloadPromise = page.waitForEvent("download");
    await page
        .getByRole("button", { name: "Download CSV", exact: true })
        .click();
    const download = await downloadPromise;
    const csv = await readFile(await download.path(), "utf8");
    const [header, row] = csv.replace(/^\uFEFF/, "").split("\r\n");
    expect(header).toBe(
        '"Workspace","Plant","Start","End","Without full outage (MWh)","With full outage (MWh)","Average power without full outage (MW)","Average power with full outage (MW)","Panel capacity (MWp)","Power limit (MW)","Limit basis","Meter point","History from","History through","Measured history days"',
    );
    expect(row).toContain(
        '"Sunfield Energy (#1)","East array (#11)","2026-11-11T07:00:00+03:00","2026-11-11T07:30:00+03:00",0.500,0.500,1,1',
    );
});

test("the forecast shows its figure without a production shortfall notice on a phone", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await mockApi(page);
    const diagnostic: unknown = {
        status: "suspected",
        evidence_state: "current",
        latest_day_status: "shortfall",
        latest_matched_day: "2026-11-13",
        latest_performance_index: 0.86,
    };
    await page.route("**/plants/21/forecast/**", (route) =>
        route.fulfill({
            json: {
                date: "2026-11-14",
                timezone: region.timezone,
                freshness: "fresh",
                result: {
                    complete: true,
                    energy_mwh: 5,
                    intervals: [
                        {
                            start: "2026-11-14T09:00:00Z",
                            end: "2026-11-14T09:30:00Z",
                            mean_power_mw: 10,
                            energy_mwh: 5,
                        },
                    ],
                },
                outage_scenario: null,
                production_diagnostic: diagnostic,
            },
        }),
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();

    await expect(
        page.getByRole("img", { name: "Average power (MW)", exact: true }),
    ).toBeVisible();
    await expect(page.getByText(/Production was .*below expected/)).toHaveCount(
        0,
    );
    await expect(
        page.getByText("If derating persists", { exact: true }),
    ).toHaveCount(0);
    await expect(page.getByRole("columnheader")).toHaveCount(2);
    await expect(page.getByRole("table").locator(".interval-value")).toHaveText(
        ["5.000"],
    );
    await expect(page.locator(".provenance")).toHaveCount(0);
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(390);

    const download = page.waitForEvent("download");
    await page
        .getByRole("button", { name: "Download CSV", exact: true })
        .click();
    const csv = await readFile(await (await download).path(), "utf8");
    expect(csv).toContain('"Average power (MW)"');
    expect(csv).not.toContain("production_diagnostic");
    expect(csv).not.toContain("With outage");
    expect(csv).not.toContain("derating_scenario");
});

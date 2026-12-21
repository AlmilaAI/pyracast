import { serveImport } from "./support/plant-screens";
import type { Request } from "@playwright/test";
import { test, expect, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import { readFile } from "node:fs/promises";
import Papa from "papaparse";
import {
    answer,
    defaultDisplayUnits,
    region,
    plant,
    user,
    paged,
    missingPerformanceDay,
    mockApi,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";
import { errorBody } from "./support/errors";
import { comparisonHour } from "./support/forecast-series";

test("mock contract: signs in with CSRF, selects region, and signs out", async ({
    page,
}) => {
    await mockApi(page, { anonymous: true });
    await page.goto("/app/");
    await page.getByLabel("Email", { exact: true }).fill(user.email);
    await page.getByLabel("Password", { exact: true }).fill("fixture-password");
    await page.locator("form").getByRole("button", { name: "Sign in" }).click();
    await expect(page.getByRole("heading", { name: "Plants" })).toBeVisible();
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await expect(
        page.getByText("No forecast for this day.", { exact: true }),
    ).toBeVisible();
    await page.getByRole("button", { name: "Sign out" }).click();
    await expect(
        page.locator("form").getByRole("button", { name: "Sign in" }),
    ).toBeVisible();
});

test("initial session has one CSRF handshake during Strict Mode and focus events", async ({
    page,
}) => {
    let requests = 0;
    let release!: () => void;
    let started!: () => void;
    const barrier = new Promise<void>((resolve) => {
        release = resolve;
    });
    const observed = new Promise<void>((resolve) => {
        started = resolve;
    });
    await page.route("**/api/session/", async (route) => {
        requests++;
        started();
        await barrier;
        await route.fulfill({
            json: { ...sessionIdentity(null), csrf_token: "one-token" },
        });
    });
    await page.goto("/app/", { waitUntil: "domcontentloaded" });
    await observed;
    await page.evaluate(() => {
        window.dispatchEvent(new Event("focus"));
        document.dispatchEvent(new Event("visibilitychange"));
    });
    release();
    await expect(
        page.locator("form").getByRole("button", { name: "Sign in" }),
    ).toBeVisible();
    expect(requests).toBe(1);
});
test("one plant request saves location and technical details before approval", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    let writes = 0;
    await page.route("**/api/tenants/1/sites/", async (route) => {
        if (route.request().method() !== "POST") return route.fallback();
        writes++;
        expect(route.request().headers()["x-csrftoken"]).toBe("signed-token");
        expect(route.request().postDataJSON()).toMatchObject({
            name: "New solar park",
            latitude: 36.5,
            longitude: 30.2,
            mount_card: "ground_fixed",
            direction: "not_sure",
            dc_capacity_mw: 130,
            permitted_power_mw: 100,
            production_start: "2025-10-01",
            licence_choice: "licensed",
            seller: "self",
            site_equipment: "none",
        });
        return route.fallback();
    });
    await page.clock.setFixedTime(new Date("2026-03-28T22:30:00Z"));
    await page.goto("/app/");
    await page.getByRole("button", { name: "Add plant", exact: true }).click();
    await page.getByLabel("Plant name", { exact: true }).fill("New solar park");
    await page.getByLabel("Latitude").fill("36.5");
    await page.getByLabel("Longitude").fill("30.2");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.getByLabel(/On land, fixed/).check();
    await page.getByLabel(/^Not sure$/).check();
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.getByRole("radio", { name: /^Licensed/ }).check();
    await page
        .getByRole("radio", { name: "The plant's own company", exact: true })
        .check();
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.getByLabel("Total panel power (DC)").fill("130");
    await page.getByLabel("Enter power (MW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("100");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    expect(writes).toBe(0);
    await page.getByRole("button", { name: "Back", exact: true }).click();
    await page.getByRole("button", { name: "Back", exact: true }).click();
    await page.getByRole("button", { name: "Back", exact: true }).click();
    await expect(page.getByLabel("Plant name", { exact: true })).toHaveValue(
        "New solar park",
    );
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await expect(page.getByLabel("Total panel power (DC)")).toHaveValue("130");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect(
        page.getByRole("heading", { name: "New solar park" }),
    ).toBeVisible();
    await expect(
        page.locator(".plant-identity .tag", { hasText: "In review" }),
    ).toBeVisible();
    await expect(page.getByLabel("Forecast date")).toHaveCount(0);
    for (const removed of [
        "Next steps",
        "Pyracast checks the plant details and connects its data source.",
        "After approval, forecasts appear here and are collected on schedule.",
    ])
        await expect(page.getByText(removed)).toHaveCount(0);
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    await expect(page.getByText(/Panel capacity 130\u00a0MWp/)).toBeVisible();
    await expect(page.getByText("Capacity and mounting guide")).toHaveCount(0);
    expect(writes).toBe(1);
});

test("technical details validate, save and clear inverter capacity", async ({
    page,
}) => {
    await mockApi(page);
    let updated = { ...plant };
    const bodies: Record<string, unknown>[] = [];
    await page.route("**/plants/21/", async (route) => {
        if (route.request().method() !== "PUT") return route.fallback();
        const body = route.request().postDataJSON();
        bodies.push(body);
        const { name, expected_revision, ...parameters } = body;
        updated = {
            ...updated,
            name,
            current_configuration: {
                ...updated.current_configuration,
                ...parameters,
                id: 31 + bodies.length,
            },
            parameters: { ...updated.parameters, ...parameters },
            parameters_revision: expected_revision + 1,
        };
        await route.fulfill({ json: updated });
    });
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await page.getByRole("button", { name: "Production", exact: true }).click();
    await page.getByRole("button", { name: "Upload production file" }).click();
    await expect(page.locator("#production-import input")).toHaveCount(1);
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    await page.getByRole("radio", { name: "On land, fixed" }).check();
    const inverter = page.getByLabel("Inverter capacity (MW AC, optional)");
    await inverter.fill("4,2.5");
    await page.getByRole("button", { name: "Save technical details" }).click();
    await expect(inverter.and(page.locator(":invalid"))).toHaveCount(1);
    expect(bodies).toHaveLength(0);
    await inverter.fill("4,25");
    await page.getByRole("button", { name: "Save technical details" }).click();
    await expect.poll(() => bodies.length).toBe(1);
    await page.getByRole("button", { name: "Production", exact: true }).click();
    await expect(page.locator("#production-import input")).toHaveValue("");
    await expect(page.locator("#production-import .import-review")).toHaveCount(
        0,
    );
    expect(bodies[0]).toMatchObject({
        mounting_type: "fixed",
        inverter_capacity_mw: 4.25,
    });
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    await expect(inverter).toHaveValue("4.25");
    await page.getByRole("radio", { name: "On land, sun-tracking" }).check();
    await inverter.fill("");
    await page.getByRole("button", { name: "Save technical details" }).click();
    await expect.poll(() => bodies.length).toBe(2);
    expect(bodies[1]).toMatchObject({
        mounting_type: "tracking",
        inverter_capacity_mw: null,
    });
});

test("a day without plant configuration shows the empty forecast", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/plants/21/forecast/**", async (route) => {
        await route.fulfill({
            json: {
                timezone: region.timezone,
                freshness: "missing",
                forecast_reasons: [],
                result: null,
                configuration_id: null,
                unavailable_reason: "configuration_unavailable",
            },
        });
    });
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await expect(
        page.getByText("No forecast for this day.", { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText("Choose a later date.", { exact: true }),
    ).toHaveCount(0);
    await expect(page.getByText("configuration_unavailable")).toHaveCount(0);
});

test("an invalid production file can be replaced before the upload", async ({
    page,
}) => {
    await mockApi(page);
    await serveImport(page);
    await page.goto("/app/w/1/plants/11/production/");
    await page.getByRole("button", { name: "Upload production file" }).click();
    const input = page.locator("#production-import input");
    for (const [name, error] of [
        ["old.xls", "Old .xls files"],
        ["wrong.pdf", "Choose a CSV or Excel"],
        ["large.csv", "larger than 7 MB"],
    ] as const) {
        await input.setInputFiles({
            name,
            mimeType: "application/octet-stream",
            buffer: Buffer.alloc(
                name === "large.csv" ? 7 * 1024 * 1024 + 1 : 8,
            ),
        });
        await expect(
            page.getByRole("alert").filter({ hasText: error }),
        ).toBeVisible();
    }
    await input.setInputFiles({
        name: "meter.csv",
        mimeType: "text/csv",
        buffer: Buffer.from("Start,End,MW"),
    });
    await expect(
        page.getByRole("button", { name: "Confirm upload" }),
    ).toBeVisible();
    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(page.getByText("Upload cancelled.")).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Upload production file" }),
    ).toBeVisible();
});

test("an open plant forecast refreshes after new data arrives", async ({
    page,
}) => {
    await mockApi(page);
    let available = false;
    await page.route("**/plants/21/forecast/**", (route) =>
        route.fulfill({
            json: {
                date: "2026-11-11",
                timezone: region.timezone,
                freshness: available ? "fresh" : "missing",
                forecast_reasons: [],
                result: available
                    ? { complete: true, energy_mwh: 7, intervals: [] }
                    : null,
                unavailable_reason: available ? null : "forecast_unavailable",
            },
        }),
    );
    await page.goto("/app/w/1/plants/11/forecast/");
    await expect(
        page.getByText("No forecast for this day.", { exact: true }),
    ).toBeVisible();
    available = true;
    await page.clock.fastForward(30_000);
    await expect(page.locator(".stat strong")).toHaveText("7.00 MWh");
});

async function holdNavigation(page: Page, section: string) {
    let seen!: () => void;
    let settle!: () => void;
    let end!: () => void;
    const requested = new Promise<void>((resolve) => (seen = resolve));
    const settled = new Promise<void>((resolve) => (settle = resolve));
    const ended = new Promise<void>((resolve) => (end = resolve));
    let held = false;
    await page.route(
        (url) =>
            url.searchParams.has("_rsc") &&
            url.pathname.endsWith(`/${section}/`),
        async (route) => {
            if (held) return route.fallback();
            held = true;
            const request = route.request();
            const finish = (done: Request) => {
                if (done !== request) return;
                page.off("requestfinished", finish);
                end();
            };
            page.on("requestfinished", finish);
            seen();
            await settled;
            return route.fallback();
        },
    );
    // The held response has finished and the plant screen has no navigation pending.
    const release = async () => {
        settle();
        await ended;
        await expect(
            page.getByRole("navigation", { name: "Plant sections" }),
        ).not.toHaveAttribute("aria-busy", "true");
    };
    return { requested, release };
}

async function openPlant(page: Page, address: string) {
    await page.clock.setFixedTime(new Date("2026-03-28T12:00:00Z"));
    await mockApi(page);
    await page.goto(`/app/w/1/plants/11/${address}`);
    return (name: string) => page.getByRole("button", { name, exact: true });
}

test("the displayed forecast keeps its date while another section loads", async ({
    page,
}) => {
    const button = await openPlant(page, "forecast/?date=2026-03-27");
    await expect(button("Forecast")).toHaveAttribute("aria-current", "page");
    const production = await holdNavigation(page, "production");
    await button("Production").click();
    await production.requested;
    await button("Forecast").click();
    await page.getByLabel("Forecast date").fill("2026-03-26");
    await expect(page).toHaveURL(/\/forecast\/\?date=2026-03-26$/);
    await production.release();
    await expect(page).toHaveURL(/\/forecast\/\?date=2026-03-26$/);
    await expect(button("Forecast")).toHaveAttribute("aria-current", "page");
    await expect(page.getByLabel("Forecast date")).toHaveValue("2026-03-26");
    // No product event marks a discarded answer as handled, so a further change probes the base after it.
    await page.getByLabel("Forecast date").fill("2026-03-25");
    await expect(page).toHaveURL(/\/forecast\/\?date=2026-03-25$/);
    await expect(button("Forecast")).toHaveAttribute("aria-current", "page");
});

test("returning from Forecast restores Actual production when Comparison was still loading", async ({
    page,
}) => {
    const button = await openPlant(page, "production/");
    const actual = button("Actual production");
    await expect(actual).toHaveAttribute("aria-current", "page");
    const production = await holdNavigation(page, "production");
    await button("Comparison").click();
    await production.requested;
    await button("Forecast").click();
    await expect(page).toHaveURL(/\/forecast\/$/);
    await production.release();

    await page.goBack();
    await expect(page).toHaveURL(/\/production\/$/);
    await expect(actual).toHaveAttribute("aria-current", "page");
    await button("Previous day").click();
    await expect(page).toHaveURL(/\/production\/\?date=2026-03-26$/);
    await expect(actual).toHaveAttribute("aria-current", "page");
});

test("Back and Forward restore Actual production when Comparison was still loading", async ({
    page,
}) => {
    const button = await openPlant(page, "production/");
    const actual = button("Actual production");
    await expect(actual).toHaveAttribute("aria-current", "page");
    await button("Forecast").click();
    await expect(page).toHaveURL(/\/forecast\/$/);
    await button("Production").click();
    await expect(page).toHaveURL(/\/production\/$/);

    const production = await holdNavigation(page, "production");
    await button("Comparison").click();
    await production.requested;
    await page.goBack();
    await expect(page).toHaveURL(/\/forecast\/$/);
    await production.release();

    await page.goForward();
    await expect(page).toHaveURL(/\/production\/$/);
    await expect(actual).toHaveAttribute("aria-current", "page");
    await button("Previous day").click();
    await expect(page).toHaveURL(/\/production\/\?date=2026-03-26$/);
    await expect(actual).toHaveAttribute("aria-current", "page");
});

test("a second day step taken while the first loads continues from the day being navigated to", async ({
    page,
}) => {
    const button = await openPlant(page, "production/?date=2026-03-25");
    const day = page.getByLabel("Day", { exact: true });
    await expect(day).toHaveValue("2026-03-25");
    const production = await holdNavigation(page, "production");
    await button("Previous day").click();
    await production.requested;
    await button("Previous day").click();
    await expect(page).toHaveURL(/\/production\/\?date=2026-03-23$/);
    await production.release();
    await expect(page).toHaveURL(/\/production\/\?date=2026-03-23$/);
    await expect(day).toHaveValue("2026-03-23");
    await button("Next day").click();
    await expect(page).toHaveURL(/\/production\/\?date=2026-03-24$/);
    await expect(day).toHaveValue("2026-03-24");
});

test("Back while section changes load leaves the restored section in charge of its controls", async ({
    page,
}) => {
    const button = await openPlant(page, "forecast/");
    await button("Production").click();
    await expect(page).toHaveURL(/\/production\/$/);
    await button("Forecast").click();
    await expect(page).toHaveURL(/\/forecast\/$/);
    const production = await holdNavigation(page, "production");
    const settings = await holdNavigation(page, "settings");
    await button("Production").click();
    await production.requested;
    await button("Settings").click();
    await settings.requested;
    await page.goBack();
    await expect(page).toHaveURL(/\/production\/$/);
    await expect(
        page.getByRole("combobox", { name: "Workspace", exact: true }),
    ).toHaveValue("1");
    await expect(page.getByRole("main")).not.toBeEmpty();
    await production.release();
    await settings.release();
    await expect(page).toHaveURL(/\/production\/$/);
    await expect(button("Production")).toHaveAttribute("aria-current", "page");
    await button("Comparison").click();
    await expect(page).toHaveURL(/\/production\/\?view=comparison$/);
    await expect(button("Comparison")).toHaveAttribute("aria-current", "page");
});

test("a superseded section change that fails loads its own section in full", async ({
    page,
}) => {
    const button = await openPlant(page, "forecast/");
    await expect(button("Forecast")).toHaveAttribute("aria-current", "page");
    let seen!: () => void;
    let fail!: () => void;
    const requested = new Promise<void>((resolve) => (seen = resolve));
    const failing = new Promise<void>((resolve) => (fail = resolve));
    await page.route(
        (url) =>
            url.searchParams.has("_rsc") &&
            url.pathname.endsWith("/production/"),
        async (route) => {
            seen();
            await failing;
            await route.fulfill({ status: 503, body: "unavailable" });
        },
        { times: 1 },
    );
    await button("Production").click();
    await requested;
    await page.getByLabel("Forecast date").fill("2026-03-27");
    await expect(page).toHaveURL(/\/forecast\/\?date=2026-03-27$/);
    await expect(button("Forecast")).toHaveAttribute("aria-current", "page");
    fail();
    // Next.js answers a failed navigation request with a document load of its target,
    // also after a later navigation committed.
    await expect(page).toHaveURL(/\/production\/$/);
    await expect(button("Production")).toHaveAttribute("aria-current", "page");
    await expect(page.getByLabel("Day", { exact: true })).toBeVisible();
});

test("the outgoing production view's disclosures stay closed while the comparison loads", async ({
    page,
}) => {
    const button = await openPlant(page, "production/");
    const importer = page.locator("#production-import");
    await expect(
        importer.getByRole("button", { name: "Upload production file" }),
    ).toBeVisible();
    const comparison = await holdNavigation(page, "production");
    await button("Comparison").click();
    await comparison.requested;
    await expect(page.locator("#production-import input")).toHaveValue("");
    await expect(page.locator("#production-import .import-review")).toHaveCount(
        0,
    );
    await comparison.release();
    await expect(page).toHaveURL(/\/production\/\?view=comparison$/);
    await expect(button("Comparison")).toHaveAttribute("aria-current", "page");
    await expect(importer).toHaveCount(0);
});

test("a forecast recovers from a read failure through an empty day", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-03-28T12:00:00Z"));
    await mockApi(page);
    let answer: "failure" | "empty" | "forecast" = "failure";
    await page.route("**/plants/21/forecast/**", (route) => {
        if (answer === "failure")
            return route.fulfill({
                status: 503,
                json: errorBody("busy", "Forecast service is busy."),
            });
        return route.fulfill({
            json: {
                date: "2026-03-27",
                timezone: region.timezone,
                freshness: answer === "empty" ? "missing" : "archived",
                forecast_reasons: [],
                source_kind: "forecast",
                ...(answer === "empty"
                    ? {
                          result: null,
                          unavailable_reason: "forecast_unavailable",
                      }
                    : {
                          unavailable_reason: null,
                          result: {
                              complete: true,
                              energy_mwh: 7,
                              coverage_fraction: 1,
                              intervals: [],
                          },
                      }),
            },
        });
    });
    await page.goto("/app/w/1/plants/11/forecast/?date=2026-03-27");
    const panel = page.locator("section.panel");
    await expect(panel.getByRole("alert")).toContainText(
        "Forecast service is busy.",
    );
    answer = "empty";
    await panel.getByRole("button", { name: "Try again" }).click();
    await expect(
        panel.getByRole("heading", { name: "Production forecast", level: 2 }),
    ).toBeVisible();
    await expect(panel.locator(".section-heading")).toContainText(
        "Yesterday, Friday 27 March",
    );
    await expect(
        panel
            .locator("p")
            .getByText("No forecast for this day.", { exact: true }),
    ).toBeVisible();
    answer = "forecast";
    await page.clock.fastForward(30_000);
    await expect(
        panel.getByRole("heading", { name: "Production forecast" }),
    ).toBeVisible();
});

test("forecast crops edge zeros, retains gaps and downloads the full safe CSV", async ({
    page,
}) => {
    await mockApi(page);
    const values = [0, 12.34567, null, 5, 0];
    await page.route("**/api/**/forecast/**", (route) =>
        route.fulfill({
            json: {
                date: "2026-01-01",
                timezone: region.timezone,
                freshness: "fresh",
                source_kind: "forecast",
                result: {
                    complete: false,
                    model_version: 'Ölçüm, "north"\nroof',
                    provenance: { supplier: " =SUM(A1:A2)", offset: -2.5 },
                    intervals: values.map((power, index) => ({
                        start: `2026-01-01T${String(index + 6).padStart(2, "0")}:00:00+03:00`,
                        end: `2026-01-01T${String(index + 7).padStart(2, "0")}:00:00+03:00`,
                        mean_power_mw: power,
                        energy_mwh: power,
                    })),
                },
            },
        }),
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    const table = page.getByRole("table");
    await expect(table.getByRole("row")).toHaveCount(4);
    await expect(table.getByRole("cell", { name: /^07:00–/ })).toBeVisible();
    await expect(table.getByRole("cell", { name: /^06:00–/ })).toHaveCount(0);
    await expect(page.locator(".chart-column.missing")).toHaveCount(1);
    const download = page.waitForEvent("download");
    await page
        .getByRole("button", { name: "Download CSV", exact: true })
        .click();
    const bytes = await readFile(await (await download).path());
    expect([...bytes.subarray(0, 3)]).toEqual([239, 187, 191]);
    const csv = bytes.toString("utf8");
    const parsed = Papa.parse<Record<string, string>>(csv, {
        header: true,
        skipEmptyLines: true,
    });
    expect(parsed.errors).toEqual([]);
    expect(parsed.data.map((row) => row["Forecast (MWh)"])).toEqual([
        "0",
        "12.346",
        "",
        "5",
        "0",
    ]);
    expect(parsed.data[0]).toEqual({
        Workspace: "Sunfield Energy (#1)",
        Plant: "East array (#11)",
        Start: "2026-01-01T06:00:00+03:00",
        End: "2026-01-01T07:00:00+03:00",
        "Forecast (MWh)": "0",
        "Average power (MW)": "0",
        "Panel capacity (MWp)": "",
        "Power limit (MW)": "",
        "Limit basis": "",
        "Meter point": "",
        "History from": "",
        "History through": "",
        "Measured history days": "",
    });
    expect(csv).not.toContain("SUM(");
});

test("all-zero forecasts keep known zero values visible", async ({ page }) => {
    await mockApi(page);
    await page.route("**/api/**/forecast/**", (route) =>
        route.fulfill({
            json: {
                timezone: region.timezone,
                freshness: "fresh",
                result: {
                    complete: true,
                    intervals: [
                        {
                            start: "2026-01-01T09:00:00Z",
                            end: "2026-01-01T10:00:00Z",
                            mean_power_mw: 0,
                            energy_mwh: 0,
                        },
                        {
                            start: "2026-01-01T10:00:00Z",
                            end: "2026-01-01T11:00:00Z",
                            mean_power_mw: null,
                            energy_mwh: null,
                        },
                        {
                            start: "2026-01-01T11:00:00Z",
                            end: "2026-01-01T12:00:00Z",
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
    await expect(
        page.getByRole("table").getByRole("cell", {
            name: "0.000 Average power: 0.00 MW.",
            exact: true,
        }),
    ).toHaveCount(2);
    await expect(page.locator(".chart-column.missing")).toHaveCount(1);
});

test("mock contract: saves cached forecast reminders without provider queries", async ({
    page,
}) => {
    await mockApi(page);
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page.getByRole("button", { name: "Forecast email" }).click();
    await page.getByLabel("Send forecast email for this plant").check();
    await page.getByLabel("Send time 1", { exact: true }).fill("08:00");
    await page.getByRole("button", { name: "Add time", exact: true }).click();
    await page.getByLabel("Send time 2", { exact: true }).fill("17:30");
    const outgoing = page.waitForRequest(
        (request) =>
            request.method() === "PUT" && request.url().includes("/reminders/"),
    );
    await page.getByRole("button", { name: "Save" }).click();
    expect((await outgoing).postDataJSON()).toEqual({
        enabled: true,
        include_workspace_members: false,
        recipients: [user.email],
        language: "en",
        times: ["08:00", "17:30"],
        expected_revision: 0,
        expected_member_set: expect.stringMatching(/^[0-9a-f]{64}$/),
        hide_recipients: true,
    });
    await expect(
        page.getByText("At most 10 a day.", { exact: true }),
    ).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Add time", exact: true }),
    ).toBeVisible();
});
test("mock contract: visible API error, empty state and accessible mobile layout", async ({
    page,
}) => {
    await mockApi(page, { failed: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto("/app/");
    await expect(
        page.getByRole("alert").filter({ hasText: "temporarily unavailable" }),
    ).toContainText("temporarily unavailable");
    await expect(page.getByRole("button", { name: "Try again" })).toBeVisible();
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        ),
    ).toBe(true);
    const scan = await accessibilityViolations(page);
    expect(scan).toEqual([]);
});
test("mock contract: follows tenant pagination and keeps missing intervals visible", async ({
    page,
}, testInfo) => {
    await mockApi(page);
    await page.route(/\/api\/tenants\/(?:\?.*)?$/, async (route) => {
        const second = new URL(route.request().url()).searchParams.has("page");
        await route.fulfill({
            json: {
                count: 2,
                next: second ? null : "/api/tenants/?page=2",
                previous: null,
                results: [
                    {
                        id: second ? 2 : 1,
                        name: second ? "Second workspace" : "Sunfield Energy",
                        role: "viewer",
                    },
                ],
            },
        });
    });
    await page.route(/\/api\/.*\/forecast\/\?/, async (route) =>
        route.fulfill({
            json: {
                timezone: region.timezone,
                freshness: "fresh",
                issue: {
                    slot_at: "2026-01-01T07:00:00Z",
                    issued_at: "2026-01-01T07:00:00Z",
                },
                result: {
                    energy_mwh: null,
                    partial_energy_mwh: 0.75,
                    coverage_fraction: 0.5,
                    complete: false,
                    quality_flags: ["synthetic_fixture"],
                    intervals: [
                        {
                            start: "2026-01-01T09:00:00Z",
                            end: "2026-01-01T09:30:00Z",
                            mean_power_mw: 1,
                            energy_mwh: 0.5,
                            quality_flags: [],
                        },
                        {
                            start: "2026-01-01T09:30:00Z",
                            end: "2026-01-01T10:00:00Z",
                            mean_power_mw: null,
                            energy_mwh: null,
                            quality_flags: ["missing"],
                        },
                        {
                            start: "2026-01-01T10:00:00Z",
                            end: "2026-01-01T10:30:00Z",
                            mean_power_mw: 0.5,
                            energy_mwh: 0.25,
                            quality_flags: [],
                        },
                    ],
                },
            },
        }),
    );
    await page.goto("/app/");
    await expect(
        page.getByRole("option", { name: "Second workspace" }),
    ).toHaveCount(1);
    await page.screenshot({
        path: testInfo.outputPath("overview-desktop.png"),
        fullPage: true,
    });
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await expect(page.getByRole("status")).toHaveText(
        "Data is missing for some hours.",
    );
    await expect(page.getByText(/^Forecast made at /)).toBeVisible();
    await expect(page.getByText(/synthetic fixture/)).toHaveCount(0);
    await expect(
        page.getByRole("cell", {
            name: "0.500 Average power: 1.00 MW.",
            exact: true,
        }),
    ).toBeVisible();
    const scan = await accessibilityViolations(page);
    expect(scan).toEqual([]);
});
test("comparison hides the Excel download while a selected range is loading", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-10T12:00:00Z"));
    await mockApi(page);
    let release: () => void = () => {};
    const responseReady = new Promise<void>((resolve) => {
        release = resolve;
    });
    let requested = false;
    await page.route("**/plants/21/performance/**", async (route) => {
        const selected = new URL(route.request().url()).searchParams.has(
            "start_date",
        );
        if (selected) {
            requested = true;
            await responseReady;
        }
        const dates = selected
            ? ["2026-11-01", "2026-11-02"]
            : ["2026-10-01", "2026-10-02"];
        await route.fulfill({
            json: answer("PerformanceOutput", {
                start_date: dates[0],
                end_date: dates[1],
                comparison_interval_minutes: 60,
                compared_days: 0,
                compared_intervals: 0,
                plan_state: "none",
                all_provisional: false,
                forecast_error_total_mwh: null,
                forecast_error_average_mwh: null,
                plan_error_total_mwh: null,
                plan_error_average_mwh: null,
                lower_error: null,
                requested_days: 2,
                days: dates.map((date) => ({
                    ...missingPerformanceDay(date),
                    hours: [comparisonHour(date, 11, null, 10)],
                })),
            }),
        });
    });
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await page.getByRole("button", { name: "Production", exact: true }).click();
    await page.getByRole("button", { name: "Comparison", exact: true }).click();
    const performance = page.locator("section").filter({
        has: page.getByRole("heading", {
            name: "Comparison",
            exact: true,
        }),
    });
    const exportButton = performance.getByRole("button", {
        name: "Download Excel",
        exact: true,
    });
    await expect(exportButton).toBeVisible();
    await page
        .getByLabel("Date range", { exact: true })
        .selectOption("custom_range");
    await page.getByLabel("Start date").fill("2026-11-01");
    await page.getByLabel("End date").fill("2026-11-02");
    await page.getByRole("button", { name: "Show", exact: true }).click();
    try {
        await expect.poll(() => requested).toBe(true);
        await expect(exportButton).toHaveCount(0);
        await expect(
            performance.getByRole("status").filter({ hasText: "Loading…" }),
        ).toBeVisible();
    } finally {
        release();
    }
    await expect(exportButton).toBeVisible();
    await expect(exportButton).toBeEnabled();
});

test("the forecast comparison shows its metrics, days not compared and the selected range", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-10T12:00:00Z"));
    await mockApi(page);
    let lastQuery = "";
    await page.route("**/plants/21/performance/**", async (route) => {
        lastQuery = new URL(route.request().url()).search;
        await route.fulfill({
            json: answer("PerformanceOutput", {
                start_date: "2026-11-01",
                end_date: "2026-11-02",
                comparison_interval_minutes: 60,
                compared_days: 1,
                compared_intervals: 1,
                plan_state: "none",
                all_provisional: false,
                forecast_error_total_mwh: 1.5,
                forecast_error_average_mwh: 1.5,
                plan_error_total_mwh: null,
                plan_error_average_mwh: null,
                lower_error: null,
                requested_days: 2,
                days: [
                    {
                        date: "2026-11-01",
                        reason: null,
                        forecast_slot_at: "2026-10-31T06:00:00Z",
                        provisional_production: "none",
                        plan_state: "none",
                        compared_intervals: 1,
                        forecast_error_total_mwh: 1.5,
                        forecast_error_average_mwh: 1.5,
                        plan_error_total_mwh: null,
                        plan_error_average_mwh: null,
                        lower_error: null,
                        hours: [comparisonHour("2026-11-01", 11, 8.5, 10)],
                    },
                    missingPerformanceDay(
                        "2026-11-02",
                        "forecast_not_available",
                    ),
                ],
            }),
        });
    });
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await page.getByRole("button", { name: "Production", exact: true }).click();
    await page.getByRole("button", { name: "Comparison", exact: true }).click();
    await expect(
        page.getByRole("heading", { name: "Comparison", exact: true }),
    ).toBeVisible();

    await expect(
        page
            .locator(".comparison-list-table tbody tr")
            .first()
            .getByText("No forecast", { exact: true }),
    ).toBeVisible();
    await expect(
        page
            .locator(".comparison-score")
            .filter({
                hasText: "Hourly error (MWh)",
            })
            .first(),
    ).toContainText(/Hourly error \(MWh\).*1\.50/s);
    await expect(
        page
            .locator("section")
            .filter({
                has: page.getByRole("heading", {
                    name: "Comparison",
                    exact: true,
                }),
            })
            .getByText(
                /Additional metrics|How the comparison is measured|Compares the last forecast|producing intervals/,
            ),
    ).toHaveCount(0);
    await page
        .getByLabel("Date range", { exact: true })
        .selectOption("custom_range");
    await page.getByLabel("Start date").fill("2026-11-01");
    await page.getByLabel("End date").fill("2026-11-02");
    await page.getByRole("button", { name: "Show", exact: true }).click();
    await expect
        .poll(() => lastQuery)
        .toContain("start_date=2026-11-01&end_date=2026-11-02");

    await expect(
        page
            .locator(".comparison-hours")
            .getByRole("cell", { name: "8.500", exact: true }),
    ).toBeVisible();
    await expect(
        page.getByRole("heading", {
            name: "Days (MWh)",
            exact: true,
        }),
    ).toBeVisible();
});

test.describe("recycle bin restore in Europe/Istanbul", () => {
    test.use({ timezoneId: "Europe/Istanbul" });

    test("recycle bin confirms deletion and restores a plant site with associated data", async ({
        page,
    }) => {
        await page.clock.install({ time: new Date("2026-11-15T12:00:00Z") });
        await mockApi(page);
        let deleted = false;
        const entity = region;
        const entityPath = "/api/tenants/1/regions/11/";
        await page.route("**/api/tenants/1/**", async (route) => {
            const path = new URL(route.request().url()).pathname;
            if (path === entityPath && route.request().method() === "DELETE") {
                expect(route.request().headers()["x-csrftoken"]).toBe(
                    "signed-token",
                );
                deleted = true;
                await route.fulfill({ status: 204 });
            } else if (path === `${entityPath}restore/`) {
                expect(route.request().method()).toBe("POST");
                expect(route.request().headers()["x-csrftoken"]).toBe(
                    "signed-token",
                );
                expect(route.request().postDataJSON()).toEqual({});
                deleted = false;
                await route.fulfill({ json: entity });
            } else if (
                path === "/api/tenants/1/sites/" &&
                route.request().method() === "GET"
            ) {
                await route.fulfill({
                    json: paged(deleted ? [] : [{ ...region, plant }]),
                });
            } else if (path.includes("/trash/")) {
                const ownList = path.endsWith("/trash/regions/");
                await route.fulfill({
                    json: paged(
                        deleted && ownList
                            ? [
                                  {
                                      id: entity.id,
                                      name: entity.name,
                                      plant_name: entity.name,
                                      latitude: entity.latitude,
                                      longitude: entity.longitude,
                                      deleted_at: "2026-11-10T12:00:00Z",
                                      purge_after: "2026-12-10T12:00:00Z",
                                      restore_blocker: null,
                                  },
                              ]
                            : [],
                    ),
                });
            } else await route.fallback();
        });
        await page.goto("/app/");
        await page
            .getByRole("button", { name: /East array|Antalya solar park/ })
            .click();
        await page
            .getByRole("button", { name: "Settings", exact: true })
            .click();
        await page
            .getByRole("button", { name: "Technical details", exact: true })
            .click();
        await page
            .getByRole("button", { name: "Delete plant", exact: true })
            .click();
        const confirmation = page.getByRole("region", {
            name: "Delete East array?",
        });
        await expect(confirmation).toContainText("30 days");
        await expect(confirmation).toContainText("deleted for good");
        await confirmation
            .getByRole("button", { name: "Cancel", exact: true })
            .click();
        expect(deleted).toBe(false);
        await page
            .getByRole("button", { name: "Delete plant", exact: true })
            .click();
        await page
            .getByRole("button", {
                name: "Delete",
                exact: true,
            })
            .click();
        await expect(
            page.getByRole("button", { name: new RegExp(entity.name) }),
        ).toHaveCount(0);
        await page
            .getByRole("button", { name: "Deleted plants", exact: true })
            .click();
        await expect(
            page.getByRole("heading", { name: "Deleted plants", exact: true }),
        ).toBeVisible();
        const row = page.getByRole("listitem").filter({
            has: page.getByRole("button", {
                name: `Restore ${entity.name}`,
                exact: true,
            }),
        });
        await expect(row).toContainText("Can be restored until 10 Dec, 15:00");
        await row
            .getByRole("button", {
                name: `Restore ${entity.name}`,
                exact: true,
            })
            .click();
        await expect(
            page.getByText(`${entity.name} restored.`, {
                exact: true,
            }),
        ).toBeVisible();
        await expect(
            page.getByRole("button", {
                name: `Restore ${entity.name}`,
                exact: true,
            }),
        ).toHaveCount(0);
        await page
            .getByRole("navigation", { name: "Main navigation" })
            .getByRole("button", { name: "Plants", exact: true })
            .click();
        await page
            .getByRole("button", { name: /East array|Antalya solar park/ })
            .click();
        await expect(
            page.getByRole("heading", { name: plant.name, exact: true }),
        ).toBeVisible();
    });
});

test("recycle bin disables expired records", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await mockApi(page);
    await page.route("**/trash/regions/", async (route) =>
        route.fulfill({
            json: paged([
                {
                    id: 91,
                    name: "Expired region",
                    plant_name: "Expired region",
                    latitude: 37,
                    longitude: 31,
                    deleted_at: "2026-01-01T00:00:00Z",
                    purge_after: "2026-01-31T00:00:00Z",
                    restore_blocker: "trash_retention_expired",
                },
            ]),
        }),
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: "Deleted plants", exact: true })
        .click();
    await expect(
        page.getByRole("button", {
            name: "Restore Expired region",
            exact: true,
        }),
    ).toBeDisabled();
    await expect(
        page.getByText("The restore period has ended.", { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: /permanently delete|purge/i }),
    ).toHaveCount(0);
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        ),
    ).toBe(true);
    const scan = await accessibilityViolations(page);
    expect(scan).toEqual([]);
});

test("a failed reload after a restore keeps the remaining plants until a retry loads them", async ({
    page,
}) => {
    await mockApi(page);
    const deleted = [91, 92].map((id) => ({
        id,
        name: `Deleted plant ${id}`,
        plant_name: `Deleted plant ${id}`,
        latitude: 37,
        longitude: 31,
        deleted_at: "2026-11-10T12:00:00Z",
        purge_after: "2026-12-10T12:00:00Z",
        restore_blocker: null,
    }));
    let restored = false;
    let unavailable = false;
    await page.route("**/trash/regions/", (route) =>
        unavailable
            ? route.fulfill({
                  status: 503,
                  json: errorBody("busy", "Recycle bin is busy."),
              })
            : route.fulfill({
                  json: paged(restored ? deleted.slice(1) : deleted),
              }),
    );
    await page.route("**/regions/91/restore/", (route) => {
        restored = true;
        unavailable = true;
        return route.fulfill({ json: { ...region, id: 91 } });
    });
    await page.goto("/app/");
    await page
        .getByRole("button", { name: "Deleted plants", exact: true })
        .click();
    await page
        .getByRole("button", { name: "Restore Deleted plant 91", exact: true })
        .click();
    const notice = page
        .getByRole("alert")
        .filter({ hasText: "Could not refresh" });
    await expect(notice).toContainText("Recycle bin is busy.");
    const remaining = page.getByRole("button", {
        name: "Restore Deleted plant 92",
        exact: true,
    });
    await expect(remaining).toBeVisible();
    unavailable = false;
    await notice
        .getByRole("button", { name: "Try again", exact: true })
        .click();
    await expect(notice).toHaveCount(0);
    await expect(remaining).toBeVisible();
    await expect(
        page.getByRole("button", {
            name: "Restore Deleted plant 91",
            exact: true,
        }),
    ).toHaveCount(0);
});

test("recycle bin ignores a prior workspace response and restores only in the selected workspace", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/api/tenants/", async (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Sunfield Energy", role: "admin" }),
                tenantRow({ id: 2, name: "Second workspace", role: "admin" }),
            ]),
        }),
    );
    let releaseFirst!: () => void;
    const firstGate = new Promise<void>((resolve) => {
        releaseFirst = resolve;
    });
    let requestedFirst!: () => void;
    const firstRequest = new Promise<void>((resolve) => {
        requestedFirst = resolve;
    });
    await page.route("**/api/**/trash/**", async (route) => {
        const path = new URL(route.request().url()).pathname;
        if (path.endsWith("/plants/")) {
            await route.fulfill({ json: paged([]) });
            return;
        }
        const first = path.includes("/tenants/1/");
        if (first) {
            requestedFirst();
            await firstGate;
        }
        await route.fulfill({
            json: paged([
                {
                    id: first ? 101 : 102,
                    name: first
                        ? "First workspace deleted region"
                        : "Second workspace deleted region",
                    plant_name: first
                        ? "First workspace deleted region"
                        : "Second workspace deleted region",
                    latitude: 37,
                    longitude: 31,
                    deleted_at: "2026-11-10T00:00:00Z",
                    purge_after: "2026-12-10T00:00:00Z",
                    restore_blocker: null,
                },
            ]),
        });
    });
    await page.route("**/regions/102/restore/", async (route) => {
        expect(new URL(route.request().url()).pathname).toBe(
            "/api/tenants/2/regions/102/restore/",
        );
        expect(route.request().headers()["x-csrftoken"]).toBe("signed-token");
        await route.fulfill({ json: { ...region, id: 102 } });
    });
    await page.goto("/app/");
    await page
        .getByRole("button", { name: "Deleted plants", exact: true })
        .click();
    await firstRequest;
    await page.getByRole("combobox", { name: /Workspace/ }).selectOption("2");
    await expect(
        page.getByRole("button", {
            name: "Restore Second workspace deleted region",
            exact: true,
        }),
    ).toBeVisible();
    releaseFirst();
    await expect(
        page.getByRole("button", {
            name: "Restore First workspace deleted region",
            exact: true,
        }),
    ).toHaveCount(0);
    await page
        .getByRole("button", {
            name: "Restore Second workspace deleted region",
            exact: true,
        })
        .click();
    await expect(
        page.getByText("Second workspace deleted region restored.", {
            exact: true,
        }),
    ).toBeVisible();
});

test("a session that ends while the tab is open returns to sign in with a notice", async ({
    page,
}) => {
    const account = await mockApi(page);
    await page.route("**/api/tenants/", (route) =>
        account.current
            ? route.fallback()
            : route.fulfill({
                  status: 403,
                  json: errorBody("not_authenticated", "Sign in to continue."),
              }),
    );
    await page.goto("/app/");
    await expect(page.getByRole("heading", { name: "Plants" })).toBeVisible();
    account.current = null;
    await page.clock.fastForward(120_000);
    await expect(
        page.getByText("You were signed out. Sign in again."),
    ).toBeVisible();
    await expect(
        page.locator("form").getByRole("button", { name: "Sign in" }),
    ).toBeVisible();
});

test("a failed portfolio refresh keeps the plant cards until access is denied", async ({
    page,
}) => {
    await mockApi(page);
    let outcome: "ok" | "busy" | "denied" = "ok";
    await page.route("**/api/tenants/1/sites/", (route) =>
        outcome === "busy"
            ? route.fulfill({
                  status: 503,
                  json: errorBody(
                      "busy",
                      "Plants are temporarily unavailable.",
                  ),
              })
            : outcome === "denied"
              ? route.fulfill({
                    status: 403,
                    json: errorBody(
                        "membership_required",
                        "You are not a member of this workspace.",
                    ),
                })
              : route.fallback(),
    );
    await page.goto("/app/");
    const card = page.getByRole("button", { name: /East array/ });
    await expect(card).toBeVisible();
    outcome = "busy";
    await page.clock.fastForward(30_000);
    await expect(
        page.getByText("Plants are temporarily unavailable."),
    ).toBeVisible();
    await expect(card).toBeVisible();
    outcome = "ok";
    await page.clock.fastForward(30_000);
    await expect(
        page.getByText("Plants are temporarily unavailable."),
    ).toHaveCount(0);
    outcome = "denied";
    await page.clock.fastForward(30_000);
    await expect(
        page.getByText("You are not a member of this workspace."),
    ).toBeVisible();
    await expect(card).toHaveCount(0);
});

test("the plant header names the offset of the day on screen and the present offset elsewhere", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    timezone: "Europe/Berlin",
                    plant,
                    reminder: null,
                },
            ]),
        }),
    );
    const header = page.locator(".plant-time");
    await page.goto("/app/w/1/plants/11/forecast/?date=2026-07-15");
    await expect(header).toHaveText("Plant time: UTC+2");
    await expect(page.getByText("Dates in plant time")).toHaveCount(0);
    await page.goto("/app/w/1/plants/11/forecast/?date=2026-03-29");
    await expect(header).toHaveText("Plant time: UTC+1 / UTC+2");
    await page.goto("/app/w/1/plants/11/production/?date=2026-08-03");
    await expect(header).toHaveText("Plant time: UTC+2");
    await page.route("**/plants/21/performance/**", (route) =>
        route.fulfill({
            json: answer("PerformanceOutput", {
                start_date: "2026-10-11",
                end_date: "2026-11-09",
                comparison_interval_minutes: 60,
                compared_days: 0,
                compared_intervals: 0,
                plan_state: "none",
                all_provisional: false,
                forecast_error_total_mwh: null,
                forecast_error_average_mwh: null,
                plan_error_total_mwh: null,
                plan_error_average_mwh: null,
                lower_error: null,
                requested_days: 30,
                days: Array.from({ length: 30 }, (_, index) =>
                    missingPerformanceDay(
                        new Date(Date.UTC(2026, 9, index + 11))
                            .toISOString()
                            .slice(0, 10),
                    ),
                ),
            }),
        }),
    );
    await page.goto("/app/w/1/plants/11/production/?view=comparison");
    await expect(header).toHaveText("Plant time: UTC+2 / UTC+1");
    await page.goto("/app/w/1/plants/11/settings/");
    await expect(header).toHaveText("Plant time: UTC+1");
});

const supportChangedAt = "2026-11-10T09:26:00Z";
const supportLine = {
    en: /^Pyracast support last made changes on .*2026.*12:26.*\.$/,
    tr: /^Pyracast destek ekibi en son .*2026.*12:26.* tarihinde değişiklik yaptı\.$/,
};
const decidedBy = {
    en: "Decided by Pyracast support",
    tr: "Karar veren: Pyracast destek ekibi",
};

function decidedRequest(
    id: number,
    status: "approved" | "rejected" | "pending",
    decider: string,
) {
    const decided = status !== "pending";
    return {
        id,
        kind: "production",
        status,
        plant_id: plant.id,
        region_id: region.id,
        plant_name: plant.name,
        configuration_id: 31,
        timezone: "Europe/Istanbul",
        item_count: 0,
        period_start: "2026-11-09T08:00:00+03:00",
        period_end: "2026-11-09T08:30:00+03:00",
        incident_action: null,
        incident_title: null,
        proposed_by: { name: "Member" },
        created_at: "2026-11-09T12:00:00Z",
        reason: "Verified meter reading",
        reviewed_by: decided ? { name: decider } : null,
        closed_at: decided ? "2026-11-09T13:00:00Z" : null,
        decision_reason: status === "rejected" ? "Reading checked" : "",
        former_member: false,
        can_review: false,
        can_withdraw: false,
        unread: false,
        display_units: defaultDisplayUnits,
        conflict: null,
        review_fingerprint: null,
        incident: null,
        production_items: [],
    };
}

test.describe("support changes shown to the workspace", () => {
    test.use({ timezoneId: "Europe/Istanbul" });

    for (const language of ["en", "tr"] as const) {
        for (const role of ["admin", "viewer"] as const) {
            test(`the ${role} sees when Pyracast support last made changes in ${language}`, async ({
                page,
            }) => {
                await mockApi(page);
                await page.route("**/api/session/", (route) =>
                    route.fulfill({
                        json: {
                            ...sessionIdentity({ user, tag: "tag-a" }),
                            language,
                            session_tag: "tag-a",
                        },
                    }),
                );
                let changedAt: string | null = supportChangedAt;
                await page.route("**/api/tenants/", (route) =>
                    route.fulfill({
                        json: paged([
                            tenantRow(
                                { id: 1, name: "Sunfield Energy", role },
                                { support_changed_at: changedAt },
                            ),
                        ]),
                    }),
                );
                await page.goto("/app/w/1/");
                const line = page.getByText(supportLine[language]);
                await expect(line).toBeVisible();
                changedAt = null;
                await page.reload();
                await expect(
                    page.getByText(plant.name, { exact: true }).first(),
                ).toBeVisible();
                await expect(line).toHaveCount(0);
            });
        }

        test(`a decided request names who decided it in ${language}`, async ({
            page,
        }) => {
            await mockApi(page);
            await page.route("**/api/session/", (route) =>
                route.fulfill({
                    json: {
                        ...sessionIdentity({ user, tag: "tag-a" }),
                        language,
                        session_tag: "tag-a",
                    },
                }),
            );
            const support =
                language === "en"
                    ? "Pyracast support"
                    : "Pyracast destek ekibi";
            const requests = {
                1: decidedRequest(1, "approved", support),
                2: decidedRequest(2, "rejected", support),
                3: decidedRequest(3, "pending", support),
            };
            await page.route("**/api/tenants/1/change-requests/*/", (route) => {
                const id = Number(
                    new URL(route.request().url()).pathname.split("/").at(-2),
                ) as keyof typeof requests;
                return route.fulfill({ json: requests[id] });
            });
            await page.route("**/api/tenants/1/change-requests/?*", (route) =>
                route.fulfill({ json: paged(Object.values(requests)) }),
            );
            for (const [id, shown] of [
                [1, true],
                [2, true],
                [3, false],
            ] as const) {
                await page.goto(`/app/w/1/inbox/?request=${id}`);
                await expect(
                    page.getByText("Verified meter reading").first(),
                ).toBeVisible();
                await expect(
                    page.getByText(decidedBy[language], { exact: true }),
                ).toHaveCount(shown ? 1 : 0);
            }
        });
    }
});

test("a finished import persists until dismissed and downloads its refused rows through the workspace session", async ({
    page,
}) => {
    await mockApi(page);
    let id = 1;
    let state = "succeeded";
    const content =
        "sheet,row,timestamp,raw_value,reason_code,reason\r\nCSV,3,t,?,unreadable_value,unreadable value\r\n";
    await page.route("**/production/imports/**", (route) => {
        const request = route.request();
        if (request.url().endsWith("/refused.csv")) {
            expect(request.method()).toBe("GET");
            expect(request.headers()["accept-language"]).toBe("en");
            return route.fulfill({
                body: content,
                contentType: "text/csv; charset=utf-8",
            });
        }
        return route.fulfill({
            json: {
                active: null,
                latest: {
                    id,
                    status: state,
                    file_name: "history.csv",
                    display_units: defaultDisplayUnits,
                    has_refused_csv: state === "succeeded",
                    review: {},
                    progress:
                        state === "succeeded"
                            ? {
                                  written: 1200,
                                  unchanged: 0,
                                  refused: 1,
                                  refused_by_reason: { unreadable_value: 1 },
                              }
                            : { written: 0 },
                },
            },
        });
    });
    await page.goto("/app/w/1/plants/11/production/");
    const result = page.locator("#production-import");
    await expect(result).toContainText("Uploaded 1,200 values");
    await expect(result).toContainText("1 refused: Unreadable value (1)");
    await expect(result).not.toContainText("unchanged");
    const download = page.waitForEvent("download");
    await result
        .getByRole("button", { name: "Download refused rows (CSV)" })
        .click();
    expect(await readFile(await (await download).path(), "utf8")).toBe(content);
    await result.getByRole("button", { name: "Dismiss" }).click();
    await page.reload();
    await expect(
        result.getByRole("button", { name: "Upload production file" }),
    ).toBeVisible();
    await expect(result).not.toContainText("Uploaded");
    id++;
    state = "expired";
    await page.reload();
    await expect(result).toContainText(
        "The upload expired after 24 hours. Upload the file again.",
    );
    id++;
    state = "stopped";
    await page.reload();
    await expect(result).toContainText(
        "Plant settings changed, so this upload stopped. Upload the file again.",
    );
});

test("a stale import confirmation shows the terminal settings change after refreshing", async ({
    page,
}) => {
    await mockApi(page);
    await serveImport(page);
    const collection = "**/production/imports/";
    await page.route("**/production/imports/61/confirm/", async (route) => {
        await page.route(collection, (request) =>
            request.fulfill({
                json: {
                    active: null,
                    latest: {
                        id: 61,
                        status: "stopped",
                        stop_reason: "configuration_changed",
                        progress: { written: 0 },
                        review: {},
                        has_refused_csv: false,
                    },
                },
            }),
        );
        return route.fulfill({
            status: 409,
            json: errorBody(
                "production_import_stale_review",
                "Review changed.",
            ),
        });
    });
    await page.goto("/app/w/1/plants/11/production/");
    const panel = page.locator("#production-import");
    await panel.getByRole("button", { name: "Upload production file" }).click();
    await panel.locator("input[type=file]").setInputFiles({
        name: "energy.csv",
        mimeType: "text/csv",
        buffer: Buffer.from("Start,End,MW"),
    });
    await panel.getByRole("button", { name: "Confirm upload" }).click();
    await expect(panel).toContainText(
        "Plant settings changed, so this upload stopped. Upload the file again.",
    );
    await expect(panel).not.toContainText("The review changed.");
    await expect(
        panel.getByRole("button", { name: "Confirm upload" }),
    ).toHaveCount(0);
});

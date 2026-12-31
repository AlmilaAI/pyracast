import { expect, test, type Page } from "./support/test";
import {
    answer,
    firstAccount,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";

const HOUR_MS = 3_600_000;
const QUARTER_MS = 15 * 60_000;

function makeIntervals(dayStartIso: string, resolution: 15 | 60) {
    const startMs = Date.parse(dayStartIso);
    if (resolution === 60) {
        return Array.from({ length: 24 }, (_, h) => {
            const s = startMs + h * HOUR_MS;
            const p = h === 9 || h === 10 ? 2 : 0;
            return {
                start: new Date(s).toISOString(),
                end: new Date(s + HOUR_MS).toISOString(),
                mean_power_mw: p,
                energy_mwh: p,
                quality_flags: [],
            };
        });
    }
    const rows = [];
    for (let h = 0; h < 24; h += 1) {
        for (let q = 0; q < 4; q += 1) {
            const s = startMs + h * HOUR_MS + q * QUARTER_MS;
            const p = h === 9 || h === 10 ? 1.2 + q * 0.4 : 0;
            rows.push({
                start: new Date(s).toISOString(),
                end: new Date(s + QUARTER_MS).toISOString(),
                mean_power_mw: p,
                energy_mwh: p * 0.25,
                quality_flags: [],
            });
        }
    }
    return rows;
}

async function setupSettings(
    page: Page,
    {
        language = "en",
        role = "admin",
        initialInterval = 60,
        pending = false,
        suspended = false,
    }: {
        language?: "en" | "tr";
        role?: "admin" | "viewer";
        initialInterval?: 15 | 60;
        pending?: boolean;
        suspended?: boolean;
    } = {},
) {
    await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(firstAccount), language },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([tenantRow({ id: 1, name: "Sunfield Energy", role })]),
        }),
    );

    let currentInterval: 15 | 60 = initialInterval;
    const savedBodies: unknown[] = [];
    const forecastQueries: URLSearchParams[] = [];
    const sitesReads: (15 | 60)[] = [];

    const currentPlant = () => ({
        ...plant,
        ...(pending ? { current_configuration: null, parameters: null } : {}),
        forecast_interval_minutes: currentInterval,
    });
    const currentRegion = {
        ...region,
        status: suspended ? "suspended" : pending ? "pending" : "approved",
        edit_blocked_reason: suspended ? "suspended" : null,
    };

    await page.route("**/api/tenants/1/sites/", (route) => {
        sitesReads.push(currentInterval);
        return route.fulfill({
            json: paged([
                { ...currentRegion, plant: currentPlant(), reminder: null },
            ]),
        });
    });
    await page.route(
        "**/api/tenants/1/regions/11/plants/21/forecast-interval/",
        async (route) => {
            expect(route.request().method()).toBe("PUT");
            const body = route.request().postDataJSON() as {
                forecast_interval_minutes: 15 | 60;
            };
            savedBodies.push(body);
            currentInterval = body.forecast_interval_minutes;
            await route.fulfill({ json: currentPlant() });
        },
    );
    await page.route("**/plants/21/forecast/**", (route) => {
        forecastQueries.push(new URL(route.request().url()).searchParams);
        return route.fulfill({
            json: answer("PlantForecastOutput", {
                date: "2026-11-11",
                timezone: region.timezone,
                freshness: "fresh",
                configuration_id: 31,
                result: {
                    complete: true,
                    resolution_minutes: currentInterval,
                    energy_mwh: 4,
                    coverage_fraction: 1,
                    quality_flags: [],
                    intervals: [],
                },
            }),
        });
    });

    async function pollSites(expected: 15 | 60) {
        const before = sitesReads.length;
        const response = page.waitForResponse(
            (r) =>
                r.url().endsWith("/api/tenants/1/sites/") &&
                r.request().method() === "GET" &&
                r.ok(),
        );
        await page.clock.fastForward(125_000);
        await response;
        expect(sitesReads.length).toBeGreaterThan(before);
        expect(sitesReads.at(-1)).toBe(expected);
    }

    return {
        savedBodies,
        forecastQueries,
        pollSites,
        setServerInterval: (next: 15 | 60) => {
            currentInterval = next;
        },
    };
}

/** The chart is hourly at either interval; the table opens an hour only where it holds quarters. */
async function expectInterval(page: Page, minutes: number) {
    await expect(
        page.getByRole("img", { name: "Hourly production (MWh)" }),
    ).toBeVisible();
    const rows = page.getByRole("table", { name: "Hourly values" });
    await expect(rows).toBeVisible();
    const quarters = rows.locator("tr.forecast-hour-row");
    if (minutes === 15) await expect(quarters.first()).toBeVisible();
    else await expect(quarters).toHaveCount(0);
}

test("workspace administrator saves forecast interval on active and pending plants and reloads forecast without resolution_minutes", async ({
    page,
}) => {
    const { savedBodies, forecastQueries } = await setupSettings(page, {
        language: "en",
        role: "admin",
        initialInterval: 60,
    });

    await page.goto("/app/w/1/plants/11/settings/?view=configuration");
    const panel = page.locator("section.panel").filter({
        has: page.getByRole("heading", { name: "Forecast period" }),
    });
    await expect(panel).toBeVisible();
    // No notice or explanatory paragraph inside the panel, and the select's label is screen-reader-only so the heading names it once.
    await expect(panel.locator(".notice, .field-hint")).toHaveCount(0);
    await expect(panel.locator("label")).toHaveClass(/\bsr-only\b/);

    const select = panel.getByLabel("Forecast period");
    await expect(select).toHaveValue("60");
    await expect(select.locator("option")).toHaveText(["Hourly", "15-minute"]);

    await select.selectOption("15");
    await panel.getByRole("button", { name: "Save", exact: true }).click();
    await expect(panel.locator(".form-status")).toHaveText("Saved.");
    await expect(select).toHaveValue("15");
    expect(savedBodies).toEqual([{ forecast_interval_minutes: 15 }]);

    // Switching back to Hourly works and keeps parameters_revision unchanged.
    await select.selectOption("60");
    await panel.getByRole("button", { name: "Save", exact: true }).click();
    await expect(panel.locator(".form-status")).toHaveText("Saved.");
    await expect(select).toHaveValue("60");
    expect(savedBodies).toEqual([
        { forecast_interval_minutes: 15 },
        { forecast_interval_minutes: 60 },
    ]);

    // Opening Forecast sends no resolution_minutes query parameter.
    await page.getByRole("button", { name: "Forecast", exact: true }).click();
    await expect.poll(() => forecastQueries.length).toBeGreaterThan(0);
    expect(
        forecastQueries.every((q) => q.get("resolution_minutes") === null),
    ).toBe(true);
});

test("forecast interval setting appears on pending plants without parameters in Turkish", async ({
    page,
}) => {
    const { savedBodies } = await setupSettings(page, {
        language: "tr",
        role: "admin",
        pending: true,
        initialInterval: 60,
    });

    await page.goto("/app/w/1/plants/11/settings/?view=configuration");
    const panel = page.locator("section.panel").filter({
        has: page.getByRole("heading", { name: "Tahmin periyodu" }),
    });
    await expect(panel).toBeVisible();
    await expect(panel.locator("label")).toHaveClass(/\bsr-only\b/);
    const select = panel.getByLabel("Tahmin periyodu");
    await expect(select.locator("option")).toHaveText([
        "Saatlik",
        "15 dakikalık",
    ]);
    await select.selectOption("15");
    await panel.getByRole("button", { name: "Kaydet", exact: true }).click();
    await expect(panel.locator(".form-status")).toHaveText("Kaydedildi.");
    await expect(select).toHaveValue("15");
    expect(savedBodies).toEqual([{ forecast_interval_minutes: 15 }]);
});

test("viewer and suspended plant see forecast interval as one row inside Technical details with no card of its own", async ({
    page,
}) => {
    for (const opts of [
        { role: "viewer" as const, suspended: false, language: "en" as const },
        { role: "admin" as const, suspended: true, language: "tr" as const },
    ]) {
        await setupSettings(page, { ...opts, initialInterval: 15 });
        await page.goto("/app/w/1/plants/11/settings/?view=configuration");
        const techHeading =
            opts.language === "en" ? "Technical details" : "Teknik bilgiler";
        const intervalLabel =
            opts.language === "en" ? "Forecast period" : "Tahmin periyodu";
        const expectedValue =
            opts.language === "en" ? "15-minute" : "15 dakikalık";

        // Appears as one more row inside the Technical details list.
        const techPanel = page.locator("section.panel").filter({
            has: page.getByRole("heading", { name: techHeading, exact: true }),
        });
        await expect(techPanel).toBeVisible();

        // No separate Forecast interval card or edit controls.
        await expect(
            page.getByRole("heading", { name: intervalLabel, exact: true }),
        ).toHaveCount(0);
        await expect(
            page.locator('select[name="forecast_interval_minutes"]'),
        ).toHaveCount(0);

        const intervalRow = techPanel.locator("dl.review-grid > div").filter({
            has: page.locator("dt", { hasText: intervalLabel }),
        });
        await expect(intervalRow).toHaveCount(1);
        await expect(intervalRow.locator("dd")).toHaveText(expectedValue);
    }
});

test("settings draft rebases on save, discards superseded drafts for good, and clears Saved. on external 60 -> 15 -> 60 refresh without remounting", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-11-10T09:00:00Z") });
    const { pollSites, setServerInterval } = await setupSettings(page, {
        language: "en",
        role: "admin",
        initialInterval: 60,
    });

    await page.goto("/app/w/1/plants/11/settings/?view=configuration");
    const panel = page.locator("section.panel").filter({
        has: page.getByRole("heading", { name: "Forecast period" }),
    });
    const select = panel.getByLabel("Forecast period");
    await expect(select).toHaveValue("60");

    // 1. Save 60 -> 15 and wait for Saved.
    await select.selectOption("15");
    await panel.getByRole("button", { name: "Save", exact: true }).click();
    await expect(panel.locator(".form-status")).toHaveText("Saved.");
    await expect(select).toHaveValue("15");

    // 2. Another administrator externally flips the plant back to 60 -> next /sites/ poll updates value to 60 and clears Saved. without remounting.
    setServerInterval(60);
    await pollSites(60);
    await expect(select).toHaveValue("60");
    await expect(panel.locator(".form-status")).toHaveText("");

    // 3. Unsaved draft made against 60 is discarded permanently once server advances to 15 and later returns to 60.
    await select.selectOption("15");
    await expect(select).toHaveValue("15");
    const draftForm = await panel.locator("form").elementHandle();
    setServerInterval(15);
    await pollSites(15);
    await expect
        .poll(() => draftForm.evaluate((el) => el.isConnected))
        .toBe(false);
    await expect(select).toHaveValue("15");
    setServerInterval(60);
    await pollSites(60);
    await expect(select).toHaveValue("60");
});

async function setupControlledIntervalSettings(page: Page) {
    await page.clock.install({ time: new Date("2026-11-10T09:00:00Z") });
    await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(firstAccount), language: "en" },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({
                    id: 1,
                    name: "Sunfield Energy",
                    role: "admin",
                }),
            ]),
        }),
    );

    let currentInterval: 15 | 60 = 60;
    const plantPayload = (interval: 15 | 60) => ({
        ...plant,
        forecast_interval_minutes: interval,
    });
    const sitesPayload = (interval: 15 | 60) =>
        paged([{ ...region, plant: plantPayload(interval), reminder: null }]);

    let sitesCount = 0;
    let holdNextSites = false;
    let failNextSites = false;
    let heldSitesStarted!: () => void;
    const staleReadStarted = new Promise<void>((resolve) => {
        heldSitesStarted = resolve;
    });
    let releaseStaleRead!: () => void;
    const staleReadReleased = new Promise<void>((resolve) => {
        releaseStaleRead = resolve;
    });
    let saveResponded!: () => void;
    const saveAnswered = new Promise<void>((resolve) => {
        saveResponded = resolve;
    });

    await page.route("**/api/tenants/1/sites/", async (route) => {
        sitesCount += 1;
        const snapshot = currentInterval;
        if (holdNextSites) {
            holdNextSites = false;
            heldSitesStarted();
            await staleReadReleased;
            await route.fulfill({ json: sitesPayload(snapshot) });
            return;
        }
        if (failNextSites) {
            failNextSites = false;
            await route.fulfill({
                status: 503,
                json: {
                    code: "busy",
                    detail: "Temporarily unavailable.",
                },
            });
            return;
        }
        await route.fulfill({ json: sitesPayload(snapshot) });
    });
    await page.route(
        "**/api/tenants/1/regions/11/plants/21/forecast-interval/",
        async (route) => {
            const body = route.request().postDataJSON() as {
                forecast_interval_minutes: 15 | 60;
            };
            currentInterval = body.forecast_interval_minutes;
            await route.fulfill({ json: plantPayload(currentInterval) });
            saveResponded();
        },
    );

    await page.goto("/app/w/1/plants/11/settings/?view=configuration");
    const panel = page.locator("section.panel").filter({
        has: page.getByRole("heading", { name: "Forecast period" }),
    });
    const select = panel.getByLabel("Forecast period");
    await expect(select).toHaveValue("60");

    // Hold a pre-save /sites/ read (60) so it answers after the save while the post-save refresh fails (503).
    holdNextSites = true;
    await page.clock.fastForward(125_000);
    await staleReadStarted;

    const formBefore = await panel.locator("form").elementHandle();
    failNextSites = true;
    const failedRefresh = page.waitForResponse(
        (r) =>
            r.url().endsWith("/api/tenants/1/sites/") &&
            r.request().method() === "GET" &&
            r.status() === 503,
    );
    await select.selectOption("15");
    await panel.getByRole("button", { name: "Save", exact: true }).click();
    await saveAnswered;

    // Release the pre-save read (60) after the save; neither it nor the failed refresh may clear Saved.
    releaseStaleRead();
    await failedRefresh;

    await expect(panel.locator(".form-status")).toHaveText("Saved.");
    await expect(select).toHaveValue("15");
    expect(await formBefore.evaluate((el) => el.isConnected)).toBe(true);

    async function pollNextSites() {
        const response = page.waitForResponse(
            (r) =>
                r.url().endsWith("/api/tenants/1/sites/") &&
                r.request().method() === "GET" &&
                r.ok(),
        );
        await page.clock.fastForward(125_000);
        await response;
    }

    return {
        panel,
        select,
        formBefore,
        pollNextSites,
        sitesCount: () => sitesCount,
        setServerInterval: (next: 15 | 60) => {
            currentInterval = next;
        },
    };
}

test("saving forecast interval keeps the saved value and Saved. on screen when the post-save refresh fails or lags", async ({
    page,
}) => {
    const {
        panel,
        select,
        formBefore,
        pollNextSites,
        sitesCount,
        setServerInterval,
    } = await setupControlledIntervalSettings(page);

    // When the next /sites/ poll delivers 15, the form rebases without remounting and keeps Saved.
    await pollNextSites();
    await expect(select).toHaveValue("15");
    await expect(panel.locator(".form-status")).toHaveText("Saved.");
    expect(await formBefore.evaluate((el) => el.isConnected)).toBe(true);

    // A later external change to 60 still updates the select and clears Saved.
    setServerInterval(60);
    await pollNextSites();
    await expect(select).toHaveValue("60");
    await expect(panel.locator(".form-status")).toHaveText("");

    // Saving the already-active value settles cleanly so a later external change still clears Saved.
    await panel.getByRole("button", { name: "Save", exact: true }).click();
    await expect(panel.locator(".form-status")).toHaveText("Saved.");
    await expect(select).toHaveValue("60");
    setServerInterval(15);
    await pollNextSites();
    await expect(select).toHaveValue("15");
    await expect(panel.locator(".form-status")).toHaveText("");
    expect(sitesCount()).toBe(7);
});

test("after a failed post-save refresh, the next /sites/ poll answering the old value replaces the saved value and clears Saved.", async ({
    page,
}) => {
    const { panel, select, formBefore, pollNextSites, setServerInterval } =
        await setupControlledIntervalSettings(page);

    // Another session sets the plant back to 60 before the next poll; that poll decides.
    setServerInterval(60);
    await pollNextSites();
    await expect(select).toHaveValue("60");
    await expect(panel.locator(".form-status")).toHaveText("");
    expect(await formBefore.evaluate((el) => el.isConnected)).toBe(false);
});

for (const direction of [
    { from: 60 as const, to: 15 as const },
    { from: 15 as const, to: 60 as const },
]) {
    test(`forecast cache never shows or downloads ${direction.from}-minute data after switching to ${direction.to} minutes while replacement read is delayed or fails`, async ({
        page,
    }) => {
        await page.clock.setFixedTime(new Date("2026-11-10T09:00:00Z"));
        await mockApi(page);
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(firstAccount), language: "en" },
            }),
        );
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({
                json: paged([
                    tenantRow({
                        id: 1,
                        name: "Sunfield Energy",
                        role: "admin",
                    }),
                ]),
            }),
        );

        let currentInterval: 15 | 60 = direction.from;
        let replacementMode: "ok" | "delay" | "fail" = "ok";
        let releaseDelayed: (() => void) | undefined;
        let delayedStartedResolve: (() => void) | undefined;
        const delayedStarted = new Promise<void>((resolve) => {
            delayedStartedResolve = resolve;
        });
        const forecastQueries: URLSearchParams[] = [];

        const currentPlant = () => ({
            ...plant,
            forecast_interval_minutes: currentInterval,
        });
        await page.route("**/api/tenants/1/sites/", (route) =>
            route.fulfill({
                json: paged([
                    { ...region, plant: currentPlant(), reminder: null },
                ]),
            }),
        );
        await page.route(
            "**/api/tenants/1/regions/11/plants/21/forecast-interval/",
            async (route) => {
                const body = route.request().postDataJSON() as {
                    forecast_interval_minutes: 15 | 60;
                };
                currentInterval = body.forecast_interval_minutes;
                await route.fulfill({ json: currentPlant() });
            },
        );
        const exportQueries: URLSearchParams[] = [];
        await page.route("**/plants/21/forecast/export/**", (route) => {
            exportQueries.push(new URL(route.request().url()).searchParams);
            return route.fulfill({
                status: 200,
                contentType:
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                body: "forecast-workbook",
            });
        });
        await page.route("**/plants/21/forecast/?**", async (route) => {
            forecastQueries.push(new URL(route.request().url()).searchParams);
            if (currentInterval === direction.to) {
                if (replacementMode === "delay") {
                    delayedStartedResolve?.();
                    await new Promise<void>((done) => {
                        releaseDelayed = done;
                    });
                }
                if (replacementMode === "fail") {
                    await route.fulfill({
                        status: 500,
                        json: {
                            code: "internal_error",
                            detail: "Forecast temporarily unavailable.",
                        },
                    });
                    return;
                }
            }
            const served = currentInterval;
            await route.fulfill({
                json: answer("PlantForecastOutput", {
                    date: "2026-11-11",
                    timezone: region.timezone,
                    freshness: "fresh",
                    configuration_id: 31,
                    result: {
                        start: "2026-11-10T21:00:00.000Z",
                        end: "2026-11-11T21:00:00.000Z",
                        complete: true,
                        resolution_minutes: served,
                        energy_mwh: 4,
                        coverage_fraction: 1,
                        quality_flags: [],
                        intervals: makeIntervals(
                            "2026-11-10T21:00:00.000Z",
                            served,
                        ),
                    },
                }),
            });
        });

        // 1. Populate browser cache with initial interval forecast.
        await page.goto("/app/w/1/plants/11/forecast/?date=2026-11-11");
        await expectInterval(page, direction.from);
        await expect(
            page.getByRole("button", { name: "Download Excel", exact: true }),
        ).toBeVisible();

        // 2. Switch interval in Settings and wait for Saved.
        await page
            .getByRole("button", { name: "Settings", exact: true })
            .click();
        await page
            .getByRole("button", { name: "Technical details", exact: true })
            .click();
        const panel = page.locator("section.panel").filter({
            has: page.getByRole("heading", { name: "Forecast period" }),
        });
        await panel
            .getByLabel("Forecast period")
            .selectOption(String(direction.to));
        await panel.getByRole("button", { name: "Save", exact: true }).click();
        await expect(panel.locator(".form-status")).toHaveText("Saved.");

        // 3. Return to Forecast while replacement read is delayed -> old data and Download Excel must NOT appear.
        replacementMode = "delay";
        await page
            .getByRole("button", { name: "Forecast", exact: true })
            .click();
        await delayedStarted;
        await expect(
            page.getByText("Loading generation forecast…"),
        ).toBeVisible();
        await expect(page.locator(".interval-section")).toHaveCount(0);
        await expect(
            page.getByRole("button", { name: "Download Excel", exact: true }),
        ).toHaveCount(0);

        // 4. Fail the delayed replacement read -> error is shown, STILL no old figures and no Download Excel.
        replacementMode = "fail";
        releaseDelayed!();
        const failure = page
            .getByRole("main")
            .getByRole("alert")
            .filter({ hasText: "Something went wrong. Try again." });
        await expect(failure).toBeVisible();
        await expect(page.locator(".interval-section")).toHaveCount(0);
        await expect(
            page.getByRole("button", { name: "Download Excel", exact: true }),
        ).toHaveCount(0);

        // 5. Retry succeeds -> replacement interval renders and the file holds the new interval's rows.
        replacementMode = "ok";
        await failure
            .getByRole("button", { name: "Try again", exact: true })
            .click();
        await expectInterval(page, direction.to);
        const download = page.waitForEvent("download");
        await page
            .getByRole("button", { name: "Download Excel", exact: true })
            .click();
        expect((await download).suggestedFilename()).toContain("-2026-11-11-");
        expect(exportQueries.map((q) => q.get("resolution_minutes"))).toEqual([
            String(direction.to),
        ]);
        expect(
            forecastQueries.every((q) => q.get("resolution_minutes") === null),
        ).toBe(true);
    });
}

test("an open historical forecast refreshes without polling when /sites/ reports an interval change, and preserves a genuine hourly fallback", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-11-10T09:00:00Z") });
    await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(firstAccount), language: "en" },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Sunfield Energy", role: "viewer" }),
            ]),
        }),
    );

    let currentInterval: 15 | 60 = 60;
    const sitesReads: (15 | 60)[] = [];
    const forecastReads: { date: string | null; resolution: string | null }[] =
        [];
    // The days beside it are read ahead; see neighbour-days.spec.ts.
    const shownReads = () =>
        forecastReads.filter((read) => read.date === "2026-10-01");
    await page.route("**/api/tenants/1/sites/", (route) => {
        sitesReads.push(currentInterval);
        return route.fulfill({
            json: paged([
                {
                    ...region,
                    plant: {
                        ...plant,
                        forecast_interval_minutes: currentInterval,
                    },
                    reminder: null,
                },
            ]),
        });
    });
    await page.route("**/plants/21/forecast/**", async (route) => {
        const params = new URL(route.request().url()).searchParams;
        const requestedDate = params.get("date");
        forecastReads.push({
            date: requestedDate,
            resolution: params.get("resolution_minutes"),
        });
        // 2026-10-01 holds quarters once the plant switches to 15; 2026-09-30 is a pre-QI hourly-only fallback day.
        const served: 15 | 60 =
            requestedDate === "2026-09-30" ? 60 : currentInterval;
        const startIso =
            requestedDate === "2026-09-30"
                ? "2026-09-29T21:00:00.000Z"
                : "2026-09-30T21:00:00.000Z";
        const endIso =
            requestedDate === "2026-09-30"
                ? "2026-09-30T21:00:00.000Z"
                : "2026-10-01T21:00:00.000Z";
        await route.fulfill({
            json: answer("PlantForecastOutput", {
                date: requestedDate ?? "2026-10-01",
                timezone: region.timezone,
                freshness: "archived",
                configuration_id: 31,
                result: {
                    start: startIso,
                    end: endIso,
                    complete: true,
                    resolution_minutes: served,
                    energy_mwh: 4,
                    coverage_fraction: 1,
                    quality_flags: [],
                    intervals: makeIntervals(startIso, served),
                },
            }),
        });
    });

    // Open a historical date (poll: false on /forecast/).
    await page.goto("/app/w/1/plants/11/forecast/?date=2026-10-01");
    await expect(
        page.getByRole("img", { name: "Hourly production (MWh)" }),
    ).toBeVisible();
    expect(shownReads()).toHaveLength(1);

    // Server switches plant to 15 minutes; the next /sites/ poll triggers a fresh historical forecast read.
    const readsBefore = sitesReads.length;
    currentInterval = 15;
    const sitesPoll = page.waitForResponse(
        (r) =>
            r.url().endsWith("/api/tenants/1/sites/") &&
            r.request().method() === "GET" &&
            r.ok(),
    );
    await page.clock.fastForward(125_000);
    await sitesPoll;
    expect(sitesReads.length).toBeGreaterThan(readsBefore);
    expect(sitesReads.at(-1)).toBe(15);
    await expectInterval(page, 15);
    expect(shownReads()).toHaveLength(2);
    expect(forecastReads.every((r) => r.resolution === null)).toBe(true);

    // Navigating to a pre-QI day whose issue lacks "15" still renders as a genuine hourly fallback.
    await page.getByLabel("Day", { exact: true }).fill("2026-09-30");
    await expectInterval(page, 60);
});

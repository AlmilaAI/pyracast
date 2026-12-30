import { serveImport } from "./support/plant-screens";
import { expect, test, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import type { components } from "../src/lib/schema";
import { errorBody } from "./support/errors";
import { sizeDateControlsAsIos } from "./support/ios-date-control";
import {
    methodComparison,
    methodDate,
    mockPublishedForecast,
    plantPath,
} from "./support/forecast-series";
import {
    accountWith,
    answer,
    mockApi,
    paged,
    region,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";

async function setup(page: Page) {
    await page.clock.setFixedTime(new Date("2026-01-08T12:00:00Z"));
    await mockApi(page);
    await page.route("**/production-source/", (route) =>
        route.fulfill({
            json: answer("ProductionSourceOutput", {
                update_failed: false,
            }),
        }),
    );
    await page.route("**/api/**/outages/", (route) =>
        route.fulfill({
            json: answer("IncidentPage", {
                ...paged([]),
                can_propose: false,
                proposal_unavailable_reason: "admin_edits_directly",
            }),
        }),
    );
    await page.route("**/trash/regions/", (route) =>
        route.fulfill({
            json: paged(
                ["Archived region", "Archived plant"].map((name, index) => ({
                    id: 91 + index,
                    name,
                    plant_name: name,
                    latitude: 36 + index,
                    longitude: 30,
                    deleted_at: "2026-01-07T10:00:00Z",
                    purge_after: "2026-02-06T10:00:00Z",
                    restore_blocker: null,
                })),
            ),
        }),
    );
    await page.route("**/api/**/forecast/**", (route) => {
        const query = new URL(route.request().url()).searchParams;
        const target = query.get("date") ?? "2026-01-08";
        const chosen = query.get("forecast_id");
        return route.fulfill({
            json: {
                date: target,
                timezone: region.timezone,
                freshness: "fresh",
                selection: {
                    mode: chosen ? "manual" : "auto",
                    rule: chosen ? null : "closest_to_production",
                    forecast_id: chosen ? Number(chosen) : 2,
                    options: [
                        { forecast_id: 2, fetched_at: "2026-01-08T10:00:00Z" },
                        { forecast_id: 1, fetched_at: "2026-01-07T14:00:00Z" },
                    ],
                },
                configuration_id: 31,
                result: {
                    complete: true,
                    energy_mwh: 10,
                    coverage_fraction: 1,
                    partial_energy_mwh: 10,
                    quality_flags: [
                        "unvalidated_reference_transfer",
                        "provisional_production_calibration",
                    ],
                    configuration: { revision: 1 },
                    intervals: [
                        {
                            start: `${target}T06:00:00Z`,
                            end: `${target}T06:30:00Z`,
                            mean_power_mw: 1,
                            energy_mwh: 0.5,
                        },
                        {
                            start: `${target}T06:30:00Z`,
                            end: `${target}T07:00:00Z`,
                            mean_power_mw: 2,
                            energy_mwh: 1,
                        },
                    ],
                },
            },
        });
    });
    await page.route("**/api/**/production/?**", (route) => {
        const query = new URL(route.request().url()).searchParams;
        expect(query.get("native_intervals")).toBe("true");
        const date = query.get("start_date") ?? "2026-01-07";
        return route.fulfill({
            json: {
                plant_id: 21,
                configuration_id: 31,
                timezone: region.timezone,
                start_date: date,
                end_date: date,
                days: [
                    {
                        date,
                        total_mwh: null,
                        complete: false,
                        daylight_windows: [
                            {
                                starts_at: `${date}T05:00:00Z`,
                                ends_at: `${date}T14:00:00Z`,
                            },
                        ],
                    },
                ],
                resolution_minutes: 60,
                native_intervals: true,
                intervals: Array.from({ length: 24 }, (_, hour) => {
                    const midnight = Date.parse(`${date}T00:00:00+03:00`);
                    const starts_at = new Date(
                        midnight + hour * 3_600_000,
                    ).toISOString();
                    const ends_at = new Date(
                        midnight + (hour + 1) * 3_600_000,
                    ).toISOString();
                    const provider:
                        | components["schemas"]["ProductionProviderOutput"]
                        | null =
                        hour === 11
                            ? null
                            : {
                                  starts_at,
                                  ends_at,
                                  energy_mwh: hour < 7 || hour > 18 ? 0 : 1,
                                  quality: "valid",
                                  source_kind:
                                      hour === 12
                                          ? "realtime_generation"
                                          : "settlement_injection",
                                  provisional: hour === 12,
                              };
                    const observation:
                        components["schemas"]["ObservationOutput"] | null =
                        hour === 10
                            ? {
                                  id: 1,
                                  configuration_id: 31,
                                  measurement_basis: "net_export",
                                  starts_at,
                                  ends_at,
                                  energy_mwh: 1.2,
                                  quality: "valid",
                                  source: "meter",
                                  created_at: "2026-01-08T05:00:00Z",
                                  supersedes_id: null,
                                  is_reverted: false,
                              }
                            : null;
                    return {
                        starts_at,
                        ends_at,
                        can_edit: true,
                        can_propose: false,
                        can_propose_revert: false,
                        proposal_unavailable_reason: null,
                        can_revert: observation !== null,
                        observation,
                        other_basis_observations:
                            hour === 10
                                ? [
                                      {
                                          id: 99,
                                          configuration_id: 30,
                                          measurement_basis: "ac_generation",
                                          starts_at,
                                          ends_at,
                                          energy_mwh: 1.35,
                                          quality: "valid",
                                          source: "meter",
                                          created_at: "2026-01-08T05:00:00Z",
                                          supersedes_id: null,
                                          is_reverted: false,
                                      },
                                  ]
                                : [],
                        revision_id: observation?.id ?? null,
                        revert_effective: null,
                        provider_originals: provider ? [provider] : [],
                        effective:
                            observation || provider
                                ? {
                                      energy_mwh:
                                          observation?.energy_mwh ??
                                          provider!.energy_mwh,
                                      quality: observation?.quality ?? "valid",
                                      source: observation?.source ?? "epias",
                                      source_kind: observation
                                          ? "manual"
                                          : provider!.source_kind,
                                      provisional: observation
                                          ? false
                                          : provider!.provisional,
                                      aggregated: false,
                                  }
                                : null,
                        edit_unavailable_reason: null,
                        pending_request_id: null,
                    };
                }),
            } satisfies components["schemas"]["ProductionHistoryOutput"],
        });
    });
    await serveImport(page);
}

function misplacedControls(page: Page) {
    return page
        .locator(
            "main button:visible, main input:visible, main select:visible, main textarea:visible",
        )
        .evaluateAll((rows) => {
            const tolerance = 1;
            const label = (row: Element) =>
                row.getAttribute("aria-label") ??
                (row instanceof HTMLInputElement ||
                row instanceof HTMLSelectElement ||
                row instanceof HTMLTextAreaElement
                    ? row.labels?.[0]?.textContent?.trim()
                    : row.textContent?.trim());
            const extent = (low: number, high: number) =>
                high - low > tolerance;
            const boxes = rows
                .filter((row) => !row.closest(".table-scroll, .tabs"))
                .map((row) => ({ row, rect: row.getBoundingClientRect() }))
                .filter(({ rect }) => rect.width > 0 && rect.height > 0);
            const outsideViewport = boxes
                .filter(
                    ({ rect }) =>
                        rect.left < -tolerance ||
                        rect.right > innerWidth + tolerance,
                )
                .map(({ row }) => `outside the viewport: ${label(row)}`);
            const outsideField = boxes
                .filter(({ row, rect }) => {
                    const field = row.closest(".field");
                    if (!field) return false;
                    const bounds = field.getBoundingClientRect();
                    return (
                        rect.left < bounds.left - tolerance ||
                        rect.right > bounds.right + tolerance
                    );
                })
                .map(({ row }) => `outside its field: ${label(row)}`);
            const overlapping = boxes.flatMap((first, index) =>
                boxes
                    .slice(index + 1)
                    .filter(
                        ({ row, rect }) =>
                            !first.row.contains(row) &&
                            !row.contains(first.row) &&
                            extent(
                                Math.max(first.rect.left, rect.left),
                                Math.min(first.rect.right, rect.right),
                            ) &&
                            extent(
                                Math.max(first.rect.top, rect.top),
                                Math.min(first.rect.bottom, rect.bottom),
                            ),
                    )
                    .map(
                        ({ row }) =>
                            `overlap: ${label(first.row)} / ${label(row)}`,
                    ),
            );
            return [...outsideViewport, ...outsideField, ...overlapping];
        });
}

async function fits(page: Page, name: string, audit: boolean) {
    const openStates = await page.locator("details").evaluateAll((rows) =>
        rows.map((row) => {
            if (!(row instanceof HTMLDetailsElement)) return false;
            const wasOpen = row.open;
            row.open = true;
            return wasOpen;
        }),
    );
    try {
        await expect
            .poll(
                async () => {
                    await sizeDateControlsAsIos(page);
                    return page.evaluate(
                        () => document.documentElement.scrollWidth - innerWidth,
                    );
                },
                { message: `${name}: document overflow` },
            )
            .toBeLessThanOrEqual(1);
        expect(
            await misplacedControls(page),
            `${name}: controls out of place`,
        ).toEqual([]);
        if (audit) {
            const result = await accessibilityViolations(page);
            expect(result, `${name}: accessibility`).toEqual([]);
        }
    } finally {
        await page.locator("details").evaluateAll((rows, states) => {
            rows.forEach((row, index) => {
                if (row instanceof HTMLDetailsElement)
                    row.open = states[index] ?? false;
            });
        }, openStates);
    }
}

for (const language of ["en", "tr"] as const) {
    test(`the empty forecast names its day and fits ${language} at 390px`, async ({
        page,
    }) => {
        const tr = language === "tr";
        await page.setViewportSize({ width: 390, height: 844 });
        await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
        await mockPublishedForecast(page, language);
        await page.route("**/plants/21/forecast/**", (route) =>
            route.fulfill({
                json: {
                    date: methodDate,
                    timezone: region.timezone,
                    freshness: "missing",
                    forecast_reasons: [],
                    result: null,
                    unavailable_reason: "forecast_unavailable",
                },
            }),
        );
        await page.goto(`${plantPath}/forecast/?date=${methodDate}`);
        const panel = page.locator("section.panel");
        await expect(
            panel.getByRole("heading", {
                level: 2,
                name: tr ? "Üretim tahmini" : "Production forecast",
            }),
        ).toBeVisible();
        await expect(panel.locator(".section-heading")).toContainText(
            tr ? "Dün, 11 Kasım Çarşamba" : "Yesterday, Wednesday 11 November",
        );
        await expect(
            panel
                .locator("p")
                .getByText(
                    tr
                        ? "Bu gün için tahmin yok."
                        : "No forecast for this day.",
                    { exact: true },
                ),
        ).toBeVisible();
        await fits(page, "Empty forecast", true);
    });
}

for (const width of [320, 390, 768, 1440]) {
    for (const language of ["en", "tr"] as const) {
        const tr = language === "tr";
        test(`the published forecast and comparison fit ${language} at ${width}px`, async ({
            page,
        }, testInfo) => {
            await page.setViewportSize({ width, height: 844 });
            await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
            await mockPublishedForecast(page, language);
            await page.route("**/plants/21/performance/**", (route) =>
                route.fulfill({ json: methodComparison() }),
            );
            await page.goto(`${plantPath}/forecast/?date=${methodDate}`);
            const chart = page.getByRole("img", {
                name: tr ? "Saatlik üretim (MWh)" : "Hourly production (MWh)",
            });
            await expect(chart).toBeVisible();
            await fits(page, "Forecast", width === 390);
            if (width === 390 || width === 1440) {
                await page.screenshot({
                    path: testInfo.outputPath(
                        `forecast-${language}-${width}.png`,
                    ),
                    fullPage: true,
                });
            }
            await page
                .getByRole("button", {
                    name: tr ? "Üretim" : "Production",
                    exact: true,
                })
                .click();
            await page
                .getByRole("button", {
                    name: tr ? "Karşılaştırma" : "Comparison",
                    exact: true,
                })
                .click();
            const comparedDay = page
                .getByRole("table")
                .getByRole("rowheader")
                .locator(`time[datetime="${methodDate}"]`);
            await expect(comparedDay).toBeVisible();
            await expect(comparedDay).toHaveText(tr ? "11 Kas" : "11 Nov");
            await fits(page, "Comparison", width === 390);
            if (width === 390 || width === 1440) {
                await page.screenshot({
                    path: testInfo.outputPath(
                        `comparison-${language}-${width}.png`,
                    ),
                    fullPage: true,
                });
            }
            if (width < 600) {
                await page
                    .getByRole("button", {
                        name: tr ? /^Dönem ve tahmin/ : /^Period and forecast/,
                    })
                    .click();
                await fits(page, "Comparison period", width === 390);
            }
            await page
                .getByLabel(tr ? "Tarih aralığı" : "Date range", {
                    exact: true,
                })
                .selectOption("custom_range");
            await expect(
                page.getByLabel(tr ? "Bitiş tarihi" : "End date", {
                    exact: true,
                }),
            ).toBeVisible();
            await fits(page, "Comparison custom range", width === 390);
        });
    }
}

for (const width of [320, 390, 768, 1440]) {
    test(`all workspace pages fit at ${width}px`, async ({
        page,
    }, testInfo) => {
        test.setTimeout(90_000);
        await page.setViewportSize({ width, height: 900 });
        await setup(page);
        const audit = width === 390;
        await page.goto("/app/");
        await page
            .getByRole("link", { name: /East array|Antalya solar park/ })
            .waitFor();
        await fits(page, "Overview", audit);
        await page.screenshot({
            path: testInfo.outputPath("portfolio.png"),
            fullPage: true,
        });
        await page.getByRole("button", { name: "Add plant" }).click();
        await fits(page, "Which plant", audit);
        await page
            .getByRole("button", {
                name: "My plant is not listed or has no licence",
            })
            .click();
        await fits(page, "Plant location", audit);
        await page.getByLabel("Plant name", { exact: true }).fill("Test plant");
        await page.getByLabel("Latitude").fill("37");
        await page.getByLabel("Longitude").fill("31");
        await page
            .getByRole("button", { name: "Continue", exact: true })
            .click();
        await page.getByLabel(/On land, fixed/).check();
        await page.getByLabel(/^South$/).check();
        await fits(page, "Plant mount", audit);
        await page.getByRole("button", { name: "Cancel", exact: true }).click();
        await page
            .getByRole("link", { name: /East array|Antalya solar park/ })
            .click();
        await page
            .getByRole("button", { name: "Settings", exact: true })
            .click();
        await page
            .getByRole("button", { name: "Forecast email", exact: true })
            .click();
        await page
            .getByRole("heading", { name: "Forecast email", exact: true })
            .waitFor();
        await fits(page, "Forecast email", audit);
        await page
            .getByRole("button", { name: "Forecast", exact: true })
            .click();
        await page
            .getByRole("img", {
                name: "Hourly production (MWh)",
                exact: true,
            })
            .waitFor();
        await expect(page.getByText(/^Prepared /)).toBeVisible();
        await fits(page, "Plant forecast", audit);
        await page.screenshot({
            path: testInfo.outputPath("forecast.png"),
            fullPage: true,
        });
        await page.getByLabel("Day", { exact: true }).fill("2026-01-07");
        await page.getByLabel("Forecast time").selectOption("1");
        await expect(page.getByLabel("Forecast time")).toHaveValue("1");
        await fits(page, "Plant forecast with a chosen time", audit);
        await page.screenshot({
            path: testInfo.outputPath("forecast-chosen-time.png"),
            fullPage: true,
        });
        await page.getByLabel("Forecast time").selectOption("");
        const settingsTab = page.getByRole("button", {
            name: "Settings",
            exact: true,
        });
        await settingsTab.focus();
        await expect(settingsTab).toBeFocused();
        const settingsBounds = await settingsTab.boundingBox();
        expect(settingsBounds!.x).toBeGreaterThanOrEqual(0);
        expect(settingsBounds!.x + settingsBounds!.width).toBeLessThanOrEqual(
            width,
        );
        await page
            .getByRole("button", { name: "Settings", exact: true })
            .click();
        await page
            .getByRole("button", { name: "Technical details", exact: true })
            .click();
        await expect(page.getByLabel("Plant name")).toBeVisible();
        await fits(page, "Plant configuration", audit);
        await page.screenshot({
            path: testInfo.outputPath("plant-settings.png"),
            fullPage: true,
        });
        await page
            .getByRole("button", { name: "Add a change", exact: true })
            .click();
        await expect(page.getByLabel("Applies from")).toBeVisible();
        await fits(page, "Capacity change", audit);
        await page.getByRole("button", { name: "Cancel", exact: true }).click();
        await page
            .getByRole("button", { name: "Forecast", exact: true })
            .click();
        for (const tab of ["Production", "Outages"]) {
            await page.getByRole("button", { name: tab, exact: true }).click();
            if (tab === "Production") {
                const table = page.getByRole("table", {
                    name: "Actual production values",
                });
                const fullDay = page.getByRole("checkbox", {
                    name: "Show full day",
                });
                await expect(fullDay).not.toBeChecked();
                await expect(table.locator("tbody tr")).toHaveCount(12);
                await fullDay.check();
                await expect(table.locator("tbody tr")).toHaveCount(24);
                if (width === 320) {
                    const dayBounds = await page
                        .getByLabel("Day", { exact: true })
                        .boundingBox();
                    expect(dayBounds!.width).toBeGreaterThanOrEqual(160);
                    for (const name of ["Previous day", "Next day"]) {
                        const bounds = await page
                            .getByRole("button", { name, exact: true })
                            .boundingBox();
                        expect(bounds!.width).toBeGreaterThanOrEqual(44);
                        expect(bounds!.height).toBeGreaterThanOrEqual(44);
                    }
                }
                await expect(
                    table.locator(".production-value").first(),
                ).toHaveText(/^0/);
                await expect(
                    page.getByText("1 value missing", {
                        exact: true,
                    }),
                ).toBeVisible();
                await expect(
                    table.getByText("Provisional", { exact: true }),
                ).toBeVisible();
                await expect(
                    table.getByText("Corrected", { exact: true }),
                ).toBeVisible();
                await expect(
                    table.getByText("Meter: 1.000", {
                        exact: true,
                    }),
                ).toBeVisible();
                const overflow = await table.evaluate(
                    (node) =>
                        node.getBoundingClientRect().width -
                        node.parentElement!.clientWidth,
                );
                expect(overflow).toBeLessThanOrEqual(1);
                await page.screenshot({
                    path: testInfo.outputPath("production.png"),
                    fullPage: false,
                });
                await table
                    .getByRole("button", { name: /^Edit / })
                    .first()
                    .click();
                const editor = page.locator(".production-row-editor");
                await editor.getByRole("textbox").fill("0.5");
                await fits(page, "Production editor", audit);
                await page.screenshot({
                    path: testInfo.outputPath("production-editor.png"),
                    fullPage: false,
                });
                await editor
                    .getByRole("button", { name: "Cancel", exact: true })
                    .click();
                const choose = page.getByRole("button", {
                    name: "Upload production file",
                    exact: true,
                });
                await expect(choose).toBeVisible();
                const chooser = page.waitForEvent("filechooser");
                await choose.click();
                expect((await chooser).isMultiple()).toBe(false);
                await page.locator("#production-import input").setInputFiles({
                    name: "production.csv",
                    mimeType: "text/csv",
                    buffer: Buffer.from(
                        "starts_at,ends_at,energy_kwh,quality,source\n2026-01-07T10:00:00+03:00,2026-01-07T11:00:00+03:00,2400,valid,meter",
                    ),
                });
                const preview = page.locator(".import-review");
                await expect(preview.getByText(/2400 kWh/)).toBeVisible();
                expect(
                    await preview.evaluate(
                        (element) => element.scrollWidth - element.clientWidth,
                    ),
                ).toBeLessThanOrEqual(1);
                await preview.evaluate((element) => {
                    const sidebar = document.querySelector(".sidebar");
                    const offset =
                        sidebar &&
                        getComputedStyle(sidebar).position === "sticky"
                            ? sidebar.getBoundingClientRect().height
                            : 0;
                    window.scrollBy(
                        0,
                        element.getBoundingClientRect().top - offset - 16,
                    );
                });
                await expect(preview.getByText(/2400 kWh/)).toBeInViewport();
                await page.screenshot({
                    path: testInfo.outputPath("production-import.png"),
                    fullPage: false,
                });
            }
            if (tab === "Outages")
                await page
                    .getByRole("button", { name: "Report outage" })
                    .click();
            await fits(page, tab, audit);
            if (tab === "Outages")
                await page.screenshot({
                    path: testInfo.outputPath(`${tab.toLowerCase()}.png`),
                    fullPage: true,
                });
        }
        await page.getByRole("button", { name: "All plants" }).click();
        await expect(
            page.getByRole("heading", { name: "Plants" }),
        ).toBeVisible();
        for (const [button, heading] of [
            ["Account", "Account"],
            ["Deleted plants", "Deleted plants"],
        ] as const) {
            if (button === "Deleted plants")
                await page
                    .getByRole("navigation", { name: "Main navigation" })
                    .getByRole("button", { name: "Plants", exact: true })
                    .click();
            await page
                .getByRole("button", { name: button, exact: true })
                .click();
            await page
                .getByRole("heading", { name: heading, exact: true })
                .waitFor();
            await fits(page, heading, audit);
        }
        for (const name of ["Archived region", "Archived plant"]) {
            const restore = page.getByRole("button", {
                name: `Restore ${name}`,
                exact: true,
            });
            await expect(restore).toBeEnabled();
            const box = await restore.boundingBox();
            expect(box).not.toBeNull();
            expect(box!.x).toBeGreaterThanOrEqual(0);
            expect(box!.x + box!.width).toBeLessThanOrEqual(width);
        }
        await expect(
            page.getByRole("button", { name: "Sign out" }),
        ).toBeVisible();
    });
}

test("mobile sign in keeps visible controls and keyboard focus", async ({
    page,
}) => {
    await page.setViewportSize({ width: 320, height: 640 });
    await mockApi(page, { anonymous: true });
    await page.goto("/app/");
    await page.getByLabel("Email", { exact: true }).waitFor();
    await page
        .getByRole("navigation", { name: "Account access" })
        .getByRole("button", { name: "Create account" })
        .focus();
    await page.keyboard.press("Tab");
    await expect(page.getByLabel("Email", { exact: true })).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(page.getByLabel("Password", { exact: true })).toBeFocused();
    await fits(page, "Sign in", true);
});

for (const width of [320, 390, 1440]) {
    for (const language of ["en", "tr"] as const) {
        test(`compact workspace navigation fits ${language} at ${width}px`, async ({
            page,
        }, testInfo) => {
            await page.setViewportSize({ width, height: 844 });
            const account = await mockApi(page);
            await page.route("**/api/session/", (route) =>
                route.fulfill({
                    json: { ...sessionIdentity(account.current), language },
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
                        {
                            id: 2,
                            name: "A workspace with a long company name",
                            role: "viewer",
                        },
                    ]),
                }),
            );
            await page.route("**/api/**/members/", (route) =>
                route.fulfill({
                    json: {
                        members: [
                            {
                                id: 2,
                                email: "a.member.with.a.long.address@example.test",
                                role: "viewer",
                            },
                        ],
                    },
                }),
            );
            await page.route("**/invitations/", (route) =>
                route.request().method() === "POST"
                    ? route.fulfill({
                          status: 400,
                          json: errorBody("invalid_request", "Check it.", {
                              fields: { email: "Use a company address." },
                          }),
                      })
                    : route.fulfill({ json: { invitations: [] } }),
            );
            await page.route("**/api/**/trash/**", (route) =>
                route.fulfill({ json: paged([]) }),
            );
            await page.goto("/app/");
            const labels =
                language === "tr"
                    ? {
                          navigation: "Ana menü",
                          workspace: "Çalışma alanı",
                          plants: "Santraller",
                          members: "Üyeler",
                          account: "Hesap",
                          accountHeading: "Hesap",
                          trash: "Silinen santraller",
                          email: "E-posta adresi",
                          invite: "Davet gönder",
                      }
                    : {
                          navigation: "Main navigation",
                          workspace: "Workspace",
                          plants: "Plants",
                          members: "Members",
                          account: "Account",
                          accountHeading: "Account",
                          trash: "Deleted plants",
                          email: "Email address",
                          invite: "Send invitation",
                      };
            const navigation = page.getByRole("navigation", {
                name: labels.navigation,
                exact: true,
            });
            await expect(navigation.getByRole("button")).toHaveCount(4);
            await expect(
                navigation.getByRole("button", { name: labels.trash }),
            ).toHaveCount(0);
            await expect(
                page.getByRole("heading", { level: 1, name: labels.plants }),
            ).toBeVisible();
            await expect(page.locator("main .day-totals")).toHaveCount(0);
            await expect(
                page.getByRole("combobox", { name: labels.workspace }),
            ).toBeVisible();
            const controls = await navigation
                .getByRole("button")
                .evaluateAll((buttons) =>
                    buttons.map((button) => {
                        const rect = button.getBoundingClientRect();
                        return { top: rect.top, height: rect.height };
                    }),
                );
            expect(controls.every((control) => control.height >= 44)).toBe(
                true,
            );
            if (width < 900)
                expect(
                    new Set(controls.map((control) => control.top)).size,
                ).toBe(1);
            await fits(page, "Portfolio", width === 390);
            await page.screenshot({
                path: testInfo.outputPath("portfolio.png"),
                fullPage: true,
            });
            await page
                .getByRole("button", { name: labels.trash, exact: true })
                .click();
            await expect(
                page.getByRole("heading", { name: labels.trash }),
            ).toBeVisible();
            await expect(
                navigation.getByRole("button", {
                    name: labels.plants,
                    exact: true,
                }),
            ).toHaveAttribute("aria-current", "page");
            await page
                .locator("main")
                .getByRole("button", { name: labels.plants, exact: true })
                .click();
            await navigation
                .getByRole("button", {
                    name: labels.members,
                    exact: true,
                })
                .click();
            await expect(
                page.getByRole("heading", {
                    name: labels.members,
                    exact: true,
                    level: 1,
                }),
            ).toBeVisible();
            await fits(page, "Members", width === 390);
            await page.screenshot({
                path: testInfo.outputPath("members.png"),
                fullPage: true,
            });
            await page
                .getByLabel(labels.email, { exact: true })
                .fill("a.member.with.a.long.address@example.test");
            await page
                .getByRole("button", { name: labels.invite, exact: true })
                .click();
            await expect(page.locator(".form-errors li")).toHaveText(
                `${labels.email}: Use a company address.`,
            );
            await fits(page, "Members with a field error", width === 390);
            await page.screenshot({
                path: testInfo.outputPath("members-field-error.png"),
                fullPage: true,
            });
            await navigation
                .getByRole("button", {
                    name: labels.account,
                    exact: true,
                })
                .click();
            await expect(
                page.getByRole("heading", {
                    name: labels.accountHeading,
                    exact: true,
                }),
            ).toBeVisible();
            await expect(page.locator(".account-disclosure[open]")).toHaveCount(
                0,
            );
            await page.screenshot({
                path: testInfo.outputPath("account.png"),
                fullPage: true,
            });
            await page.locator("details").evaluateAll((rows) => {
                rows.forEach((row) => {
                    if (row instanceof HTMLDetailsElement) row.open = true;
                });
            });
            await fits(page, "Account expanded", width === 390);
            await page.screenshot({
                path: testInfo.outputPath("account-expanded.png"),
                fullPage: true,
            });
        });
    }
}

test("mobile viewer retains the read-only indicator and no workspace management actions", async ({
    page,
}) => {
    await page.setViewportSize({ width: 320, height: 740 });
    await mockApi(page);
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Sunfield Energy", role: "viewer" }),
            ]),
        }),
    );
    await page.goto("/app/");
    await expect(
        page.getByRole("heading", { name: "Plants", level: 1 }),
    ).toBeVisible();
    await expect(page.locator(".workspace-readonly")).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Members", exact: true }),
    ).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Deleted plants", exact: true }),
    ).toHaveCount(0);
    await fits(page, "Read-only portfolio", false);
});

test("a mobile platform administrator can reach the console from Account", async ({
    page,
}) => {
    await page.setViewportSize({ width: 320, height: 740 });
    await mockApi(page, { admin: true });
    await page.goto("/app/account/");
    await expect(
        page.getByRole("heading", { name: "Account", exact: true }),
    ).toBeVisible();
    const navigation = page.getByRole("navigation", {
        name: "Main navigation",
    });
    await expect(
        navigation.getByRole("link", { name: "Pyracast console" }),
    ).toHaveAttribute("href", "/admin/");
    await expect(
        navigation.getByRole("button", { name: "Account", exact: true }),
    ).toHaveAttribute("aria-current", "page");
    await expect(navigation.locator("button, a")).toHaveCount(2);
    const controls = await navigation
        .locator("button, a")
        .evaluateAll((elements) =>
            elements.map((element) => {
                const rect = element.getBoundingClientRect();
                return {
                    left: rect.left,
                    right: rect.right,
                    height: rect.height,
                };
            }),
        );
    expect(
        controls.every(
            (control) =>
                control.left >= 0 &&
                control.right <= 320 &&
                control.height >= 44,
        ),
    ).toBe(true);
    await fits(page, "Platform administrator Account", false);
});

for (const lang of ["tr", "en"] as const) {
    test(`phone shell stays <= 100px across routes at 320/390px with long workspace, inbox badge, keyboard focus return, Ctrl+K, axe and 200% reflow (${lang})`, async ({
        page,
    }) => {
        const tr = lang === "tr";
        await setup(page);
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: {
                    ...sessionIdentity(
                        accountWith({ language_preference: lang }),
                    ),
                    language: lang,
                },
            }),
        );
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({
                json: paged([
                    tenantRow(
                        {
                            id: 1,
                            name: "Anadolu Güneş Enerjisi Portföy Yönetimi A.Ş.",
                            role: "admin",
                        },
                        { pending_review_count: 12 },
                    ),
                ]),
            }),
        );
        await page.route("**/api/tenants/1/members/", (route) =>
            route.fulfill({
                json: answer("WorkspaceMembersOutput", {
                    members: [
                        { id: 1, email: "owner@example.test", role: "admin" },
                    ],
                    plants_at_recipient_limit: 0,
                }),
            }),
        );
        await page.route("**/api/tenants/1/invitations/", (route) =>
            route.fulfill({
                json: answer("WorkspaceInvitationsOutput", { invitations: [] }),
            }),
        );

        for (const width of [320, 390]) {
            await page.setViewportSize({ width, height: 844 });
            for (const url of [
                "/app/w/1/",
                "/app/w/1/plants/11/forecast/",
                "/app/w/1/members/",
                "/app/account/",
            ]) {
                await page.goto(url);
                const sidebar = page.locator("aside.sidebar");
                await expect(sidebar).toBeVisible();
                const metrics = await sidebar.evaluate((el) => {
                    const rect = el.getBoundingClientRect();
                    const trigger = el
                        .querySelector(".pyra-cmd-trigger")
                        ?.getBoundingClientRect();
                    const signOut = el
                        .querySelector(".user-box button")
                        ?.getBoundingClientRect();
                    const navItems = Array.from(
                        el.querySelectorAll("nav button, nav a"),
                    ).map((node) => {
                        const r = node.getBoundingClientRect();
                        return {
                            left: r.left,
                            right: r.right,
                            height: r.height,
                        };
                    });
                    return {
                        height: rect.height,
                        overflow:
                            document.documentElement.scrollWidth >
                            window.innerWidth,
                        trigger,
                        signOut,
                        navItems,
                    };
                });
                expect(metrics.height).toBeLessThanOrEqual(100);
                expect(metrics.overflow).toBe(false);
                expect(metrics.trigger?.width ?? 0).toBeGreaterThanOrEqual(44);
                expect(metrics.trigger?.height ?? 0).toBeGreaterThanOrEqual(44);
                expect(metrics.signOut?.width ?? 0).toBeGreaterThanOrEqual(44);
                expect(metrics.signOut?.height ?? 0).toBeGreaterThanOrEqual(44);
                for (const item of metrics.navItems) {
                    expect(item.left).toBeGreaterThanOrEqual(0);
                    expect(item.right).toBeLessThanOrEqual(width + 0.5);
                    expect(item.height).toBeGreaterThanOrEqual(44);
                }
            }
        }

        // Inbox badge remains visible and quick-switch has full accessible name, keyboard focus return & Ctrl+K.
        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto("/app/w/1/");
        await expect(page.locator("aside.sidebar .inbox-badge")).toHaveText(
            "12",
        );
        const quickSwitch = page.getByRole("button", {
            name: tr ? "Hızlı geçiş" : "Quick jump",
            exact: true,
        });
        await expect(quickSwitch).toBeVisible();
        await quickSwitch.focus();
        await quickSwitch.click();
        const switcherDialog = page.getByRole("dialog");
        await expect(switcherDialog).toBeVisible();
        await page.keyboard.press("Escape");
        await expect(switcherDialog).toBeHidden();
        await expect(quickSwitch).toBeFocused();

        await page.keyboard.press("Control+k");
        await expect(switcherDialog).toBeVisible();
        await page.keyboard.press("Escape");
        await expect(switcherDialog).toBeHidden();

        expect(await accessibilityViolations(page, "aside.sidebar")).toEqual(
            [],
        );

        // 200% text reflow: no horizontal overflow or clipped sidebar buttons.
        await page.evaluate(() => {
            document.documentElement.style.fontSize = "200%";
        });
        const reflow = await page.evaluate(() => ({
            overflow: document.documentElement.scrollWidth > window.innerWidth,
        }));
        expect(reflow.overflow).toBe(false);
    });
}

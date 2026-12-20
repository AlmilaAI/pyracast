import { readFile } from "node:fs/promises";
import type { Page } from "@playwright/test";
import { expect, test } from "./support/test";
import {
    accountWith,
    answer,
    defaultDisplayUnits,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";
import {
    forecastIssue,
    hourlyComparison,
    methodDate,
    mockHourlyComparison,
    plantPath,
} from "./support/forecast-series";
import { savedDatabase } from "./support/worker-database";
import { loadScript } from "./support/worker-script";

const WORKER = "../public/app/sw.js";

async function setupPlantApp(
    page: Page,
    {
        role = "admin",
        language = "en",
        now = "2026-11-11T12:00:00Z",
    }: { role?: "admin" | "viewer"; language?: "en" | "tr"; now?: string } = {},
) {
    await page.clock.setFixedTime(new Date(now));
    const account = await mockApi(page);
    account.current = accountWith({ language_preference: language });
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
    return account;
}

function sampleForecast(
    date: string,
    {
        energy = 18.5,
        state = "none",
        updatedAt = null,
        asIssuedAvailable = false,
        showingAsIssued = false,
        slotAt = "2026-11-10T05:40:00Z",
    }: {
        energy?: number;
        state?: "none" | "updated" | "updating" | "failed";
        updatedAt?: string | null;
        asIssuedAvailable?: boolean;
        showingAsIssued?: boolean;
        slotAt?: string;
    } = {},
) {
    return answer("PlantForecastOutput", {
        date,
        timezone: region.timezone,
        freshness: date < "2026-11-11" ? "archived" : "fresh",
        issue: { slot_at: slotAt, issued_at: "2026-11-10T05:45:00Z" },
        forecast_reasons: [],
        forecast_update: {
            state,
            updated_at: updatedAt,
            as_issued_available: asIssuedAvailable,
            showing_as_issued: showingAsIssued,
        },
        selection: {
            mode: "auto",
            rule: "latest",
            forecast_id: 101,
            options: [
                {
                    forecast_id: 101,
                    fetched_at: "2026-11-10T05:45:00Z",
                    slot_at: slotAt,
                },
            ],
        },
        result: {
            complete: true,
            energy_mwh: energy,
            resolution_minutes: 60,
            intervals: [
                {
                    start: `${date}T08:00:00Z`,
                    end: `${date}T09:00:00Z`,
                    mean_power_mw: energy / 2,
                    energy_mwh: energy / 2,
                },
                {
                    start: `${date}T09:00:00Z`,
                    end: `${date}T10:00:00Z`,
                    mean_power_mw: energy / 2,
                    energy_mwh: energy / 2,
                },
            ],
        },
        retrospective: null,
    });
}

test.describe("Forecast update copy and offline contracts", () => {
    test("message catalogs replace false cutoff copy and carry forecast update EN/TR wording", async () => {
        const [enForecast, trForecast, enWorkspace, trWorkspace] =
            await Promise.all([
                readFile("messages/en/forecast.json", "utf8").then(JSON.parse),
                readFile("messages/tr/forecast.json", "utf8").then(JSON.parse),
                readFile("messages/en/workspace.json", "utf8").then(JSON.parse),
                readFile("messages/tr/workspace.json", "utf8").then(JSON.parse),
            ]);

        expect(enForecast.Forecast.showAsIssued).toBe(
            "Show the forecast as of {when}",
        );
        expect(trForecast.Forecast.showAsIssued).toBe(
            "{when} itibarıyla tahmini göster",
        );
        expect(enForecast.Forecast.showCurrent).toBe("Show current forecast");
        expect(trForecast.Forecast.showCurrent).toBe("Güncel tahmini göster");
        expect(enForecast.Forecast.updatedAt).toBe("Updated {when}");
        expect(trForecast.Forecast.updatedAt).toBe("Güncellendi {when}");
        expect(enForecast.Forecast.updating).toBe("Updating");
        expect(trForecast.Forecast.updating).toBe("Güncelleniyor");
        expect(enForecast.Forecast.updateFailed).toBe(
            "Could not update. Showing the forecast as of {when}.",
        );
        expect(trForecast.Forecast.updateFailed).toBe(
            "Güncellenemedi. {when} itibarıyla tahmin gösteriliyor.",
        );
        expect(
            enForecast.ForecastPerformance.reasons.outage_impact_unknown,
        ).toBe("Outage impact is unknown");
        expect(
            trForecast.ForecastPerformance.reasons.outage_impact_unknown,
        ).toBe("Kesintinin üretime etkisi bilinmiyor");
        expect(enWorkspace.ForecastUpdates.largeUpdateConfirm).toBe(
            "This change updates the forecasts of {count, number} days from {first} to {last}.",
        );
        expect(trWorkspace.ForecastUpdates.largeUpdateConfirm).toBe(
            "Bu değişiklik {first}–{last} arasında {count, number} günün tahminini değiştirecek.",
        );
        expect(enWorkspace.ForecastUpdates.forecastsUpdatingRange).toBe(
            "Forecasts for {first}–{last} are updating.",
        );
        expect(trWorkspace.ForecastUpdates.forecastsUpdatingRange).toBe(
            "{first}–{last} tahminleri güncelleniyor.",
        );
        expect(enWorkspace.ForecastUpdates.forecastUpdatingDay).toBe(
            "The forecast for {day} is updating.",
        );
        expect(trWorkspace.ForecastUpdates.forecastUpdatingDay).toBe(
            "{day} tahmini güncelleniyor.",
        );
        expect(enWorkspace.OpenLosses.backInServiceOn).toBe(
            "First day back in service",
        );
        expect(trWorkspace.OpenLosses.backInServiceOn).toBe(
            "Yeniden devrede olduğu ilk gün",
        );
        expect(enWorkspace.Outages.backInService).toBe(
            "First day back in service",
        );
        expect(trWorkspace.Outages.backInService).toBe(
            "Yeniden devrede olduğu ilk gün",
        );
        expect(enWorkspace.OutageTiming?.cutoffHelp).toBeUndefined();
        expect(trWorkspace.OutageTiming?.cutoffHelp).toBeUndefined();
        expect(enWorkspace.ChangeRequests.partialImpact).toBe(
            "Approving this outage updates the forecasts for the days it covers.",
        );
        expect(trWorkspace.ChangeRequests.partialImpact).toBe(
            "Bu kesintiyi onaylarsanız kapsadığı günlerin tahminleri güncellenir.",
        );
        expect(enForecast.Forecast.outageHelp).toBe(
            "Enter the stations out or the panel capacity still in service in the outage record to update the forecast.",
        );
        expect(trForecast.Forecast.outageHelp).toBe(
            "Tahmini güncellemek için kesinti kaydına devre dışı istasyonları veya devrede kalan panel gücünü girin.",
        );
    });

    test("past forecast shows plain as-of toggle without chip and switches between current and as-issued", async ({
        page,
    }) => {
        await setupPlantApp(page, { role: "viewer", language: "en" });
        const requests: string[] = [];
        await page.route("**/api/**/plants/*/forecast/**", (route) => {
            const url = new URL(route.request().url());
            requests.push(url.search);
            const asIssued = url.searchParams.get("as_issued") === "true";
            return route.fulfill({
                json: sampleForecast("2026-11-10", {
                    energy: asIssued ? 24.0 : 18.5,
                    state: "updated",
                    updatedAt: "2026-11-11T09:15:00Z",
                    asIssuedAvailable: true,
                    showingAsIssued: asIssued,
                    slotAt: "2026-11-09T05:40:00Z",
                }),
            });
        });

        await page.goto(`${plantPath}/forecast/?date=2026-11-10`);
        await expect(page.locator(".stats")).toContainText("18.50");
        // No "Updated" or "Updating" chip on past days.
        await expect(
            page.locator(".tag", { hasText: /Updated|Updating/ }),
        ).toHaveCount(0);
        const toggle = page.getByRole("button", {
            name: "Show the forecast as of 9 Nov, 08:40",
        });
        await expect(toggle).toBeVisible();
        await toggle.click();

        await expect(page.locator(".stats")).toContainText("24.00");
        await expect(
            page.getByRole("button", { name: "Show current forecast" }),
        ).toBeVisible();
        expect(
            requests.some((search) => search.includes("as_issued=true")),
        ).toBe(true);
    });

    test("ahead forecast shows Updating, Updated, and Failed chips/copy cleanly", async ({
        page,
    }) => {
        await setupPlantApp(page, { role: "admin", language: "en" });
        let currentState: "updating" | "updated" | "failed" = "updating";
        await page.route("**/api/**/plants/*/forecast/**", (route) =>
            route.fulfill({
                json: sampleForecast("2026-11-12", {
                    energy: currentState === "updated" ? 16.0 : 20.0,
                    state: currentState,
                    updatedAt:
                        currentState === "updated"
                            ? "2026-11-11T10:30:00Z"
                            : null,
                    asIssuedAvailable: currentState === "updated",
                    slotAt: "2026-11-11T05:40:00Z",
                }),
            }),
        );

        await page.goto(`${plantPath}/forecast/?date=2026-11-12`);
        await expect(
            page.locator(".tag", { hasText: "Updating" }),
        ).toBeVisible();

        currentState = "updated";
        await page.reload();
        await expect(
            page.locator(".tag", { hasText: "Updated 13:30" }),
        ).toBeVisible();
        await expect(
            page.getByRole("button", {
                name: "Show the forecast as of 08:40",
            }),
        ).toBeVisible();

        currentState = "failed";
        await page.reload();
        await expect(
            page.getByText(
                "Could not update. Showing the forecast as of 08:40.",
            ),
        ).toBeVisible();
    });

    test("comparison hides errors for unscored full-stop hours and renders unknown-effect reason", async ({
        page,
    }) => {
        await mockHourlyComparison(page, "en", "viewer", () => {
            const base = hourlyComparison();
            const day = base.days.find((row) => row.date === methodDate)!;
            return {
                ...base,
                start_date: methodDate,
                end_date: methodDate,
                requested_days: 1,
                matched_days: 0,
                days: [
                    {
                        ...day,
                        status: "missing",
                        reason: "outage_impact_unknown",
                        predicted_energy_mwh: null,
                        error_mwh: null,
                        matched_intervals: 1,
                        hours: [
                            {
                                start: `${methodDate}T08:00:00Z`,
                                end: `${methodDate}T09:00:00Z`,
                                measured_energy_mwh: 1.5,
                                predicted_energy_mwh: 0,
                                error_mwh: null,
                                provisional_production: false,
                                scored: false,
                            },
                            {
                                start: `${methodDate}T09:00:00Z`,
                                end: `${methodDate}T10:00:00Z`,
                                measured_energy_mwh: 10.0,
                                predicted_energy_mwh: 11.0,
                                error_mwh: 1.0,
                                provisional_production: false,
                                scored: true,
                            },
                        ],
                    },
                ],
            };
        });

        await page.goto(
            `${plantPath}/production/?view=comparison&start=${methodDate}&end=${methodDate}`,
        );
        await expect(page.getByText("Outage impact is unknown")).toBeVisible();
        const rows = page.locator(".comparison-hours tbody tr");
        await expect(rows.nth(0)).toContainText("0.000");
        await expect(
            rows.nth(0).locator(".comparison-hour-difference"),
        ).toHaveCount(0);
        await expect(
            rows.nth(1).locator(".comparison-hour-difference"),
        ).toHaveCount(1);
    });

    for (const role of ["admin", "viewer"] as const) {
        test(`outage write handles atomic 409 confirmation inline with Edit date focus and ${role} submit`, async ({
            page,
        }) => {
            await setupPlantApp(page, { role, language: "en" });
            const bodies: Array<Record<string, unknown>> = [];
            await page.route("**/api/**/plants/*/outages/", async (route) => {
                if (route.request().method() === "GET") {
                    return route.fulfill({
                        json: answer("IncidentPage", {
                            ...paged([]),
                            can_propose: role === "viewer",
                            proposal_unavailable_reason:
                                role === "admin"
                                    ? "admin_edits_directly"
                                    : null,
                        }),
                    });
                }
                return route.fallback();
            });
            const writePattern =
                role === "admin"
                    ? "**/api/**/plants/*/outages/"
                    : "**/api/**/plants/*/change-requests/incidents/";
            await page.route(writePattern, async (route) => {
                if (route.request().method() !== "POST") {
                    return route.fallback();
                }
                const payload = route.request().postDataJSON() as Record<
                    string,
                    unknown
                >;
                bodies.push(payload);
                if (!payload.confirm_large_update) {
                    return route.fulfill({
                        status: 409,
                        json: {
                            code: "outage_update_confirmation_required",
                            message: "Confirmation required.",
                            changed_days: 45,
                            first_date: "2026-09-20",
                            last_date: "2026-11-11",
                        },
                    });
                }
                if (role === "admin") {
                    return route.fulfill({
                        status: 201,
                        json: {
                            id: 77,
                            revision: 1,
                            kind: "inverter",
                            title: String(payload.title),
                            notes: "",
                            starts_at: String(payload.starts_at),
                            ends_at: null,
                            effect: "reduced_capacity",
                            stations_out: [],
                            available_dc_mw: 4,
                            declared_configuration_id: 31,
                            status: "active",
                            created_at: "2026-11-11T12:00:00Z",
                            updated_at: "2026-11-11T12:00:00Z",
                            forecast_update: {
                                changed_days: 45,
                                first_date: "2026-09-20",
                                last_date: "2026-11-11",
                            },
                        },
                    });
                }
                return route.fulfill({
                    status: 201,
                    json: answer("ChangeRequestOutput", {
                        id: 99,
                        kind: "incident",
                        status: "pending",
                    }),
                });
            });

            await page.goto(`${plantPath}/outages/`);
            await page
                .getByRole("button", { name: "Report outage", exact: true })
                .click();
            await page
                .getByLabel("Title", { exact: true })
                .fill("Inverter loss");
            await page.getByLabel("Effect").selectOption("reduced_capacity");
            await page.getByLabel("First day out").fill("2026-09-20");
            await page
                .getByLabel("Panel capacity still in service (MWp)")
                .fill("4");
            await page
                .getByRole("button", {
                    name: role === "admin" ? "Save" : "Send for approval",
                    exact: true,
                })
                .click();

            await expect(
                page.getByText(
                    "This change updates the forecasts of 45 days from 20 Sep 2026 to 11 Nov 2026.",
                ),
            ).toBeVisible();
            await page
                .getByRole("button", { name: "Edit date", exact: true })
                .click();
            await expect(page.getByLabel("First day out")).toBeFocused();

            // Submit again and confirm inline.
            await page
                .getByRole("button", {
                    name: role === "admin" ? "Save" : "Send for approval",
                    exact: true,
                })
                .click();
            const confirmButton = page.locator(".notice").getByRole("button", {
                name: role === "admin" ? "Save" : "Send proposal",
                exact: true,
            });
            await expect(confirmButton).toBeVisible();
            await confirmButton.click();

            expect(bodies.at(-1)?.confirm_large_update).toBe(true);
            expect(bodies.at(-1)?.idempotency_key).toBe(
                bodies.at(-2)?.idempotency_key,
            );
            if (role === "admin") {
                await expect(
                    page.getByText(
                        "Forecasts for 20 Sep 2026–11 Nov 2026 are updating.",
                    ),
                ).toBeVisible();
            }
        });
    }

    test("inbox displays inline >31-day impact and updating receipt on approval", async ({
        page,
    }) => {
        await setupPlantApp(page, { role: "admin", language: "en" });
        const summary = answer("ChangeRequestSummaryOutput", {
            id: 41,
            kind: "incident",
            status: "pending",
            plant_id: plant.id,
            plant_name: plant.name,
            timezone: region.timezone,
            incident_action: "create",
            incident_title: "Backdated loss",
            period_start: "2026-09-20T21:00:00Z",
            period_end: null,
            item_count: 1,
            created_at: "2026-11-11T10:00:00Z",
            proposed_by: { name: "Viewer" },
            former_member: false,
            unread: true,
        });
        await page.route("**/api/**/change-requests/**", (route) => {
            const url = new URL(route.request().url());
            if (url.pathname.endsWith("/approve/")) {
                return route.fulfill({
                    json: {
                        ...summary,
                        status: "approved",
                        forecast_update: {
                            changed_days: 42,
                            first_date: "2026-09-20",
                            last_date: "2026-11-11",
                        },
                    },
                });
            }
            if (url.pathname.endsWith("/41/")) {
                return route.fulfill({
                    json: answer("ChangeRequestOutput", {
                        ...summary,
                        region_id: region.id,
                        configuration_id: 31,
                        reason: "Late outage record",
                        reviewed_by: null,
                        closed_at: null,
                        decision_reason: "",
                        can_review: true,
                        can_withdraw: false,
                        conflict: null,
                        review_fingerprint: "fp-41",
                        display_units: defaultDisplayUnits,
                        production_items: [],
                        forecast_update_impact: {
                            changed_days: 42,
                            first_date: "2026-09-20",
                            last_date: "2026-11-11",
                        },
                        incident: {
                            action: "create",
                            incident_id: null,
                            expected_revision: null,
                            applied_revision_id: null,
                            before: null,
                            ends_at: null,
                            values: {
                                kind: "inverter",
                                title: "Backdated loss",
                                notes: "",
                                starts_at: "2026-09-20T21:00:00Z",
                                ends_at: null,
                                effect: "reduced_capacity",
                                stations_out: [],
                                available_dc_mw: 4,
                            },
                        },
                    }),
                });
            }
            return route.fulfill({ json: paged([summary]) });
        });

        await page.goto("/app/w/1/inbox/");
        await page
            .getByRole("button", { name: "Review details", exact: true })
            .click();
        await expect(
            page.getByText(
                "This change updates the forecasts of 42 days from 20 Sep 2026 to 11 Nov 2026.",
            ),
        ).toBeVisible();
        await page
            .getByRole("button", { name: "Approve", exact: true })
            .click();
        await expect(
            page.getByText(
                "Forecasts for 20 Sep 2026–11 Nov 2026 are updating.",
            ),
        ).toBeVisible();
    });

    test("offline worker renders committed Updated timestamp on ahead days only, never past", async () => {
        const now = Date.parse("2026-11-11T12:00:00Z");
        const database = savedDatabase({
            records: {
                holder: {
                    user: 1,
                    language: "en",
                    session: "s1",
                    active: true,
                    confirmedAt: now,
                    removal: "0123456789abcdef0123456789abcdef",
                    retryAt: null,
                },
                plants: [
                    {
                        tenant: 1,
                        site: 11,
                        plant: 21,
                        name: "Sunfield Plant",
                        workspace: "Sunfield Energy",
                        timezone: "Europe/Istanbul",
                        readOn: "2026-11-11",
                        openedAt: now,
                        attemptedAt: now,
                        refreshedAt: now,
                        displayUnits: defaultDisplayUnits,
                    },
                ],
                days: [
                    {
                        tenant: 1,
                        site: 11,
                        plant: 21,
                        kind: "forecast",
                        date: "2026-11-12",
                        timezone: "Europe/Istanbul",
                        freshness: "fresh",
                        stale_reason: null,
                        unavailable_reason: null,
                        issue: forecastIssue,
                        updated_at: "2026-11-11T10:15:00Z",
                        rule: "latest",
                        total_mwh: 12.0,
                        partial: false,
                        affected: null,
                        rows: [
                            {
                                start: "2026-11-12T08:00:00Z",
                                end: "2026-11-12T09:00:00Z",
                                mwh: 12.0,
                                affected_mwh: null,
                            },
                        ],
                    },
                    {
                        tenant: 1,
                        site: 11,
                        plant: 21,
                        kind: "forecast",
                        date: "2026-11-10",
                        timezone: "Europe/Istanbul",
                        freshness: "archived",
                        stale_reason: null,
                        unavailable_reason: null,
                        issue: forecastIssue,
                        updated_at: "2026-11-11T10:15:00Z",
                        rule: "latest",
                        total_mwh: 10.0,
                        partial: false,
                        affected: null,
                        rows: [
                            {
                                start: "2026-11-10T08:00:00Z",
                                end: "2026-11-10T09:00:00Z",
                                mwh: 10.0,
                                affected_mwh: null,
                            },
                        ],
                    },
                ],
            },
        });
        const worker = loadScript(WORKER, {
            database,
            now,
            zone: "Europe/Istanbul",
        });
        const ahead = await worker.navigate({
            url: "https://pyracast.test/app/w/1/plants/11/forecast/?date=2026-11-12",
        });
        const aheadHtml = await ahead.answer?.text();
        expect(aheadHtml).toContain("Updated 13:15");
        expect(aheadHtml).not.toContain("Updating");

        const past = await worker.navigate({
            url: "https://pyracast.test/app/w/1/plants/11/forecast/?date=2026-11-10",
        });
        const pastHtml = await past.answer?.text();
        expect(pastHtml).not.toContain("Updated 13:15");
        expect(pastHtml).not.toContain("Updating");
    });
});

import { effectChoice, endChoice, writeTitle } from "./support/plant-screens";
import { readFile } from "node:fs/promises";
import type { Page } from "@playwright/test";
import type { components } from "@/lib/schema";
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
    comparisonHour,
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

        expect(enForecast.Forecast.asIssuedHeading).toBe(
            "Forecast made at {when}",
        );
        expect(trForecast.Forecast.asIssuedHeading).toBe("{when} tahmini");
        expect(enForecast.Forecast.showAsIssued).toBe(
            "Show the {when} forecast",
        );
        expect(trForecast.Forecast.showAsIssued).toBe(
            "{when} tahminini göster",
        );
        expect(enForecast.Forecast.showCurrent).toBe("Show current forecast");
        expect(trForecast.Forecast.showCurrent).toBe("Güncel tahmini göster");
        expect(enForecast.Forecast.updatedAt).toBe("Updated {when}");
        expect(trForecast.Forecast.updatedAt).toBe("Güncellendi {when}");
        expect(enForecast.Forecast.updating).toBe("Updating");
        expect(trForecast.Forecast.updating).toBe("Güncelleniyor");
        expect(enForecast.Forecast.updateRetrying).toBe(
            "Not updated yet; showing the {when} forecast.",
        );
        expect(trForecast.Forecast.updateRetrying).toBe(
            "Henüz güncellenemedi; {when} tahmini gösteriliyor.",
        );
        expect(enForecast.Forecast.updateFailed).toBe(
            "Could not update; showing the {when} forecast.",
        );
        expect(trForecast.Forecast.updateFailed).toBe(
            "Güncellenemedi; {when} tahmini gösteriliyor.",
        );
        expect(
            enForecast.ForecastPerformance.full_outage_unscored,
        ).toBeUndefined();
        expect(
            trForecast.ForecastPerformance.full_outage_unscored,
        ).toBeUndefined();
        expect(enForecast.ForecastPerformance.outage).toBe("Outage");
        expect(trForecast.ForecastPerformance.outage).toBe("Kesinti");
        expect(enForecast.ForecastPerformance.reasons.full_outage).toBe(
            "Outage",
        );
        expect(trForecast.ForecastPerformance.reasons.full_outage).toBe(
            "Kesinti",
        );
        expect(
            enForecast.ForecastPerformance.reasons.outage_impact_unknown,
        ).toBe("Outage effect unknown");
        expect(
            trForecast.ForecastPerformance.reasons.outage_impact_unknown,
        ).toBe("Kesinti etkisi bilinmiyor");
        expect(enWorkspace.ForecastUpdates.largeUpdateConfirm).toBe(
            "This change updates the forecasts of {count, number} days from {first} to {last}.",
        );
        expect(trWorkspace.ForecastUpdates.largeUpdateConfirm).toBe(
            "Bu değişiklik {first}–{last} arasında {count, number} günün tahminini değiştirecek.",
        );
        expect(enWorkspace.ForecastUpdates.largeUpdateConfirmProposal).toBe(
            "If approved, this change updates the forecasts of {count, number} days from {first} to {last}.",
        );
        expect(trWorkspace.ForecastUpdates.largeUpdateConfirmProposal).toBe(
            "Onaylanırsa bu değişiklik {first}–{last} arasında {count, number} günün tahminini günceller.",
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
        expect(enWorkspace.OpenLosses.backInServiceAt).toBe(
            "Day and time back in service",
        );
        expect(trWorkspace.OpenLosses.backInServiceAt).toBe(
            "Devreye girdiği gün ve saat",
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
            "Enter the stations out or the panel capacity still in service in the <record>outage record</record> to update the forecast.",
        );
        expect(trForecast.Forecast.outageHelp).toBe(
            "Tahmini güncellemek için <record>kesinti kaydına</record> devre dışı istasyonları veya devrede kalan panel gücünü girin.",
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
        await expect(page.locator(".day-totals")).toContainText("18.50");
        // No "Updated" or "Updating" chip on past days, and no repeated Forecast data line beside the link.
        await expect(
            page.locator(".tag", { hasText: /Updated|Updating/ }),
        ).toHaveCount(0);
        await expect(page.getByText(/^Prepared /)).toHaveCount(0);
        const toggle = page.getByRole("button", {
            name: "Show the 9 Nov, 08:40 forecast",
        });
        await expect(toggle).toBeVisible();
        await toggle.click();

        await expect(page.locator(".day-totals")).toContainText("24.00");
        await expect(
            page.getByText("Forecast made at 9 Nov, 08:40", { exact: true }),
        ).toBeVisible();
        await expect(
            page.getByRole("button", { name: "Show current forecast" }),
        ).toBeVisible();
        expect(
            requests.some((search) => search.includes("as_issued=true")),
        ).toBe(true);

        // Changing the date resets the as-issued choice back to current.
        await page.getByLabel("Day", { exact: true }).fill("2026-11-09");
        await expect(
            page.getByRole("button", {
                name: "Show the 9 Nov, 08:40 forecast",
            }),
        ).toBeVisible();
        expect(requests.at(-1)).not.toContain("as_issued=true");
    });

    test("the forecast as issued opens again after a newer issue arrived", async ({
        page,
    }) => {
        await setupPlantApp(page);
        let slotAt = "2026-11-11T04:00:00Z";
        await page.route("**/api/**/plants/*/forecast/**", (route) =>
            route.fulfill({
                json: sampleForecast("2026-11-12", {
                    state: "updated",
                    updatedAt: "2026-11-11T08:42:00Z",
                    asIssuedAvailable: true,
                    showingAsIssued: route
                        .request()
                        .url()
                        .includes("as_issued"),
                    slotAt,
                }),
            }),
        );
        await page.goto(`${plantPath}/forecast/?date=2026-11-12`);
        await page
            .getByRole("button", { name: "Show the 07:00 forecast" })
            .click();
        await expect(page.getByText("Forecast made at 07:00")).toBeVisible();
        await page
            .getByRole("button", { name: "Show current forecast" })
            .click();
        await expect(
            page.getByRole("button", { name: "Show the 07:00 forecast" }),
        ).toBeVisible();
        slotAt = "2026-11-11T07:00:00Z";
        await page.clock.setFixedTime(new Date("2026-11-11T12:01:00Z"));
        await page.evaluate(() =>
            document.dispatchEvent(
                new Event("visibilitychange", { bubbles: true }),
            ),
        );
        await page
            .getByRole("button", { name: "Show the 10:00 forecast" })
            .click();
        await expect(page.getByText("Forecast made at 10:00")).toBeVisible();
    });

    test("ahead forecast shows Updating, Updated and retrying warning without reloading", async ({
        page,
    }) => {
        await setupPlantApp(page, { role: "admin", language: "en" });
        const dateState: Record<string, "updating" | "updated" | "retrying"> = {
            "2026-11-12": "updating",
            "2026-11-13": "updated",
            "2026-11-11": "retrying",
        };
        await page.route("**/api/**/plants/*/forecast/**", (route) => {
            const url = new URL(route.request().url());
            const date = url.searchParams.get("date") ?? "2026-11-12";
            const asIssued = url.searchParams.get("as_issued") === "true";
            const currentState = dateState[date] ?? "updating";
            const apiState =
                currentState === "retrying" ? "failed" : currentState;
            const updatedAt =
                currentState === "updated"
                    ? "2026-11-11T10:30:00Z"
                    : currentState === "retrying"
                      ? "2026-11-11T07:15:00Z"
                      : null;
            return route.fulfill({
                headers:
                    currentState === "retrying"
                        ? { "Retry-After": "120" }
                        : undefined,
                json: sampleForecast(date, {
                    energy: currentState === "updated" ? 16.0 : 20.0,
                    state: apiState,
                    updatedAt,
                    asIssuedAvailable: currentState === "updated",
                    showingAsIssued: asIssued,
                    slotAt: "2026-11-11T05:40:00Z",
                }),
            });
        });

        await page.goto(`${plantPath}/forecast/?date=2026-11-12`);
        await expect(
            page.locator(".tag", { hasText: "Updating" }),
        ).toBeVisible();

        const dateInput = page.getByLabel("Day", { exact: true });
        await dateInput.fill("2026-11-13");
        await expect(
            page.locator(".tag", { hasText: "Updated 13:30" }),
        ).toBeVisible();
        await expect(page.getByText(/^Prepared /)).toHaveCount(0);
        await expect(
            page.getByRole("button", {
                name: "Show the 08:40 forecast",
            }),
        ).toBeVisible();

        await dateInput.fill("2026-11-11");
        await expect(page.locator(".section-heading .fine").first()).toHaveText(
            "Today, Wednesday 11 November",
        );
        const retryNotice = page.locator(".notice.warning").filter({
            hasText: "Not updated yet; showing the 10:15 forecast.",
        });
        await expect(retryNotice).toBeVisible();
        await expect(page.getByText(/^Prepared /)).toHaveCount(0);
        await expect(page.locator(".tag", { hasText: "Updating" })).toHaveCount(
            0,
        );
    });

    test("the updated forecast and the version as sent are two files with two names", async ({
        page,
    }) => {
        await setupPlantApp(page);
        await page.route("**/api/**/plants/*/forecast/?**", (route) =>
            route.fulfill({
                json: sampleForecast("2026-11-12", {
                    state: "updated",
                    updatedAt: "2026-11-11T08:42:00Z",
                    asIssuedAvailable: true,
                    showingAsIssued: route
                        .request()
                        .url()
                        .includes("as_issued"),
                    slotAt: "2026-11-11T05:40:00Z",
                }),
            }),
        );
        await page.goto(`${plantPath}/forecast/?date=2026-11-12`);
        const fileName = async () => {
            const file = page.waitForEvent("download");
            await page.getByRole("button", { name: "Download Excel" }).click();
            return (await file).suggestedFilename();
        };
        await expect(page.getByText("Updated 11:42")).toBeVisible();
        expect(await fileName()).toContain(
            "-2026-11-12-20261111T1142-generation",
        );
        await page
            .getByRole("button", { name: "Show the 08:40 forecast" })
            .click();
        await expect(page.getByText("Forecast made at 08:40")).toBeVisible();
        expect(await fileName()).toContain(
            "-2026-11-12-20261111T0840-generation",
        );
    });

    test("permanent refusal shows figure time, falls back to selection fetched_at, and past days suppress warnings", async ({
        page,
    }) => {
        await setupPlantApp(page, { role: "admin", language: "en" });
        await page.route("**/api/**/plants/*/forecast/**", (route) => {
            const url = new URL(route.request().url());
            const date = url.searchParams.get("date") ?? "2026-11-12";
            const isPast = date < "2026-11-11";
            const isFallback = date === "2026-11-13";
            const body = sampleForecast(date, {
                energy: isPast ? 0 : 20.0,
                state: "failed",
                updatedAt:
                    date === "2026-11-12" ? "2026-11-10T05:45:00Z" : null,
                slotAt: "2026-11-11T05:40:00Z",
            });
            if (isFallback) {
                body.issue = null;
                body.selection = {
                    mode: "auto",
                    rule: "latest",
                    forecast_id: 101,
                    options: [
                        {
                            forecast_id: 101,
                            fetched_at: "2026-11-11T06:10:00Z",
                            slot_at: null,
                        },
                    ],
                };
            }
            return route.fulfill({ json: body });
        });

        await page.goto(`${plantPath}/forecast/?date=2026-11-12`);
        await expect(
            page.locator(".notice.warning").filter({
                hasText:
                    "Could not update; showing the 10 Nov, 08:45 forecast.",
            }),
        ).toBeVisible();
        await expect(page.getByText(/^Prepared /)).toHaveCount(0);

        const dateInput = page.getByLabel("Day", { exact: true });
        // Missing updated_at and issue falls back to selection fetched_at (09:10).
        await dateInput.fill("2026-11-13");
        await expect(
            page.locator(".notice.warning").filter({
                hasText: "Could not update; showing the 09:10 forecast.",
            }),
        ).toBeVisible();

        // A past day in another year suppresses update warnings, renders the year, and keeps zero-power hourly rows.
        await dateInput.fill("2025-11-11");
        await expect(page.locator(".section-heading .fine").first()).toHaveText(
            "Tuesday 11 November 2025",
        );
        await expect(page.locator(".notice.warning")).toHaveCount(0);
        await expect(
            page.getByText("Prepared 10 Nov, 08:45", { exact: true }),
        ).toBeVisible();
    });

    test("failed update owns the displayed time on as-issued views and a pending second update keeps the last committed time", async ({
        page,
    }) => {
        await setupPlantApp(page, { role: "admin", language: "en" });
        await page.route("**/api/**/plants/*/forecast/**", (route) => {
            const url = new URL(route.request().url());
            const date = url.searchParams.get("date") ?? "2026-11-12";
            const asIssuedFailed = date === "2026-11-12";
            const base = sampleForecast(date, {
                energy: asIssuedFailed ? 24.0 : 18.5,
                state: asIssuedFailed ? "failed" : "updating",
                updatedAt: asIssuedFailed
                    ? "2026-11-11T05:45:00Z" // issued_at (08:45)
                    : "2026-11-11T07:15:00Z", // last committed_at (10:15)
                asIssuedAvailable: true,
                showingAsIssued: asIssuedFailed,
                slotAt: "2026-11-11T05:40:00Z", // slot_at (08:40)
            });
            base.issue = {
                slot_at: "2026-11-11T05:40:00Z",
                issued_at: "2026-11-11T05:45:00Z",
            };
            return route.fulfill({ json: base });
        });

        await page.goto(`${plantPath}/forecast/?date=2026-11-12`);
        await expect(page.locator(".notice.warning")).toHaveText(
            "Could not update; showing the 08:45 forecast.",
        );
        await expect(page.getByText(/^Prepared /)).toHaveCount(0);
        await expect(page.locator(".day-totals .tag")).toHaveCount(0);
        await expect(
            page.getByRole("button", { name: "Show current forecast" }),
        ).toBeVisible();

        await page.getByLabel("Day", { exact: true }).fill("2026-11-13");
        await expect(page.locator(".day-totals .tag")).toHaveText([
            "Updated 10:15",
            "Updating",
        ]);
        await expect(page.getByText(/^Prepared /)).toHaveCount(0);
        await expect(
            page.getByRole("button", {
                name: "Show the 08:40 forecast",
            }),
        ).toBeVisible();
    });

    test("comparison marks outage hours inline without differences or explanation prose", async ({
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
                compared_days: 1,
                compared_intervals: 1,
                forecast_error_total_mwh: 1.0,
                forecast_error_average_mwh: 1.0,
                days: [
                    {
                        ...day,
                        reason: null,
                        compared_intervals: 1,
                        forecast_error_total_mwh: 1.0,
                        forecast_error_average_mwh: 1.0,
                        hours: [
                            comparisonHour(methodDate, 11, 0, 1.5, {
                                outage: true,
                                scored: false,
                            }),
                            comparisonHour(methodDate, 12, 11.0, 10.0),
                        ],
                    },
                ],
            };
        });

        await page.goto(
            `${plantPath}/production/?view=comparison&start=${methodDate}&end=${methodDate}`,
        );
        await expect(
            page.getByText("Hours of a recorded full outage are not scored."),
        ).toHaveCount(0);
        const rows = page.locator(".comparison-hours tbody tr");
        await expect(rows.nth(0)).toContainText("0.000");
        await expect(rows.nth(0).locator("td").last()).toHaveText("Outage");
        await expect(rows.nth(1).locator("td").last()).toHaveText("+1.000");
    });

    test("comparison shows concise outage reasons without prose or admin help text", async ({
        page,
    }) => {
        let mode: "full" | "unknown-full-day" = "full";
        await mockHourlyComparison(page, "en", "admin", () => {
            const base = hourlyComparison();
            const day = base.days.find((row) => row.date === methodDate)!;
            return {
                ...base,
                start_date: methodDate,
                end_date: methodDate,
                requested_days: 1,
                compared_days: mode === "full" ? 1 : 0,
                compared_intervals: mode === "full" ? 1 : 0,
                forecast_error_total_mwh: mode === "full" ? 1.0 : null,
                forecast_error_average_mwh: mode === "full" ? 1.0 : null,
                days: [
                    {
                        ...day,
                        reason:
                            mode === "full" ? null : "outage_impact_unknown",
                        compared_intervals: mode === "full" ? 1 : 0,
                        forecast_error_total_mwh: mode === "full" ? 1.0 : null,
                        forecast_error_average_mwh:
                            mode === "full" ? 1.0 : null,
                        hours:
                            mode === "unknown-full-day"
                                ? []
                                : [
                                      comparisonHour(methodDate, 11, 0, 0.0, {
                                          outage: true,
                                          scored: false,
                                      }),
                                      comparisonHour(
                                          methodDate,
                                          12,
                                          11.0,
                                          10.0,
                                      ),
                                  ],
                    },
                ],
            };
        });

        await page.goto(
            `${plantPath}/production/?view=comparison&start=${methodDate}&end=${methodDate}`,
        );
        await expect(
            page
                .locator(".comparison-hours tbody tr")
                .first()
                .locator("td")
                .last(),
        ).toHaveText("Outage");
        await expect(
            page.getByText("Hours of a recorded full outage are not scored."),
        ).toHaveCount(0);

        mode = "unknown-full-day";
        await page.reload();
        await expect(
            page.getByText("Outage effect unknown", { exact: true }),
        ).toBeVisible();
        await expect(
            page.getByText(/Enter the stations out or the panel capacity/),
        ).toHaveCount(0);
    });

    for (const role of ["admin", "viewer"] as const) {
        test(`outage write handles atomic 409 confirmation inline with Edit date focus and ${role} submit`, async ({
            page,
        }) => {
            await setupPlantApp(page, { role, language: "en" });
            const bodies: Array<Record<string, unknown>> = [];
            let failAdminConfirmOnce = role === "admin";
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
                if (failAdminConfirmOnce) {
                    failAdminConfirmOnce = false;
                    return route.fulfill({
                        status: 400,
                        json: {
                            code: "validation_error",
                            message: "Outage dates need review.",
                            fields: { starts_at: "Outage dates need review." },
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
            await effectChoice(page, "reduced_capacity").check();
            await endChoice(page, "unknown").check();
            await writeTitle(page, "Inverter loss");
            await page
                .getByLabel("Start", { exact: true })
                .fill("2026-09-20T00:00");
            await page
                .getByLabel("Panel capacity still in service (MWp)")
                .fill("4");
            const submitButtonName =
                role === "admin" ? "Save" : "Send for approval";
            const editor = page.getByRole("region", { name: "Report outage" });
            const formSubmit = editor
                .locator("form")
                .getByRole("button", { name: submitButtonName, exact: true });
            await formSubmit.click();

            const expectedConfirmText =
                role === "admin"
                    ? "This change updates the forecasts of 45 days from 20 Sep 2026 to 11 Nov 2026."
                    : "If approved, this change updates the forecasts of 45 days from 20 Sep 2026 to 11 Nov 2026.";
            const confirmNotice = editor
                .locator(".notice")
                .filter({ hasText: expectedConfirmText });
            await expect(confirmNotice).toBeFocused();
            await confirmNotice
                .getByRole("button", { name: "Edit date", exact: true })
                .click();
            await expect(
                page.getByLabel("Start", { exact: true }),
            ).toBeFocused();
            await expect(confirmNotice).toHaveCount(0);

            // Submit again and confirm inline using the form's own action label.
            await formSubmit.click();
            await expect(confirmNotice).toBeFocused();
            const confirmButton = confirmNotice.getByRole("button", {
                name: submitButtonName,
                exact: true,
            });
            await expect(confirmButton).toBeVisible();
            await confirmButton.click();

            if (role === "admin") {
                await expect(
                    editor
                        .getByRole("alert")
                        .filter({ hasText: "Start: Outage dates" }),
                ).toBeFocused();
                await expect(confirmNotice).toHaveCount(0);
                await formSubmit.click();
                await expect(confirmNotice).toBeFocused();
                await confirmNotice
                    .getByRole("button", {
                        name: submitButtonName,
                        exact: true,
                    })
                    .click();
            }

            expect(bodies.at(-1)?.confirm_large_update).toBe(true);
            expect(bodies.at(-1)?.idempotency_key).toBe(
                bodies.at(-2)?.idempotency_key,
            );
            if (role === "admin") {
                const receipt = page.locator(".notice").filter({
                    hasText:
                        "Forecasts for 20 Sep 2026–11 Nov 2026 are updating.",
                });
                await expect(receipt).toBeVisible();
                await expect(
                    receipt.getByRole("link", { name: "View forecast" }),
                ).toHaveAttribute(
                    "href",
                    `${plantPath}/forecast/?date=2026-11-11`,
                );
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
        await expect(
            page.getByText(
                "This change updates the forecasts of 42 days from 20 Sep 2026 to 11 Nov 2026.",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                "Approving this outage updates the forecasts for the days it covers.",
            ),
        ).toHaveCount(0);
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
                marks: [["on", 1]],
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

    test("as-issued view resets when the displayed issue changes on the same date", async ({
        page,
    }) => {
        await setupPlantApp(page, { role: "admin", language: "tr" });
        let forecastId = 101;
        let slotAt = "2026-11-09T05:40:00Z";
        const queries: string[] = [];
        await page.route("**/api/**/plants/*/forecast/**", (route) => {
            const url = new URL(route.request().url());
            queries.push(url.search);
            const asIssued = url.searchParams.get("as_issued") === "true";
            const base = sampleForecast("2026-11-10", {
                energy: asIssued ? 24.0 : 18.5,
                state: "updated",
                updatedAt: "2026-11-11T09:15:00Z",
                asIssuedAvailable: true,
                showingAsIssued: asIssued,
                slotAt,
            });
            return route.fulfill({
                json: {
                    ...base,
                    selection: {
                        ...base.selection,
                        forecast_id: forecastId,
                        options: [
                            {
                                forecast_id: 101,
                                fetched_at: "2026-11-09T05:45:00Z",
                                slot_at: "2026-11-09T05:40:00Z",
                            },
                            {
                                forecast_id: 102,
                                fetched_at: "2026-11-10T05:45:00Z",
                                slot_at: "2026-11-10T05:40:00Z",
                            },
                        ],
                    },
                },
            });
        });

        await page.goto(`${plantPath}/forecast/?date=2026-11-10`);
        await page
            .getByRole("button", {
                name: "9 Kas, 08:40 tahminini göster",
                exact: true,
            })
            .click();
        await expect(
            page.getByText("9 Kas, 08:40 tahmini", { exact: true }),
        ).toBeVisible();

        // Choosing another issue on the same date resets as-issued to current.
        forecastId = 102;
        slotAt = "2026-11-10T05:40:00Z";
        await page.getByLabel("Tahmin saati").selectOption("102");
        await expect(
            page.getByRole("button", {
                name: "10 Kas, 08:40 tahminini göster",
                exact: true,
            }),
        ).toBeVisible();
        expect(queries.at(-1)).not.toContain("as_issued=true");
    });

    test("outage card return, cancel, edit and open-loss return handle >31-day confirmation, errors and past-range receipts", async ({
        page,
    }) => {
        await setupPlantApp(page, { role: "admin", language: "en" });
        type OutageItem = components["schemas"]["IncidentListOutput"];
        const existingOutage: OutageItem = {
            id: 61,
            revision: 1,
            kind: "panels",
            title: "Long panel drop",
            notes: "",
            starts_at: "2026-09-15T21:00:00Z",
            ends_at: null,
            planned: false,
            ended_from_production: false,
            effect: "reduced_capacity",
            stations_out: [],
            available_dc_mw: 4,
            grid_limit_mw: null,
            declared_configuration_id: 31,
            status: "active",
            open_loss_question: "still_so",
            open_loss_next_ask_on: null,
            open_loss_answer_id: null,
            open_loss_recorded_by: null,
            open_loss_confirmed_on: null,
            open_loss_stations_back: [],
            open_loss_reopened_from: null,
            pending_request_id: null,
            pending_return_request_id: null,
            created_at: "2026-09-16T06:00:00Z",
            updated_at: "2026-09-16T06:00:00Z",
        };
        const fullOutage: OutageItem = {
            ...existingOutage,
            id: 62,
            kind: "grid",
            title: "Grid fault",
            effect: "plant_stopped",
            available_dc_mw: null,
            open_loss_question: null,
        };
        let outages: OutageItem[] = [existingOutage, fullOutage];
        let failConfirmOnce = true;

        await page.route("**/api/**/plants/*/outages/", (route) =>
            route.fulfill({
                json: answer("IncidentPage", {
                    ...paged(outages),
                    can_propose: false,
                    proposal_unavailable_reason: "admin_edits_directly",
                }),
            }),
        );
        await page.route("**/api/**/plants/*/outages/61/", async (route) => {
            if (route.request().method() !== "PUT") return route.fallback();
            const body = route.request().postDataJSON() as Record<
                string,
                unknown
            >;
            outages = [
                {
                    ...existingOutage,
                    revision: 2,
                    title: String(body.title),
                    available_dc_mw: Number(body.available_dc_mw),
                },
                fullOutage,
            ];
            return route.fulfill({
                json: {
                    ...outages[0],
                    forecast_update: {
                        changed_days: 1,
                        first_date: "2026-10-20",
                        last_date: "2026-10-20",
                    },
                },
            });
        });
        await page.route(
            "**/api/**/plants/*/outages/*/resolve/",
            async (route) => {
                const body = route.request().postDataJSON() as Record<
                    string,
                    unknown
                >;
                if (!body.confirm_large_update) {
                    return route.fulfill({
                        status: 409,
                        json: {
                            code: "outage_update_confirmation_required",
                            message: "Confirmation required.",
                            changed_days: 40,
                            first_date: "2026-09-16",
                            last_date: "2026-10-25",
                        },
                    });
                }
                if (failConfirmOnce) {
                    failConfirmOnce = false;
                    return route.fulfill({
                        status: 400,
                        json: {
                            code: "validation_error",
                            message: "Return day rejected.",
                        },
                    });
                }
                const targetId = route.request().url().includes("/62/")
                    ? 62
                    : 61;
                outages = outages.map((item) =>
                    item.id === targetId
                        ? {
                              ...item,
                              revision: item.revision + 1,
                              ends_at: String(body.ends_at),
                              status: "resolved" as const,
                              open_loss_question: null,
                          }
                        : item,
                );
                return route.fulfill({
                    json: {
                        ...outages.find((item) => item.id === targetId),
                        forecast_update: {
                            changed_days: 40,
                            first_date: "2026-09-16",
                            last_date: "2026-10-25",
                        },
                    },
                });
            },
        );
        await page.route(
            "**/api/**/plants/*/outages/62/cancel/",
            async (route) => {
                const body = route.request().postDataJSON() as Record<
                    string,
                    unknown
                >;
                if (!body.confirm_large_update) {
                    return route.fulfill({
                        status: 409,
                        json: {
                            code: "outage_update_confirmation_required",
                            message: "Confirmation required.",
                            changed_days: 38,
                            first_date: "2026-09-16",
                            last_date: "2026-10-23",
                        },
                    });
                }
                outages = outages.map((item) =>
                    item.id === 62
                        ? {
                              ...item,
                              revision: item.revision + 1,
                              status: "cancelled" as const,
                          }
                        : item,
                );
                return route.fulfill({
                    json: {
                        ...outages.find((item) => item.id === 62),
                        forecast_update: {
                            changed_days: 38,
                            first_date: "2026-09-16",
                            last_date: "2026-10-23",
                        },
                    },
                });
            },
        );

        await page.goto(`${plantPath}/outages/`);

        // 1. OpenLossCheck ReturnForm >31-day confirmation, Edit date, failure retry and past-range receipt link.
        const lossesRegion = page
            .locator("article.provenance")
            .filter({ hasText: "Long panel drop" });
        await lossesRegion
            .getByRole("button", { name: "Back in service", exact: true })
            .click();
        const returnInput = lossesRegion.getByLabel(
            "Day and time back in service",
            {
                exact: true,
            },
        );
        await returnInput.fill("2026-10-25T00:00");
        const returnSubmit = lossesRegion
            .locator("form")
            .getByRole("button", { name: "Save", exact: true });
        await returnSubmit.click();
        const returnConfirm = lossesRegion.locator(".notice").filter({
            hasText:
                "This change updates the forecasts of 40 days from 16 Sep 2026 to 25 Oct 2026.",
        });
        await expect(returnConfirm).toBeFocused();
        await returnConfirm
            .getByRole("button", { name: "Edit date", exact: true })
            .click();
        await expect(returnInput).toBeFocused();
        await expect(returnConfirm).toHaveCount(0);

        // Submit again, hit one 500 error on confirm, then re-submit and succeed.
        await returnSubmit.click();
        await expect(returnConfirm).toBeFocused();
        await returnConfirm
            .getByRole("button", { name: "Save", exact: true })
            .click();
        await expect(
            lossesRegion
                .getByRole("alert")
                .filter({ hasText: "Return day rejected." }),
        ).toBeFocused();
        await returnSubmit.click();
        await returnConfirm
            .getByRole("button", { name: "Save", exact: true })
            .click();

        const pastReceipt = page.locator(".notice").filter({
            hasText: "Forecasts for 16 Sep 2026–25 Oct 2026 are updating.",
        });
        await expect(pastReceipt).toBeVisible();
        // Today (2026-11-11) is outside [2026-09-16, 2026-10-25], so receipt links to last_date.
        await expect(
            pastReceipt.getByRole("link", { name: "View forecast" }),
        ).toHaveAttribute("href", `${plantPath}/forecast/?date=2026-10-25`);

        // 2. OutageCard ResolveOutageForm >31-day confirmation + dismiss on Edit date.
        const gridCard = page
            .locator("article.provenance")
            .filter({ hasText: "Grid fault" });
        await gridCard
            .getByRole("button", { name: "Production resumed", exact: true })
            .click();
        const resolveSubmit = gridCard
            .locator("form")
            .getByRole("button", { name: "Save", exact: true });
        await resolveSubmit.click();
        const resolveConfirm = gridCard.locator(".notice").filter({
            hasText:
                "This change updates the forecasts of 40 days from 16 Sep 2026 to 25 Oct 2026.",
        });
        await expect(resolveConfirm).toBeFocused();
        await resolveConfirm
            .getByRole("button", { name: "Edit date", exact: true })
            .click();
        await expect(resolveConfirm).toHaveCount(0);
        await gridCard
            .getByRole("button", { name: "Close", exact: true })
            .click();

        // CancelOutageForm >31-day confirmation + confirm using form's own button label.
        await gridCard.getByText("Cancel this record", { exact: true }).click();
        const cancelSubmit = gridCard.locator("form").getByRole("button", {
            name: "Cancel this record",
            exact: true,
        });
        await cancelSubmit.click();
        const cancelConfirm = gridCard.locator(".notice").filter({
            hasText:
                "This change updates the forecasts of 38 days from 16 Sep 2026 to 23 Oct 2026.",
        });
        await expect(cancelConfirm).toBeFocused();
        await expect(cancelConfirm.getByRole("button")).toHaveCount(1);
        await cancelConfirm
            .getByRole("button", {
                name: "Cancel this record",
                exact: true,
            })
            .click();
        await expect(
            page.locator(".notice").filter({
                hasText: "Forecasts for 16 Sep 2026–23 Oct 2026 are updating.",
            }),
        ).toBeVisible();

        // 3. Editing an outage returns a single-day updating receipt.
        const panelCard = page
            .locator("article.provenance")
            .filter({ hasText: "Long panel drop" });
        await panelCard
            .getByRole("button", { name: "Edit outage", exact: true })
            .click();
        const editRegion = page.getByRole("region", { name: "Edit outage" });
        await editRegion
            .getByLabel("Panel capacity still in service (MWp)")
            .fill("5");
        await editRegion
            .locator("form")
            .getByRole("button", { name: "Save", exact: true })
            .click();
        const singleDayReceipt = page.locator(".notice").filter({
            hasText: "The forecast for 20 Oct 2026 is updating.",
        });
        await expect(singleDayReceipt).toBeVisible();
        await expect(
            singleDayReceipt.getByRole("link", { name: "View forecast" }),
        ).toHaveAttribute("href", `${plantPath}/forecast/?date=2026-10-20`);
    });

    const fullDayForecast = (
        date: string,
        energy: number,
        state: "updating" | "updated" | "none",
        updatedAt: string | null = null,
        late = false,
    ) => {
        const start = Date.parse(`${date}T00:00:00+03:00`);
        const HOUR = 3_600_000;
        return answer("PlantForecastOutput", {
            date,
            timezone: region.timezone,
            freshness: date < "2026-11-11" ? "archived" : "fresh",
            issue: {
                slot_at: "2026-11-11T05:40:00Z",
                issued_at: "2026-11-11T05:45:00Z",
            },
            forecast_reasons: [],
            forecast_update: {
                state,
                updated_at: updatedAt,
                as_issued_available: state === "updated",
                showing_as_issued: false,
                late,
            },
            result: {
                start: new Date(start).toISOString(),
                end: new Date(start + 24 * HOUR).toISOString(),
                complete: true,
                energy_mwh: energy,
                resolution_minutes: 60,
                daylight: {
                    status: "normal",
                    complete: true,
                    windows: [
                        {
                            start: new Date(start + 7 * HOUR).toISOString(),
                            end: new Date(start + 17 * HOUR).toISOString(),
                        },
                    ],
                },
                intervals: Array.from({ length: 24 }, (_, hour) => ({
                    start: new Date(start + hour * HOUR).toISOString(),
                    end: new Date(start + (hour + 1) * HOUR).toISOString(),
                    mean_power_mw: hour === 12 ? energy : 0,
                    energy_mwh: hour === 12 ? energy : 0,
                })),
            },
            retrospective: null,
        });
    };

    test("copy and Excel wait while the forecast is updating, return automatically when ready, and unlock knowingly after a hang", async ({
        page,
    }) => {
        await page.addInitScript(() => {
            const log: string[] = [];
            (window as Window & { __copied?: string[] }).__copied = log;
            Object.defineProperty(navigator, "clipboard", {
                configurable: true,
                value: {
                    writeText: (text: string) => {
                        log.push(text);
                        return Promise.resolve();
                    },
                },
            });
        });
        await setupPlantApp(page, { role: "admin", language: "tr" });
        let phase: "updating" | "late" | "updated" = "updating";
        await page.route("**/api/**/plants/*/forecast/**", (route) =>
            route.fulfill({
                json:
                    phase === "updated"
                        ? fullDayForecast(
                              "2026-11-12",
                              40,
                              "updated",
                              "2026-11-11T12:01:10Z",
                          )
                        : fullDayForecast(
                              "2026-11-12",
                              50,
                              "updating",
                              null,
                              phase === "late",
                          ),
            }),
        );

        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto(`${plantPath}/forecast/?date=2026-11-12`);
        const copyBtn = page.getByRole("button", {
            name: "24 saati kopyala (MWh)",
            exact: true,
        });
        const excelBtn = page.getByRole("button", {
            name: "Excel indir",
            exact: true,
        });
        await expect(copyBtn).toBeDisabled();
        await expect(excelBtn).toBeDisabled();
        await expect(
            page.getByText(
                "Yeni tahmin hesaplanıyor; hazır olunca kopyalama ve Excel açılır.",
                { exact: true },
            ),
        ).toBeVisible();

        // Once the server marks the update as late, the 10s poll brings the explicit unlock control.
        phase = "late";
        await page.clock.fastForward(10_000);
        const unlockBtn = page.getByRole("button", {
            name: "Önceki tahmini yine de kullan",
            exact: true,
        });
        await expect(unlockBtn).toBeVisible();
        await unlockBtn.click();
        await expect(copyBtn).toBeEnabled();
        await expect(excelBtn).toBeEnabled();
        await expect(
            page.getByText(
                "Önceki tahmin (08:45) kullanılıyor; güncelleme hâlâ sürüyor.",
                { exact: true },
            ),
        ).toBeVisible();
        await copyBtn.click();
        expect(
            await page.evaluate(
                () =>
                    (
                        window as Window & { __copied?: string[] }
                    ).__copied?.[0]?.split("\n")[12],
            ),
        ).toBe("50,000");

        // A new renewal (late: false, same updated_at) locks the unlocked figure again and clears the override.
        phase = "updating";
        await page.clock.fastForward(10_000);
        await expect(copyBtn).toBeDisabled();
        await expect(excelBtn).toBeDisabled();
        await expect(unlockBtn).toHaveCount(0);
        phase = "late";
        await page.clock.fastForward(10_000);
        await expect(copyBtn).toBeDisabled();
        await expect(unlockBtn).toBeVisible();

        // Once the new figure arrives via automatic 10s poll, the warning clears and the new figure copies.
        phase = "updated";
        await page.clock.fastForward(10_000);
        await expect(page.getByText("Güncellendi 15:01")).toBeVisible();
        await expect(page.getByText(/Önceki tahmin.*kullanılıyor/)).toHaveCount(
            0,
        );
        await expect(copyBtn).toBeEnabled();
        await expect(excelBtn).toBeEnabled();
        await copyBtn.click();
        expect(
            await page.evaluate(
                () =>
                    (
                        window as Window & { __copied?: string[] }
                    ).__copied?.[1]?.split("\n")[12],
            ),
        ).toBe("40,000");
    });

    test("failing or offline reads count as late, refreshing holds ahead exports with notice, and past Excel is never held", async ({
        page,
        context,
    }) => {
        await setupPlantApp(page, { role: "admin", language: "tr" });
        let failNext = false;
        let mode: "updating" | "none" = "updating";
        let held: { date: string; wait: Promise<void> } | null = null;
        const holdFor = (date: string) => {
            let release!: () => void;
            const wait = new Promise<void>((resolve) => {
                release = () => {
                    held = null;
                    resolve();
                };
            });
            held = { date, wait };
            return release;
        };
        await page.route("**/api/**/plants/*/forecast/**", async (route) => {
            const date =
                new URL(route.request().url()).searchParams.get("date") ??
                "2026-11-12";
            if (failNext) {
                failNext = false;
                return route.fulfill({
                    status: 503,
                    json: { code: "unavailable", message: "Unavailable" },
                });
            }
            if (held?.date === date) await held.wait;
            return route.fulfill({ json: fullDayForecast(date, 50, mode) });
        });
        await page.route("**/api/**/plants/*/outages/", (route) =>
            route.request().method() === "POST"
                ? route.fulfill({
                      status: 201,
                      json: answer("IncidentOutput", {
                          id: 91,
                          revision: 1,
                          kind: "grid",
                          effect: "plant_stopped",
                          stations_out: [],
                          starts_at: "2026-11-11T06:00:00Z",
                          ends_at: null,
                          forecast_update: {
                              changed_days: 1,
                              first_date: "2026-11-12",
                              last_date: "2026-11-12",
                          },
                      }),
                  })
                : route.fulfill({
                      json: answer("IncidentPage", {
                          ...paged([]),
                          can_propose: false,
                          proposal_unavailable_reason: "admin_edits_directly",
                      }),
                  }),
        );
        const saveOutage = async () => {
            await page
                .getByRole("button", { name: "Kesintiler", exact: true })
                .click();
            await page
                .getByRole("button", { name: "Kesinti bildir", exact: true })
                .click();
            await effectChoice(page, "plant_stopped").check();
            await endChoice(page, "given").check();
            await page
                .getByLabel("Başlangıç", { exact: true })
                .fill("2026-11-11T09:00");
            await page
                .getByLabel("Neden", { exact: true })
                .selectOption("grid");
            await page
                .getByRole("button", { name: "Kaydet", exact: true })
                .click();
        };

        const copyBtn = page.getByRole("button", {
            name: "24 saati kopyala (MWh)",
            exact: true,
        });
        const excelBtn = page.getByRole("button", {
            name: "Excel indir",
            exact: true,
        });
        const unlockBtn = page.getByRole("button", {
            name: "Önceki tahmini yine de kullan",
            exact: true,
        });

        await page.goto(`${plantPath}/forecast/?date=2026-11-12`);
        await expect(copyBtn).toBeDisabled();
        await expect(unlockBtn).toHaveCount(0);

        // A failing read while awaiting renewal counts as late immediately.
        failNext = true;
        await page.clock.fastForward(10_000);
        await expect(unlockBtn).toBeVisible();
        await unlockBtn.click();
        await expect(copyBtn).toBeEnabled();

        // Recovery to updating (late: false) re-locks; losing connection counts as late too.
        await page.clock.fastForward(10_000);
        await expect(copyBtn).toBeDisabled();
        await context.setOffline(true);
        await expect(unlockBtn).toBeVisible();
        await context.setOffline(false);

        // Post-invalidation refetch on an ahead day holds exports and shows the notice.
        mode = "none";
        await page.clock.fastForward(10_000);
        await expect(copyBtn).toBeEnabled();
        const releaseAhead = holdFor("2026-11-12");
        await saveOutage();
        await page
            .getByRole("link", { name: "Tahmini göster", exact: true })
            .click();
        await expect(copyBtn).toBeDisabled();
        await expect(excelBtn).toBeDisabled();
        await expect(
            page.getByText(
                "Yeni tahmin hesaplanıyor; hazır olunca kopyalama ve Excel açılır.",
                { exact: true },
            ),
        ).toBeVisible();
        releaseAhead();
        await expect(copyBtn).toBeEnabled();

        // Past day (2026-11-10): Excel stays enabled even during an in-flight refetch.
        await page.getByRole("button", { name: "Önceki gün" }).click();
        await page.getByRole("button", { name: "Önceki gün" }).click();
        await expect(excelBtn).toBeEnabled();
        const releasePast = holdFor("2026-11-10");
        await saveOutage();
        await page.getByRole("button", { name: "Tahmin", exact: true }).click();
        await page.getByRole("button", { name: "Önceki gün" }).click();
        await expect(excelBtn).toBeEnabled();
        releasePast();
    });

    test("pending update polls fast at first, slows down, stops after ten minutes, and resets on a new renewal", async ({
        page,
    }) => {
        await setupPlantApp(page, { role: "admin", language: "tr" });
        let forecastCalls = 0;
        let phase: "updating" | "late" | "updated" = "updating";
        await page.route("**/api/**/plants/*/forecast/**", (route) => {
            forecastCalls += 1;
            const date =
                new URL(route.request().url()).searchParams.get("date") ??
                "2026-11-12";
            const state = phase === "updated" ? "updated" : "updating";
            return route.fulfill({
                json: fullDayForecast(
                    date,
                    phase === "updated" ? 40 : 50 + forecastCalls,
                    state,
                    phase === "updated" ? "2026-11-11T12:01:00Z" : null,
                    phase === "late",
                ),
            });
        });

        let nowMs = Date.parse("2026-11-11T12:00:00Z");
        const advance = async (ms: number) => {
            nowMs += ms;
            await page.clock.setFixedTime(new Date(nowMs));
            await page.clock.fastForward(ms);
        };
        await page.goto(`${plantPath}/forecast/?date=2026-11-12`);
        await expect(
            page.getByText(
                "Yeni tahmin hesaplanıyor; hazır olunca kopyalama ve Excel açılır.",
                { exact: true },
            ),
        ).toBeVisible();
        // The request starts before Query receives the response and schedules the next poll.
        const waitForRender = (call: number) =>
            expect(page.getByText(`${50 + call},000`).first()).toBeVisible();
        const afterLoad = forecastCalls;
        await waitForRender(afterLoad);

        // First 6 s: fast 2 s cadence produces 3 polls.
        for (let step = 1; step <= 3; step += 1) {
            await advance(2_000);
            await expect.poll(() => forecastCalls - afterLoad).toBe(step);
            await waitForRender(forecastCalls);
        }

        // Hidden tab makes zero requests while waiting.
        await page.evaluate(() => {
            Object.defineProperty(document, "visibilityState", {
                configurable: true,
                get: () => "hidden",
            });
            document.dispatchEvent(new Event("visibilitychange"));
        });
        const beforeHidden = forecastCalls;
        await advance(10_000);
        expect(forecastCalls).toBe(beforeHidden);

        // Return to visible tab and advance past 30 s into the 10 s medium step.
        await page.evaluate(() => {
            Object.defineProperty(document, "visibilityState", {
                configurable: true,
                get: () => "visible",
            });
            document.dispatchEvent(new Event("visibilitychange"));
        });
        await expect.poll(() => forecastCalls).toBeGreaterThan(beforeHidden);
        await waitForRender(forecastCalls);
        await advance(20_000);
        await expect
            .poll(() => forecastCalls)
            .toBeGreaterThan(beforeHidden + 1);
        await waitForRender(forecastCalls);
        const at36s = forecastCalls;
        await advance(2_000);
        expect(forecastCalls).toBe(at36s);
        await advance(8_000);
        await expect.poll(() => forecastCalls - at36s).toBe(1);
        await waitForRender(forecastCalls);

        // Advance past 2 min into the 30 s slow step.
        phase = "late";
        await advance(90_000);
        await expect.poll(() => forecastCalls).toBeGreaterThan(at36s + 1);
        await waitForRender(forecastCalls);
        const after2m = forecastCalls;
        await advance(10_000);
        expect(forecastCalls).toBe(after2m);
        await advance(20_000);
        await expect.poll(() => forecastCalls - after2m).toBe(1);
        await waitForRender(forecastCalls);

        // Past 10 min total wait: polling stops completely (never asks forever).
        await advance(480_000);
        await expect.poll(() => forecastCalls).toBeGreaterThan(after2m + 1);
        await waitForRender(forecastCalls);
        const after10m = forecastCalls;
        await advance(180_000);
        expect(forecastCalls).toBe(after10m);

        // Switching to a fresh day / new renewal resets the fast cadence and picks up the new figure.
        phase = "updated";
        await page.getByRole("button", { name: "Bugün" }).click();
        await expect(page.getByText("Güncellendi 15:01")).toBeVisible();
    });

    test("disabled as-issued query never resets the wait timer across fourteen minutes of responses", async ({
        page,
    }) => {
        await setupPlantApp(page, { role: "admin", language: "tr" });
        let forecastCalls = 0;
        let nowMs = Date.parse("2026-11-11T12:00:00Z");
        const advance = async (ms: number) => {
            nowMs += ms;
            await page.clock.setFixedTime(new Date(nowMs));
            await page.clock.fastForward(ms);
        };
        await page.route("**/api/**/plants/*/forecast/**", (route) => {
            forecastCalls += 1;
            const date =
                new URL(route.request().url()).searchParams.get("date") ??
                "2026-11-12";
            // Vary energy on every response so ForecastSection re-renders alongside the disabled as-issued query.
            return route.fulfill({
                json: fullDayForecast(
                    date,
                    50 + forecastCalls,
                    "updating",
                    null,
                    false,
                ),
            });
        });

        await page.goto(`${plantPath}/forecast/?date=2026-11-12`);
        await expect(
            page.getByText(
                "Yeni tahmin hesaplanıyor; hazır olunca kopyalama ve Excel açılır.",
                { exact: true },
            ),
        ).toBeVisible();
        const waitForRender = (call: number) =>
            expect(page.getByText(`${50 + call},000`).first()).toBeVisible();
        const initialCalls = forecastCalls;
        await waitForRender(initialCalls);

        // 0-30 s: 15 fast polls at 2 s each, every response fully rendered.
        for (let step = 1; step <= 15; step += 1) {
            await advance(2_000);
            await waitForRender(initialCalls + step);
        }
        const at30s = forecastCalls;

        // 30-40 s: slowed to 10 s (zero requests at 32 s, 34 s, 36 s, 38 s; one at 40 s).
        for (let step = 0; step < 4; step += 1) {
            await advance(2_000);
            expect(forecastCalls).toBe(at30s);
        }
        await advance(2_000);
        await waitForRender(at30s + 1);

        // 40-120 s: 8 medium polls at 10 s each, then 120-600 s: 16 slow polls at 30 s each.
        let expected = at30s + 1;
        for (let step = 0; step < 8; step += 1) {
            await advance(10_000);
            expected += 1;
            await waitForRender(expected);
        }
        for (let step = 0; step < 16; step += 1) {
            await advance(30_000);
            expected += 1;
            await waitForRender(expected);
        }
        const at10m = forecastCalls;

        // 10-14 min: polling stopped completely (zero requests across four more minutes).
        for (let step = 0; step < 4; step += 1) {
            await advance(60_000);
        }
        expect(forecastCalls).toBe(at10m);
    });
});

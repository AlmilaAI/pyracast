import type { Page } from "@playwright/test";
import type { components } from "@/lib/schema";
import { accessibilityViolations } from "./support/accessibility";
import { errorBody } from "./support/errors";
import { plantPath } from "./support/forecast-series";
import { activeOutage } from "./support/plant-screens";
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
    unlicensed30KwUnits,
} from "./support/workspace";

type Schemas = components["schemas"];

const NOW_ISO = "2027-01-05T07:20:00Z"; // 10:20 Europe/Istanbul
const START_ISO = "2027-01-05T07:15:00Z"; // 10:15 Europe/Istanbul -> DBP deadline 11:15
const TARGET_DAY = "2027-01-06";

async function watchCspViolations(page: Page) {
    await page.addInitScript(() => {
        const list: string[] = [];
        (window as unknown as { __cspViolations?: string[] }).__cspViolations =
            list;
        window.addEventListener("securitypolicyviolation", (event) => {
            list.push(`${event.violatedDirective}: ${event.blockedURI}`);
        });
    });
    return () =>
        page.evaluate(
            () =>
                (window as unknown as { __cspViolations?: string[] })
                    .__cspViolations ?? [],
        );
}

async function setupWorkspace(
    page: Page,
    {
        language = "tr",
        role = "admin",
        supportVisit = false,
        viewport = { width: 390, height: 844 },
        clockMode = "fixed",
    }: {
        language?: "tr" | "en";
        role?: "admin" | "viewer";
        supportVisit?: boolean;
        viewport?: { width: number; height: number };
        clockMode?: "fixed" | "install";
    } = {},
) {
    await page.setViewportSize(viewport);
    if (clockMode === "install") {
        await page.clock.install({ time: new Date(NOW_ISO) });
    } else {
        await page.clock.setFixedTime(new Date(NOW_ISO));
    }
    const account = await mockApi(page);
    account.current = accountWith({
        language_preference: language,
        is_platform_account: supportVisit,
        can_admin: supportVisit,
    });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: {
                ...sessionIdentity(account.current),
                language,
                ...(supportVisit
                    ? {
                          support: {
                              visit_id: 9,
                              tenant_id: 1,
                              workspace: "Güneş Enerji",
                              editing: true,
                              ends_at: "2099-01-01T00:00:00Z",
                          },
                      }
                    : {}),
            },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Güneş Enerji", role }),
                tenantRow({ id: 2, name: "Anadolu Portföy", role: "admin" }),
            ]),
        }),
    );
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    id: 11,
                    name: "Antalya GES",
                    plant: {
                        ...plant,
                        id: 21,
                        name: "Antalya Güneş 1",
                        market_code: {
                            code: "40W000005013701Q",
                            registered_name: "ANTALYA GES",
                        },
                    },
                },
                {
                    ...region,
                    id: 12,
                    name: "Konya GES",
                    plant: {
                        ...plant,
                        id: 22,
                        name: "Konya Bozkır GES",
                        market_code: {
                            code: "40W000009998887K",
                            registered_name: "KONYA BOZKIR GES",
                        },
                    },
                },
            ]),
        }),
    );
    return account;
}

function sampleMarketClock(): Schemas["MarketClockOutput"] {
    return {
        plant_id: 21,
        date: TARGET_DAY,
        timezone: "Europe/Istanbul",
        as_of: NOW_ISO,
        measurement_basis: "net_export",
        display_units: defaultDisplayUnits,
        unavailable_reason: null,
        forecasts_off_since: null,
        morning: {
            issued_at: "2027-01-05T06:00:00Z", // 09:00 Istanbul
            updated_at: null,
            provisional_record_days: null,
            outage_adjusted: false,
        },
        latest: {
            issued_at: "2027-01-05T06:00:00Z",
            updated_at: "2027-01-05T07:15:00Z", // 10:15 Istanbul
            provisional_record_days: null,
            outage_adjusted: true,
        },
        cause: "both",
        gates: {
            timezone: "Europe/Istanbul",
            standard_schedule: true,
            gop: { closes_at: "2027-01-05T09:30:00Z", open: true }, // 12:30
            kgup: { closes_at: "2027-01-05T12:30:00Z", open: true }, // 15:30
            last_plan_update: {
                closes_at: "2027-01-06T19:30:00Z",
                open: true,
            }, // 22:30
        },
        hours: [
            {
                start: "2027-01-06T07:00:00Z", // 10:00
                end: "2027-01-06T08:00:00Z",
                morning_mwh: 8.5,
                latest_mwh: 6.2,
                delta_mwh: -2.3,
                cause: "outage_edit",
                plan_update_closes_at: "2027-01-06T06:30:00Z", // 09:30
                plan_update_open: true,
            },
            {
                start: "2027-01-06T08:00:00Z", // 11:00
                end: "2027-01-06T09:00:00Z",
                morning_mwh: 9.0,
                latest_mwh: 9.8,
                delta_mwh: 0.8,
                cause: "weather_update",
                plan_update_closes_at: "2027-01-06T07:30:00Z", // 10:30
                plan_update_open: true,
            },
            {
                start: "2027-01-06T09:00:00Z", // 12:00 (unchanged = 0)
                end: "2027-01-06T10:00:00Z",
                morning_mwh: 7.4,
                latest_mwh: 7.4,
                delta_mwh: 0,
                cause: "unchanged",
                plan_update_closes_at: "2027-01-06T08:30:00Z", // 11:30
                plan_update_open: true,
            },
        ],
    };
}

test("CLOCK1 panel renders skeleton, 09:00 vs latest delta, Multiple causes, gates and zero overflow at 390px", async ({
    page,
}) => {
    const getCsp = await watchCspViolations(page);
    await setupWorkspace(page, { language: "tr" });

    let releaseClock!: () => void;
    const gate = new Promise<void>((resolve) => {
        releaseClock = resolve;
    });
    await page.route("**/api/**/forecast/market-clock/**", async (route) => {
        await gate;
        await route.fulfill({ json: sampleMarketClock() });
    });

    await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
    await page.locator("[data-market-clock-toggle]").click();

    const loadingPanel = page.locator('[data-market-clock="loading"]');
    await expect(loadingPanel).toBeVisible();
    await expect(
        loadingPanel.locator('[data-skeleton="clock-delta"]'),
    ).toHaveAttribute("aria-busy", "true");

    releaseClock();

    const readyPanel = page.locator('[data-market-clock="ready"]');
    await expect(readyPanel).toBeVisible();

    // Gate badges: 12:30, 15:30, 22:30 + honest "Birden fazla neden" for `both`.
    await expect(readyPanel.locator('[data-gate="gop"]')).toContainText(
        "12:30",
    );
    await expect(readyPanel.locator('[data-gate="kgup"]')).toContainText(
        "15:30",
    );
    await expect(readyPanel.locator('[data-gate="lastPlan"]')).toContainText(
        "22:30",
    );
    await expect(readyPanel.locator(".mc-head .tag")).toHaveText(
        "Birden fazla neden",
    );

    // Summary uses true minus U+2212 and exact changed hour count.
    await expect(readyPanel.locator(".mc-summary")).toContainText(
        "2 saat değişti · toplam −1,50 MWh",
    );

    const rows = readyPanel.locator("[data-market-clock-hour]");
    await expect(rows).toHaveCount(2);
    await expect(rows.nth(0)).toContainText("−2,300");
    await expect(rows.nth(0)).toContainText("Kesinti kaydı");
    await expect(rows.nth(0)).toContainText("H-30 09:30 · açık");
    await expect(rows.nth(1)).toContainText("+0,800");
    await expect(rows.nth(1)).toContainText("Yeni hava verisi");

    // Toggle unchanged hour disclosure.
    await readyPanel
        .getByRole("button", { name: "Değişmeyen 1 saati göster" })
        .click();
    await expect(rows).toHaveCount(3);
    await expect(rows.nth(2)).toContainText("Değişmedi");

    const fontVariant = await rows
        .first()
        .evaluate((el) => getComputedStyle(el).fontVariantNumeric);
    expect(fontVariant).toContain("tabular-nums");

    const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth - window.innerWidth,
    );
    expect(overflow).toBeLessThanOrEqual(0);
    expect(await getCsp()).toEqual([]);
    expect(await accessibilityViolations(page)).toEqual([]);
});

test("CLOCK1 shows sub-0.1 MWh kWh plant changes honestly, labels partial missing-baseline totals, and flips expired gates on refresh failure", async ({
    page,
}) => {
    await setupWorkspace(page, { language: "tr", clockMode: "install" });

    // 1) 30 kW unlicensed plant dropping 4 * 20 kWh (-80 kWh = -0.08 MWh < 0.1 MWh): never says "no change".
    let failRefresh = false;
    await page.route("**/api/**/forecast/market-clock/**", (route) => {
        if (failRefresh) {
            return route.fulfill({
                status: 500,
                json: errorBody("server_error", "Refresh failed"),
            });
        }
        return route.fulfill({
            json: {
                ...sampleMarketClock(),
                display_units: unlicensed30KwUnits,
                cause: "outage_edit",
                hours: [7, 8, 9, 10].map((utcHour) => ({
                    start: `2027-01-06T${String(utcHour).padStart(2, "0")}:00:00Z`,
                    end: `2027-01-06T${String(utcHour + 1).padStart(2, "0")}:00:00Z`,
                    morning_mwh: 0.02,
                    latest_mwh: 0,
                    delta_mwh: -0.02,
                    cause: "outage_edit",
                    plan_update_closes_at: `2027-01-06T${String(utcHour - 1).padStart(2, "0")}:30:00Z`,
                    plan_update_open: true,
                })),
            },
        });
    });

    await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
    await page.locator("[data-market-clock-toggle]").click();

    const ready = page.locator('[data-market-clock="ready"]');
    await expect(ready.locator(".mc-summary")).toContainText(
        "4 saat değişti · toplam −80,0 kWh",
    );
    await expect(ready.locator("[data-market-clock-hour]")).toHaveCount(4);
    await expect(ready.locator('[data-gate="gop"]')).toHaveAttribute(
        "data-open",
        "true",
    );

    // 2) Advance clock past 12:30 Istanbul (09:30Z -> +2h11m from 07:20Z) while refresh returns 500.
    failRefresh = true;
    await page.clock.fastForward(131 * 60 * 1000);
    await expect(ready.locator('[data-gate="gop"]')).toHaveAttribute(
        "data-open",
        "false",
    );
    await expect(ready.locator('[data-gate="gop"]')).toContainText("kapandı");
    await expect(ready.locator(".notice.error")).toContainText(
        "Refresh failed",
    );

    // 3) Partial missing morning baseline explicitly labels partial delta (never unqualified day total).
    failRefresh = false;
    await page.route("**/api/**/forecast/market-clock/**", (route) =>
        route.fulfill({
            json: {
                ...sampleMarketClock(),
                cause: "outage_edit",
                hours: [
                    {
                        start: "2027-01-06T07:00:00Z",
                        end: "2027-01-06T08:00:00Z",
                        morning_mwh: 8.5,
                        latest_mwh: 6.2,
                        delta_mwh: -2.3,
                        cause: "outage_edit",
                        plan_update_closes_at: "2027-01-06T06:30:00Z",
                        plan_update_open: true,
                    },
                    {
                        start: "2027-01-06T08:00:00Z",
                        end: "2027-01-06T09:00:00Z",
                        morning_mwh: null,
                        latest_mwh: 9.0,
                        delta_mwh: null,
                        cause: "missing_morning",
                        plan_update_closes_at: "2027-01-06T07:30:00Z",
                        plan_update_open: true,
                    },
                ],
            },
        }),
    );
    await ready.locator(".notice.error button").click();
    await expect(ready.locator(".mc-summary")).toContainText(
        "kısmi fark −2,30 MWh (1 saatte 09:00 kaydı yok)",
    );
    await expect(
        ready.locator("[data-market-clock-hour]").nth(1),
    ).toContainText("—");
});

test("CLOCK1 handles nullable gates on forecasts_off, empty hours, and error retry cleanly", async ({
    page,
}) => {
    await setupWorkspace(page, { language: "en" });

    // 1) forecasts_off with gates: null
    await page.route("**/api/**/forecast/market-clock/**", (route) =>
        route.fulfill({
            json: {
                ...sampleMarketClock(),
                unavailable_reason: "forecasts_off",
                forecasts_off_since: "2027-01-02",
                morning: null,
                latest: null,
                cause: null,
                gates: null,
                hours: [],
            },
        }),
    );
    await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
    await page.locator("[data-market-clock-toggle]").click();
    const unavailable = page.locator('[data-market-clock="unavailable"]');
    await expect(unavailable).toBeVisible();
    await expect(unavailable).toContainText("turned off since");
    await expect(unavailable.locator("[data-gate]")).toHaveCount(0);

    // 2) empty hours with gates present
    await page.route("**/api/**/forecast/market-clock/**", (route) =>
        route.fulfill({
            json: {
                ...sampleMarketClock(),
                hours: [],
            },
        }),
    );
    await page.reload();
    await page.locator("[data-market-clock-toggle]").click();
    const emptyPanel = page.locator('[data-market-clock="empty"]');
    await expect(emptyPanel).toBeVisible();
    await expect(emptyPanel).toContainText(
        "No daylight hours to compare for this day.",
    );
    await expect(emptyPanel.locator('[data-gate="gop"]')).toBeVisible();

    // 3) error -> retry -> ready
    let attempts = 0;
    await page.route("**/api/**/forecast/market-clock/**", (route) => {
        attempts += 1;
        if (attempts === 1) {
            return route.fulfill({
                status: 500,
                json: errorBody("server_error", "Temporary failure"),
            });
        }
        return route.fulfill({ json: sampleMarketClock() });
    });
    await page.reload();
    await page.locator("[data-market-clock-toggle]").click();
    const errorPanel = page.locator('[data-market-clock="error"]');
    await expect(errorPanel).toBeVisible();
    await errorPanel.getByRole("button", { name: "Try again" }).click();
    await expect(page.locator('[data-market-clock="ready"]')).toBeVisible();
});

test("RELAY1 sheet lets viewer confirm Gördüm, keeps button mounted with aria-busy during POST, formats non-negative loss magnitude, and restores focus", async ({
    page,
}) => {
    const getCsp = await watchCspViolations(page);
    await page.addInitScript(() => {
        let copied = "";
        Object.defineProperty(navigator, "clipboard", {
            configurable: true,
            value: {
                writeText: (text: string) => {
                    copied = text;
                    return Promise.resolve();
                },
                readText: () => Promise.resolve(copied),
            },
        });
    });

    // Viewer member MUST be able to confirm Gördüm (backend permission is PERSONAL).
    await setupWorkspace(page, { language: "tr", role: "viewer" });

    const outageRow: Schemas["IncidentListOutput"] = {
        ...activeOutage,
        id: 77,
        revision: 2,
        kind: "inverter",
        effect: "stations_out",
        stations_out: [1, 2],
        title: "Köşk 1-2 açtı",
        notes: "Saha ekibi yolda",
        starts_at: START_ISO,
        ends_at: null,
        created_at: NOW_ISO,
        updated_at: NOW_ISO,
        pending_request_id: null,
        pending_return_request_id: null,
        open_loss_question: null,
        open_loss_next_ask_on: null,
        open_loss_answer_id: null,
        open_loss_recorded_by: null,
        open_loss_confirmed_on: null,
        dbp_notice: {
            certainty: "required",
            filer: "plant",
            facility: "ANTALYA GES",
            eic: "40W000005013701Q",
            uevcb: "40W000005013702O",
            planned: false,
            overlaps: false,
            rows: [
                {
                    starts_at: START_ISO,
                    ends_at: null,
                    available_mw: 10,
                    unavailable_mw: 30,
                },
            ],
        },
    };

    let acknowledged: Schemas["IncidentAcknowledgementOutput"] | null = null;
    let postedRevision: number | null = null;
    let releaseAck!: () => void;
    const ackGate = new Promise<void>((resolve) => {
        releaseAck = resolve;
    });

    await page.route("**/api/**/plants/*/outages/", (route) =>
        route.fulfill({
            json: answer("IncidentPage", {
                ...paged([outageRow]),
                can_propose: true,
                proposal_unavailable_reason: null,
            }),
        }),
    );

    await page.route(
        "**/api/**/plants/*/outages/77/acknowledgements/**",
        (route) =>
            route.fulfill({
                json: {
                    ...paged(
                        acknowledged
                            ? [
                                  {
                                      ...acknowledged,
                                      kind: outageRow.kind,
                                      title: outageRow.title,
                                      notes: outageRow.notes,
                                      effect: outageRow.effect,
                                      starts_at: outageRow.starts_at,
                                      ends_at: outageRow.ends_at,
                                      planned: outageRow.planned,
                                      stations_out: outageRow.stations_out,
                                      available_dc_mw:
                                          outageRow.available_dc_mw,
                                      grid_limit_mw: outageRow.grid_limit_mw,
                                  },
                              ]
                            : [],
                    ),
                    incident_id: 77,
                    revision: outageRow.revision,
                    acknowledgement_status: acknowledged
                        ? "acknowledged"
                        : "pending",
                    acknowledgement_status_label: acknowledged
                        ? "Seen"
                        : "Not seen yet",
                },
            }),
    );

    await page.route(
        "**/api/**/plants/*/outages/77/acknowledge/",
        async (route) => {
            const body = route.request().postDataJSON() as {
                expected_revision: number;
            };
            postedRevision = body.expected_revision;
            await ackGate;
            // Real DB constraint requires estimated_impact_mwh >= 0 (non-negative loss magnitude).
            acknowledged = {
                incident_id: 77,
                revision_acknowledged: 2,
                acknowledged_at: "2027-01-05T07:24:00Z", // 10:24 Istanbul
                acknowledged_by: { name: "A. Yılmaz" },
                estimated_impact_mwh: 6.8,
            };
            await route.fulfill({ json: acknowledged });
        },
    );

    await page.goto(`${plantPath}/outages/`);
    const trigger = page.locator(
        'button[data-opens="receipt"][data-outage="77"]',
    );
    await expect(trigger).toBeVisible();

    // Open -> verify native <dialog> + 48x48 close button -> Escape restores focus.
    await trigger.click();
    const sheet = page.locator('dialog[data-outage-receipt-sheet="77"]');
    await expect(sheet).toBeVisible();

    const closeBtn = sheet.getByRole("button", { name: "Kapat" });
    const closeSize = await closeBtn.evaluate((el) => ({
        w: (el as HTMLElement).offsetWidth,
        h: (el as HTMLElement).offsetHeight,
    }));
    expect(closeSize.w).toBeGreaterThanOrEqual(48);
    expect(closeSize.h).toBeGreaterThanOrEqual(48);

    await expect(sheet.locator("[data-impact-snapshot]")).toContainText(
        "— (Henüz hesaplanmadı)",
    );
    await expect(sheet.locator("[data-dbp-deadline]")).toHaveText(
        "En geç 11:15",
    );

    await page.keyboard.press("Escape");
    await expect(sheet).toBeHidden();
    await expect(trigger).toBeFocused();

    // Re-open -> click Gördüm -> verify button stays mounted with aria-busy="true" and sharing disabled while sending.
    await trigger.click();
    await expect(sheet).toBeVisible();

    const ackButton = sheet.getByRole("button", {
        name: "Gördüm",
        exact: true,
    });
    expect(
        await ackButton.evaluate((el) => (el as HTMLElement).offsetHeight),
    ).toBeGreaterThanOrEqual(48);
    await ackButton.click();

    const sendingButton = sheet.getByRole("button", {
        name: "Kaydediliyor…",
        exact: true,
    });
    await expect(sendingButton).toBeVisible();
    await expect(sendingButton).toHaveAttribute("aria-busy", "true");
    await expect(sendingButton).toBeDisabled();
    await expect(
        sheet.getByRole("button", { name: "WhatsApp metnini kopyala" }),
    ).toBeDisabled();

    releaseAck();

    expect(postedRevision).toBe(2);
    const ackBanner = sheet.locator('[data-ack-status="acknowledged"]');
    await expect(ackBanner).toBeVisible();
    await expect(ackBanner).toContainText("A. Yılmaz");
    await expect(ackBanner).toContainText("10:24");
    await expect(sheet.locator("[data-impact-snapshot]")).toContainText(
        "−6,80 MWh",
    );
    await expect(sheet).toContainText(
        "Gördüm demek KGÜP'ü veya DBP bildirimini göndermez.",
    );

    await sheet
        .getByRole("button", { name: "WhatsApp metnini kopyala" })
        .click();
    await expect(
        sheet.getByRole("button", { name: "Kopyalandı" }),
    ).toBeVisible();
    const copied = await page.evaluate(() => navigator.clipboard.readText());
    expect(copied).toContain("Köşk 1-2 açtı");
    expect(copied).toContain("En geç 11:15");
    expect(copied).toContain("−6,80 MWh");
    expect(copied).toContain("A. Yılmaz");

    // Download Canvas2D PNG summary card and verify suggested filename.
    const downloadPromise = page.waitForEvent("download");
    await sheet.getByRole("button", { name: "Özet PNG" }).click();
    const download = await downloadPromise;
    expect(download.suggestedFilename()).toMatch(/\.png$/);

    // Verify PNG card export failure surfaces an alert cleanly.
    await page.evaluate(() => {
        HTMLCanvasElement.prototype.toBlob = (cb) => cb(null);
    });
    await sheet.getByRole("button", { name: "Özet PNG" }).click();
    await expect(
        sheet.getByText("Özet PNG hazırlanamadı.", { exact: true }),
    ).toBeVisible();

    const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth - window.innerWidth,
    );
    expect(overflow).toBeLessThanOrEqual(0);
    expect(await getCsp()).toEqual([]);
    expect(await accessibilityViolations(page)).toEqual([]);

    await sheet.getByRole("button", { name: "Kapat" }).click();
    await expect(sheet).toBeHidden();
    await expect(trigger).toBeFocused();
});

test("RELAY1 prevents old revision impact/receipt leak, handles 400 incident_closed, 409 refresh, and uncertain POST honestly", async ({
    page,
}) => {
    await setupWorkspace(page, { language: "en" });

    let currentRevision = 3;
    const makeRow = (rev: number): Schemas["IncidentListOutput"] => ({
        ...activeOutage,
        id: 88,
        revision: rev,
        title: `Feeder trip v${rev}`,
        starts_at: START_ISO,
        ends_at: null,
        created_at: NOW_ISO,
        updated_at: NOW_ISO,
        pending_request_id: null,
        pending_return_request_id: null,
        open_loss_question: null,
        open_loss_next_ask_on: null,
        open_loss_answer_id: null,
        open_loss_recorded_by: null,
        open_loss_confirmed_on: null,
    });

    await page.route("**/api/**/plants/*/outages/", (route) =>
        route.fulfill({
            json: answer("IncidentPage", {
                ...paged([makeRow(currentRevision)]),
                can_propose: false,
                proposal_unavailable_reason: "admin_edits_directly",
            }),
        }),
    );

    // Realistic stale history: revision 2 was seen with 4.0 MWh impact, current revision is 3.
    await page.route(
        "**/api/**/plants/*/outages/88/acknowledgements/**",
        (route) =>
            route.fulfill({
                json: {
                    ...paged([
                        {
                            incident_id: 88,
                            revision_acknowledged: 2,
                            acknowledged_at: "2027-01-05T07:10:00Z",
                            acknowledged_by: { name: "B. Kaya" },
                            estimated_impact_mwh: 4.0,
                            kind: activeOutage.kind,
                            title: "Feeder trip v2",
                            notes: "",
                            effect: activeOutage.effect,
                            starts_at: START_ISO,
                            ends_at: null,
                            planned: false,
                            stations_out: [],
                            available_dc_mw: null,
                            grid_limit_mw: null,
                        },
                    ]),
                    incident_id: 88,
                    revision: currentRevision,
                    acknowledgement_status: "stale",
                    acknowledgement_status_label: "Changed since seen",
                },
            }),
    );

    let mode: "409" | "400_closed" | "abort" = "409";
    await page.route("**/api/**/plants/*/outages/88/acknowledge/", (route) => {
        if (mode === "409") {
            currentRevision = 4;
            return route.fulfill({
                status: 409,
                json: errorBody(
                    "incident_revision_changed",
                    "Outage changed since you opened it.",
                ),
            });
        }
        if (mode === "400_closed") {
            return route.fulfill({
                status: 400,
                json: errorBody(
                    "incident_closed",
                    "Closed outages cannot be acknowledged.",
                ),
            });
        }
        return route.abort("failed");
    });

    await page.goto(`${plantPath}/outages/`);
    await page
        .locator('button[data-opens="receipt"][data-outage="88"]')
        .click();

    const sheet = page.locator('dialog[data-outage-receipt-sheet="88"]');
    await expect(sheet.locator('[data-ack-status="stale"]')).toBeVisible();
    // Crucial: old v2 impact (4.0 MWh) MUST NOT leak onto current v3 impact snapshot!
    await expect(sheet.locator("[data-impact-snapshot]")).toContainText(
        "— (Not yet calculated)",
    );

    // 1) 409 conflict disables Seen and blocks sharing until refreshed; refresh updates to v4.
    await sheet.getByRole("button", { name: "Seen", exact: true }).click();
    await expect(sheet.locator(".notice.warning")).toContainText(
        "Outage changed since you opened it.",
    );
    await expect(
        sheet.getByRole("button", { name: "Seen", exact: true }),
    ).toBeDisabled();
    await expect(
        sheet.getByRole("button", { name: "Copy handoff text" }),
    ).toBeDisabled();

    await sheet.getByRole("button", { name: "Refresh list" }).click();
    await expect(sheet).toContainText("v4");
    await expect(
        sheet.getByRole("button", { name: "Seen", exact: true }),
    ).toBeEnabled();

    // 2) Uncertain network failure after POST aborts blocks sharing until refreshed.
    let failHistoryAfterAbort = true;
    await page.route(
        "**/api/**/plants/*/outages/88/acknowledgements/**",
        (route) => {
            if (failHistoryAfterAbort) {
                return route.abort("failed");
            }
            return route.fulfill({
                json: {
                    ...paged([]),
                    incident_id: 88,
                    revision: currentRevision,
                    acknowledgement_status: "pending",
                    acknowledgement_status_label: "Not seen yet",
                },
            });
        },
    );
    mode = "abort";
    await sheet.getByRole("button", { name: "Seen", exact: true }).click();
    await expect(sheet.locator(".notice.warning")).toBeVisible();
    await expect(
        sheet.getByRole("button", { name: "Copy handoff text" }),
    ).toBeDisabled();

    failHistoryAfterAbort = false;
    await sheet.getByRole("button", { name: "Refresh list" }).click();
    await expect(
        sheet.getByRole("button", { name: "Copy handoff text" }),
    ).toBeEnabled();

    // 3) HTTP 400 incident_closed hides Seen button and renders closed state (not stale prompt).
    mode = "400_closed";
    await sheet.getByRole("button", { name: "Seen", exact: true }).click();
    await expect(sheet.locator(".notice.error")).toContainText(
        "Closed outages cannot be acknowledged.",
    );
    await expect(
        sheet.getByRole("button", { name: "Seen", exact: true }),
    ).toHaveCount(0);
    await expect(sheet.locator('[data-ack-status="closed"]')).toBeVisible();
});

test("RELAY1 hides Gördüm during support visit even with editing enabled, and formats genuine 0 MWh impact distinctly from null", async ({
    page,
}) => {
    await setupWorkspace(page, {
        language: "tr",
        role: "admin",
        supportVisit: true,
    });

    const outageRow: Schemas["IncidentListOutput"] = {
        ...activeOutage,
        id: 91,
        revision: 1,
        title: "Gece açması",
        starts_at: START_ISO,
        ends_at: null,
        created_at: NOW_ISO,
        updated_at: NOW_ISO,
        pending_request_id: null,
        pending_return_request_id: null,
        open_loss_question: null,
        open_loss_next_ask_on: null,
        open_loss_answer_id: null,
        open_loss_recorded_by: null,
        open_loss_confirmed_on: null,
    };

    await page.route("**/api/**/plants/*/outages/", (route) =>
        route.fulfill({
            json: answer("IncidentPage", {
                ...paged([outageRow]),
                can_propose: false,
                proposal_unavailable_reason: "admin_edits_directly",
            }),
        }),
    );

    await page.route(
        "**/api/**/plants/*/outages/91/acknowledgements/**",
        (route) =>
            route.fulfill({
                json: {
                    ...paged([
                        {
                            incident_id: 91,
                            revision_acknowledged: 1,
                            acknowledged_at: "2027-01-05T07:22:00Z",
                            acknowledged_by: { name: "E. Demir" },
                            estimated_impact_mwh: 0,
                            kind: outageRow.kind,
                            title: outageRow.title,
                            notes: "",
                            effect: outageRow.effect,
                            starts_at: START_ISO,
                            ends_at: null,
                            planned: false,
                            stations_out: [],
                            available_dc_mw: null,
                            grid_limit_mw: null,
                        },
                    ]),
                    incident_id: 91,
                    revision: 1,
                    acknowledgement_status: "acknowledged",
                    acknowledgement_status_label: "Seen",
                },
            }),
    );

    await page.goto(`${plantPath}/outages/`);
    await page
        .locator('button[data-opens="receipt"][data-outage="91"]')
        .click();

    const sheet = page.locator('dialog[data-outage-receipt-sheet="91"]');
    await expect(sheet).toBeVisible();
    await expect(
        sheet.locator('[data-ack-status="acknowledged"]'),
    ).toContainText("E. Demir");
    // Genuine zero impact renders 0,00 MWh (never —).
    await expect(sheet.locator("[data-impact-snapshot]")).toHaveText(
        "0,00 MWh",
    );
    // Support visit is not a personal member -> no Gördüm button.
    await expect(
        sheet.getByRole("button", { name: "Gördüm", exact: true }),
    ).toHaveCount(0);
});

test("Cmd+K quick switcher keeps selection stable when sites load late, scrolls active option into view, styles /app/account/, and passes axe while open", async ({
    page,
}) => {
    const getCsp = await watchCspViolations(page);
    await setupWorkspace(page, {
        language: "tr",
        viewport: { width: 390, height: 844 },
    });

    // Delay sites response on inbox screen to verify ID-pinned selection does not jump.
    let releaseSites!: () => void;
    const sitesGate = new Promise<void>((resolve) => {
        releaseSites = resolve;
    });
    await page.route("**/api/tenants/1/sites/", async (route) => {
        await sitesGate;
        await route.fulfill({
            json: paged(
                Array.from({ length: 12 }, (_, idx) => ({
                    ...region,
                    id: 100 + idx,
                    name: `Santral ${idx + 1}`,
                    plant: {
                        ...plant,
                        id: 200 + idx,
                        name:
                            idx === 1
                                ? "Konya Bozkır GES"
                                : `Güneş Santral ${idx + 1}`,
                        market_code: {
                            code:
                                idx === 1
                                    ? "40W000009998887K"
                                    : `40W0000000000${idx}Q`,
                            registered_name: `SANTRAL ${idx + 1}`,
                        },
                    },
                })),
            ),
        });
    });

    await page.goto("/app/w/1/inbox/");
    await expect(
        page.getByRole("heading", { level: 1, name: "Değişiklik talepleri" }),
    ).toBeVisible();
    await expect(page.locator(".pyra-cmd-trigger")).toBeVisible();
    await page.keyboard.press("Control+k");
    const switcher = page.locator("dialog[data-quick-switcher]");
    await expect(switcher).toBeVisible();

    // Select "Değişiklik talepleri" (page-inbox) before sites finish loading.
    const inboxOption = switcher.getByRole("option", {
        name: "Değişiklik talepleri",
    });
    await expect(inboxOption).toBeVisible();
    await page.keyboard.press("ArrowDown");
    await expect(inboxOption).toHaveAttribute("aria-selected", "true");

    // Sites arrive -> selection MUST remain on "Değişiklik talepleri", NOT jump to a plant!
    releaseSites();
    await expect(
        switcher.getByRole("option", { name: /Konya Bozkır GES/ }),
    ).toBeVisible();
    await expect(inboxOption).toHaveAttribute("aria-selected", "true");

    // Options have tabIndex=-1 and End/ArrowUp/Home keys navigate and scroll inside listbox viewport.
    const options = switcher.getByRole("option");
    expect(await options.first().getAttribute("tabindex")).toBe("-1");
    await page.keyboard.press("End");
    const lastOption = options.last();
    await expect(lastOption).toHaveAttribute("aria-selected", "true");
    const visibleInListbox = await switcher.locator(".pyra-cmd-list").evaluate(
        (list, lastId) => {
            const opt = document.getElementById(lastId!);
            if (!opt) return false;
            const lr = list.getBoundingClientRect();
            const or = opt.getBoundingClientRect();
            return or.top >= lr.top - 1 && or.bottom <= lr.bottom + 1;
        },
        await lastOption.getAttribute("id"),
    );
    expect(visibleInListbox).toBe(true);
    await page.keyboard.press("ArrowUp");
    await expect(options.nth((await options.count()) - 2)).toHaveAttribute(
        "aria-selected",
        "true",
    );
    await page.keyboard.press("Home");
    await expect(options.first()).toHaveAttribute("aria-selected", "true");

    // Run axe WHILE dialog is open!
    expect(await accessibilityViolations(page)).toEqual([]);

    // Non-matching query renders empty state cleanly, then Turkish folding & EIC search navigates with Enter.
    const input = switcher.getByRole("combobox");
    await input.fill("eslesmeyen-santral");
    await expect(switcher.locator(".pyra-cmd-empty")).toBeVisible();
    await input.fill("bozkir");
    await expect(options).toHaveCount(1);
    await expect(options.first()).toContainText("40W000009998887K");
    await page.keyboard.press("Enter");
    await expect(switcher).toBeHidden();
    await expect(page).toHaveURL(/\/app\/w\/1\/plants\/101\/forecast\//);

    // Verify /app/account/ loads Quick Switcher styles, trigger button opens & closes cleanly, and pointer select navigates.
    await page.goto("/app/account/");
    await expect(
        page.getByRole("heading", { level: 1, name: "Hesap" }),
    ).toBeVisible();
    const triggerBtn = page.locator(".pyra-cmd-trigger");
    await triggerBtn.click();
    await expect(switcher).toBeVisible();
    const optDisplay = await switcher
        .getByRole("option")
        .first()
        .evaluate((el) => getComputedStyle(el).display);
    expect(optDisplay).toBe("flex");
    await switcher.getByRole("button", { name: "Kapat" }).click();
    await expect(switcher).toBeHidden();
    await expect(triggerBtn).toBeFocused();
    await triggerBtn.click();
    await expect(switcher).toBeVisible();
    const workspaceOption = switcher.getByRole("option", {
        name: /Anadolu Portföy/,
    });
    await workspaceOption.hover();
    await workspaceOption.click();
    await expect(switcher).toBeHidden();
    await expect(page).toHaveURL(/\/app\/w\/2\//);
    expect(await getCsp()).toEqual([]);
});

test("reduced motion disables skeleton shimmer and dialog motion", async ({
    page,
}) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await setupWorkspace(page, { language: "tr" });

    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
        release = resolve;
    });
    await page.route("**/api/**/forecast/market-clock/**", async (route) => {
        await gate;
        await route.fulfill({ json: sampleMarketClock() });
    });

    await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
    await page.locator("[data-market-clock-toggle]").click();
    const skeletonBar = page.locator(
        '[data-skeleton="clock-delta"] span >> nth=0',
    );
    await expect(skeletonBar).toBeVisible();
    expect(
        await skeletonBar.evaluate(
            (el) => getComputedStyle(el, "::after").animationName,
        ),
    ).toBe("none");

    release();
    await expect(page.locator('[data-market-clock="ready"]')).toBeVisible();

    // Also verify reduced-motion disables dialog and backdrop transitions and transform.
    await page.keyboard.press("Control+k");
    const switcher = page.locator("dialog[data-quick-switcher]");
    await expect(switcher).toBeVisible();
    const motion = await switcher.evaluate((el) => {
        const s = getComputedStyle(el);
        const backdrop = getComputedStyle(el, "::backdrop");
        return {
            duration: s.transitionDuration,
            transform: s.transform,
            backdropDuration: backdrop.transitionDuration,
        };
    });
    expect(motion.duration).toBe("0s");
    expect(motion.transform).toBe("none");
    expect(motion.backdropDuration).toBe("0s");
});

test("MarketClockDelta toggle sits above the forecast panel on today/tomorrow with zero collapsed fetches, and stays below on past days", async ({
    page,
}) => {
    await setupWorkspace(page, {
        language: "tr",
        viewport: { width: 390, height: 844 },
    });

    let marketClockFetches = 0;
    await page.route("**/api/**/forecast/market-clock/**", (route) => {
        marketClockFetches += 1;
        return route.fulfill({ json: sampleMarketClock() });
    });

    await page.goto(`${plantPath}/forecast/?date=${TARGET_DAY}`);
    const toggle = page.locator("[data-market-clock-toggle]");
    const forecastPanel = page.locator("section.panel").first();
    await expect(toggle).toBeVisible();
    await expect(forecastPanel).toBeVisible();

    // Collapsed by default: zero market-clock network fetches and no dangling aria-controls.
    expect(marketClockFetches).toBe(0);
    await expect(toggle).toHaveAttribute("aria-expanded", "false");
    await expect(toggle).not.toHaveAttribute("aria-controls");

    // Toggle sits above the forecast panel (discoverable without scrolling past rows).
    const positions = await Promise.all([
        toggle.boundingBox(),
        forecastPanel.boundingBox(),
    ]);
    expect(positions[0]!.y + positions[0]!.height).toBeLessThanOrEqual(
        positions[1]!.y + 1,
    );

    // Clicking fetches once, sets aria-controls to a live panel id, and opens the panel.
    await toggle.click();
    await expect(page.locator('[data-market-clock="ready"]')).toBeVisible();
    const controlsId = await toggle.getAttribute("aria-controls");
    expect(controlsId).toBeTruthy();
    await expect(page.locator(`[id="${controlsId}"]`)).toBeVisible();
    expect(marketClockFetches).toBe(1);

    // On a past day, the past-day comparison link takes the top slot and market-clock toggle sits below the forecast panel.
    await page.getByRole("button", { name: "Dün", exact: true }).click();
    const comparisonLink = page.getByRole("link", {
        name: "Karşılaştırmada aç",
        exact: true,
    });
    await expect(comparisonLink).toBeVisible();
    const pastPositions = await Promise.all([
        toggle.boundingBox(),
        page.locator("section.panel").first().boundingBox(),
    ]);
    expect(pastPositions[0]!.y).toBeGreaterThanOrEqual(
        pastPositions[1]!.y + pastPositions[1]!.height - 1,
    );
});

test("Ctrl+K indexes Comparison and eligible Error cost for active plant while respecting #539 rules and excluding Reminders/Sales", async ({
    page,
}) => {
    await setupWorkspace(page, {
        language: "tr",
        viewport: { width: 1280, height: 844 },
    });

    const trLicensed = {
        ...region,
        id: 11,
        name: "Antalya GES",
        timezone: "Europe/Istanbul",
        status: "approved" as const,
        plant: {
            ...plant,
            id: 21,
            name: "Antalya Güneş 1",
            regime: {
                revision: 1,
                rows: [
                    {
                        entry: 1,
                        first_day: "2025-01-01",
                        state: "current" as const,
                        licence_kind: "licensed" as const,
                        seller: "self" as const,
                        feeds_consumer_at_connection_point: false,
                        field_sources: {},
                    },
                ],
            },
        },
    };
    const trUnlicensed = {
        ...region,
        id: 12,
        name: "Konya Lisanssız GES",
        timezone: "Europe/Istanbul",
        status: "approved" as const,
        plant: {
            ...plant,
            id: 22,
            name: "Konya Lisanssız GES",
            regime: {
                revision: 1,
                rows: [
                    {
                        entry: 1,
                        first_day: "2025-01-01",
                        state: "current" as const,
                        licence_kind: "unlicensed" as const,
                        seller: "incumbent_supplier" as const,
                        feeds_consumer_at_connection_point: true,
                        field_sources: {},
                    },
                ],
            },
        },
    };
    const trStorage = {
        ...region,
        id: 13,
        name: "İzmir Depolamalı GES",
        timezone: "Europe/Istanbul",
        status: "approved" as const,
        plant: {
            ...plant,
            id: 23,
            name: "İzmir Depolamalı GES",
            capacity: {
                ...plant.capacity,
                rows: [
                    {
                        ...plant.capacity.rows[0]!,
                        storage: { present: true },
                    },
                ],
            },
        },
    };
    const deLicensed = {
        ...region,
        id: 14,
        name: "Bavaria Solar",
        timezone: "Europe/Berlin",
        status: "approved" as const,
        plant: {
            ...plant,
            id: 24,
            name: "Bavaria Solar",
        },
    };
    const pendingNew = {
        ...region,
        id: 15,
        name: "Onay Bekleyen GES",
        timezone: "Europe/Istanbul",
        status: "pending" as const,
        plant: {
            ...plant,
            id: 25,
            name: "Onay Bekleyen GES",
            current_configuration: null,
        },
    };

    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                trLicensed,
                trUnlicensed,
                trStorage,
                deLicensed,
                pendingNew,
            ]),
        }),
    );
    await page.route("**/api/**/error-cost/**", (route) =>
        route.fulfill({
            status: 200,
            json: {
                tenant_id: 1,
                workspace_name: "Güneş Enerji",
                region_id: 11,
                plant_id: 21,
                timezone: "Europe/Istanbul",
                month: "2027-01",
                start_date: "2027-01-01",
                end_date: "2027-01-05",
                month_end: "2027-01-31",
                is_partial_month: true,
                evaluated_at: NOW_ISO,
                display_units: defaultDisplayUnits,
                quarter_hour_unsupported: false,
                rates_missing_all: true,
                plan_mode: "none",
                production_basis: "none",
                compared_hours: 0,
                outage_hours: 0,
                no_forecast_hours: 0,
                not_calculated_hours: 0,
                not_calculated_by_reason: {},
                compared_plan: null,
                compared_forecast: null,
                compared_difference: null,
                no_forecast_plan: null,
                market_rules: null,
                days: [],
            },
        }),
    );

    const openSwitcher = async () => {
        await expect(page.locator(".pyra-cmd-trigger")).toBeVisible();
        await page.keyboard.press("Control+k");
        const switcher = page.locator("dialog[data-quick-switcher]");
        await expect(switcher).toBeVisible();
        return switcher;
    };

    // 1) Approved TR licensed non-storage plant -> both Comparison and Error cost indexed; no Reminders/Sales.
    await page.goto("/app/w/1/plants/11/forecast/");
    await expect(
        page.getByRole("heading", { level: 1, name: "Antalya Güneş 1" }),
    ).toBeVisible();
    let switcher = await openSwitcher();
    await expect(
        switcher.getByRole("option", { name: "Karşılaştırma", exact: true }),
    ).toBeVisible();
    await expect(
        switcher.getByRole("option", { name: "Hata maliyeti", exact: true }),
    ).toBeVisible();
    await expect(
        switcher.getByRole("option", { name: "Tahmin e-postası" }),
    ).toHaveCount(0);
    await expect(
        switcher.getByRole("option", { name: "Lisans ve satış" }),
    ).toHaveCount(0);

    // Selecting Karşılaştırma via diacritic-free query navigates straight to ?view=comparison.
    await switcher.getByRole("combobox").fill("karsilastirma");
    await expect(switcher.getByRole("option")).toHaveCount(1);
    await page.keyboard.press("Enter");
    await expect(page).toHaveURL(
        /\/app\/w\/1\/plants\/11\/production\/\?view=comparison$/,
    );

    // Selecting Hata maliyeti navigates straight to ?view=error-cost.
    switcher = await openSwitcher();
    await switcher.getByRole("combobox").fill("hata maliyeti");
    await expect(switcher.getByRole("option")).toHaveCount(1);
    await page.keyboard.press("Enter");
    await expect(page).toHaveURL(
        /\/app\/w\/1\/plants\/11\/production\/\?view=error-cost$/,
    );

    // 2) Unlicensed TR plant -> Comparison indexed, Error cost EXCLUDED (#539).
    await page.goto("/app/w/1/plants/12/forecast/");
    await expect(
        page.getByRole("heading", { level: 1, name: "Konya Lisanssız GES" }),
    ).toBeVisible();
    switcher = await openSwitcher();
    await expect(
        switcher.getByRole("option", { name: "Karşılaştırma", exact: true }),
    ).toBeVisible();
    await expect(
        switcher.getByRole("option", { name: "Hata maliyeti", exact: true }),
    ).toHaveCount(0);
    await page.keyboard.press("Escape");

    // 3) Storage TR plant -> Comparison indexed, Error cost EXCLUDED (#539).
    await page.goto("/app/w/1/plants/13/forecast/");
    await expect(
        page.getByRole("heading", { level: 1, name: "İzmir Depolamalı GES" }),
    ).toBeVisible();
    switcher = await openSwitcher();
    await expect(
        switcher.getByRole("option", { name: "Karşılaştırma", exact: true }),
    ).toBeVisible();
    await expect(
        switcher.getByRole("option", { name: "Hata maliyeti", exact: true }),
    ).toHaveCount(0);
    await page.keyboard.press("Escape");

    // 4) Non-TR licensed plant -> Comparison indexed, Error cost EXCLUDED (#539).
    await page.goto("/app/w/1/plants/14/forecast/");
    await expect(
        page.getByRole("heading", { level: 1, name: "Bavaria Solar" }),
    ).toBeVisible();
    switcher = await openSwitcher();
    await expect(
        switcher.getByRole("option", { name: "Karşılaştırma", exact: true }),
    ).toBeVisible();
    await expect(
        switcher.getByRole("option", { name: "Hata maliyeti", exact: true }),
    ).toHaveCount(0);
    await page.keyboard.press("Escape");

    // 5) Pending never-approved plant -> neither Comparison nor Error cost indexed.
    await page.goto("/app/w/1/plants/15/forecast/");
    await expect(
        page.getByRole("heading", { level: 1, name: "Onay Bekleyen GES" }),
    ).toBeVisible();
    switcher = await openSwitcher();
    await expect(
        switcher.getByRole("option", { name: "Karşılaştırma", exact: true }),
    ).toHaveCount(0);
    await expect(
        switcher.getByRole("option", { name: "Hata maliyeti", exact: true }),
    ).toHaveCount(0);
    await page.keyboard.press("Escape");
});

test("Ctrl+K merges active plant latest revision after regime save even when /sites/ refresh fails", async ({
    page,
}) => {
    await setupWorkspace(page, {
        language: "tr",
        viewport: { width: 1280, height: 844 },
    });

    const baseRegimeRow = {
        entry: 1,
        first_day: "2025-01-01",
        state: "current" as const,
        licence_power_mwe: null,
        connection_power_mw: null,
        seller_other: null,
        scheme: null,
        scheme_ends_on: null,
        purchase_start: null,
        grid_level: null,
        field_sources: {},
        warnings: [] as const,
    };

    const trLicensed = {
        ...region,
        id: 11,
        name: "Antalya GES",
        timezone: "Europe/Istanbul",
        status: "approved" as const,
        plant: {
            ...plant,
            id: 21,
            name: "Antalya Güneş 1",
            regime: {
                revision: 1,
                rows: [
                    {
                        ...baseRegimeRow,
                        licence_kind: "licensed" as const,
                        seller: "self" as const,
                        feeds_consumer_at_connection_point: false,
                    },
                ],
            },
        },
    };

    let failSitesRefresh = false;
    await page.route("**/api/tenants/1/sites/", (route) => {
        if (failSitesRefresh) {
            return route.fulfill({
                status: 500,
                json: errorBody("server_error", "Liste yenilenemedi."),
            });
        }
        return route.fulfill({ json: paged([trLicensed]) });
    });
    await page.route("**/plants/21/regime/", (route) =>
        route.fulfill({
            json: {
                ...trLicensed.plant,
                regime: {
                    revision: 2,
                    rows: [
                        {
                            ...baseRegimeRow,
                            licence_kind: "unlicensed",
                            seller: "incumbent_supplier",
                            feeds_consumer_at_connection_point: true,
                        },
                    ],
                },
            },
        }),
    );

    const openSwitcher = async () => {
        await expect(page.locator(".pyra-cmd-trigger")).toBeVisible();
        await page.keyboard.press("Control+k");
        const switcher = page.locator("dialog[data-quick-switcher]");
        await expect(switcher).toBeVisible();
        return switcher;
    };

    await page.goto("/app/w/1/plants/11/settings/?view=sales");
    await expect(
        page.getByRole("heading", { level: 1, name: "Antalya Güneş 1" }),
    ).toBeVisible();
    let switcher = await openSwitcher();
    await expect(
        switcher.getByRole("option", { name: "Hata maliyeti", exact: true }),
    ).toBeVisible();
    await page.keyboard.press("Escape");

    failSitesRefresh = true;
    await page
        .getByRole("button", { name: "Bu kaydı düzelt", exact: true })
        .click();
    await page.getByRole("radio", { name: "Lisanssız", exact: true }).check();
    await page
        .getByRole("button", {
            name: "Lisans ve satış bilgilerini kaydet",
            exact: true,
        })
        .click();
    await expect(page.locator(".notice.error[role='alert']")).toContainText(
        "Liste yenilenemedi.",
    );

    switcher = await openSwitcher();
    await expect(
        switcher.getByRole("option", { name: "Karşılaştırma", exact: true }),
    ).toBeVisible();
    await expect(
        switcher.getByRole("option", { name: "Hata maliyeti", exact: true }),
    ).toHaveCount(0);
    await page.keyboard.press("Escape");
});

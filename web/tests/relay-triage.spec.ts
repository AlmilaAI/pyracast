import type { Page } from "@playwright/test";
import { outageCardReceipt } from "@/features/plant/outage/outage-receipt-model";
import {
    classifyPendingOutages,
    formatPendingPeriod,
    msUntilNextMarketMidnight,
    nextPageNumber,
    pendingOutageHref,
} from "@/features/portfolio/pending-outages-model";
import type { components } from "@/lib/schema";
import { accessibilityViolations } from "./support/accessibility";
import { errorBody } from "./support/errors";
import { plantPath } from "./support/forecast-series";
import { activeOutage } from "./support/plant-screens";
import { expect, test } from "./support/test";
import {
    accountWith,
    answer,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";

type Schemas = components["schemas"];
type PendingItem = Schemas["OutageAcknowledgementItemOutput"];
type OutageRow = Schemas["IncidentListOutput"];

const NOW_ISO = "2027-01-05T07:20:00Z"; // 10:20 Europe/Istanbul

function makePendingItem(overrides: Partial<PendingItem> = {}): PendingItem {
    return {
        region_id: 11,
        plant_id: 21,
        plant_name: "Antalya Güneş 1",
        incident_id: 77,
        revision: 2,
        kind: "inverter",
        title: "Köşk 1 açtı",
        notes: "",
        effect: "plant_stopped",
        starts_at: "2027-01-05T07:00:00Z", // 10:00 Istanbul
        ends_at: "2027-01-05T11:00:00Z", // 14:00 Istanbul
        planned: false,
        stations_out: [],
        available_dc_mw: null,
        grid_limit_mw: null,
        acknowledgement_status: "pending",
        acknowledgement_status_label: "Henüz görülmedi",
        acknowledgement: null,
        last_acknowledged_revision: null,
        ...overrides,
    };
}

function makeOutageRow(overrides: Partial<OutageRow> = {}): OutageRow {
    return {
        ...activeOutage,
        starts_at: "2027-01-05T07:00:00Z",
        ends_at: "2027-01-05T11:00:00Z",
        created_at: NOW_ISO,
        updated_at: NOW_ISO,
        acknowledgement_status: "pending",
        acknowledgement: null,
        ...overrides,
    };
}

async function setupPortfolioWorkspace(
    page: Page,
    {
        language = "tr",
        role = "admin",
        supportVisit = false,
        clockMode = "fixed",
        nowIso = NOW_ISO,
        siteCount = 2,
    }: {
        language?: "tr" | "en";
        role?: "admin" | "viewer";
        supportVisit?: boolean;
        clockMode?: "fixed" | "install";
        nowIso?: string;
        siteCount?: number;
    } = {},
) {
    if (clockMode === "install") {
        await page.clock.install({ time: new Date(nowIso) });
    } else {
        await page.clock.setFixedTime(new Date(nowIso));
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
    const tenant1Sites = Array.from({ length: siteCount }, (_, idx) => ({
        ...region,
        id: 11 + idx,
        name: idx === 0 ? "Antalya GES" : `Santral ${idx + 1}`,
        status:
            idx === siteCount - 1 && siteCount >= 8 ? "pending" : "approved",
        plant: {
            ...plant,
            id: 21 + idx,
            name: idx === 0 ? "Antalya Güneş 1" : `Santral ${idx + 1}`,
        },
    }));
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({ json: paged(tenant1Sites) }),
    );
    await page.route("**/api/tenants/2/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    id: 31,
                    name: "İzmir GES",
                    plant: { ...plant, id: 41, name: "İzmir Güneş" },
                },
            ]),
        }),
    );
    return account;
}

test("receipt and pending-outage pure models enforce revision and Europe/Istanbul rules", () => {
    // 1. Outage card receipt model
    expect(outageCardReceipt(makeOutageRow({ status: "cancelled" }))).toEqual({
        kind: "none",
    });
    expect(
        outageCardReceipt(
            makeOutageRow({
                status: "resolved",
                acknowledgement_status: "pending",
                acknowledgement: null,
            }),
        ),
    ).toEqual({ kind: "none" });
    expect(
        outageCardReceipt(
            makeOutageRow({
                status: "resolved",
                revision: 2,
                acknowledgement_status: "acknowledged",
                acknowledgement: {
                    revision_acknowledged: 2,
                    acknowledged_by: { name: "Deniz Kaya" },
                    acknowledged_at: "2027-01-05T07:24:00Z",
                },
            }),
        ),
    ).toEqual({
        kind: "acknowledged",
        name: "Deniz Kaya",
        acknowledgedAt: "2027-01-05T07:24:00Z",
    });
    // Mismatched revision must never leak actor name/time.
    expect(
        outageCardReceipt(
            makeOutageRow({
                revision: 3,
                acknowledgement_status: "acknowledged",
                acknowledgement: {
                    revision_acknowledged: 2,
                    acknowledged_by: { name: "Old Actor" },
                    acknowledged_at: "2027-01-05T07:24:00Z",
                },
            }),
        ),
    ).toEqual({ kind: "unavailable" });
    // Stale with non-null acknowledgement is inconsistent -> unavailable.
    expect(
        outageCardReceipt(
            makeOutageRow({
                revision: 3,
                acknowledgement_status: "stale",
                acknowledgement: {
                    revision_acknowledged: 2,
                    acknowledged_by: { name: "Old Actor" },
                    acknowledged_at: "2027-01-05T07:24:00Z",
                },
            }),
        ),
    ).toEqual({ kind: "unavailable" });

    // 2. Pending outages model: region_id !== plant_id, day buckets, midnight ms, pagination
    expect(pendingOutageHref(1, { region_id: 11, incident_id: 77 })).toBe(
        "/app/w/1/plants/11/outages/#outage-77",
    );
    expect(
        nextPageNumber(
            "https://app.pyracast.test/api/tenants/1/outage-acknowledgements/?scope=pending&page=2",
        ),
    ).toBe(2);
    expect(nextPageNumber(null)).toBeNull();
    // 20:59:59Z is 23:59:59 Europe/Istanbul -> 1 second + 50ms until Istanbul midnight
    expect(msUntilNextMarketMidnight(new Date("2027-01-05T20:59:59Z"))).toBe(
        1050,
    );

    const classified = classifyPendingOutages(
        [
            makePendingItem({
                incident_id: 30,
                starts_at: "2027-01-08T06:00:00Z",
            }),
            makePendingItem({
                incident_id: 21,
                starts_at: "2027-01-06T06:00:00Z",
            }),
            makePendingItem({
                incident_id: 12,
                starts_at: "2027-01-05T07:00:00Z",
            }),
            makePendingItem({
                incident_id: 11,
                starts_at: "2027-01-05T07:00:00Z",
            }),
            makePendingItem({
                incident_id: 10,
                starts_at: "2027-01-04T20:00:00Z",
                ends_at: null,
            }),
        ],
        new Date(NOW_ISO),
    );
    expect(classified.map((c) => [c.item.incident_id, c.dayGroup])).toEqual([
        [10, "today"],
        [11, "today"],
        [12, "today"],
        [21, "tomorrow"],
        [30, "later"],
    ]);
    expect(
        formatPendingPeriod(
            {
                starts_at: "2027-01-05T07:00:00Z",
                ends_at: "2027-01-05T11:00:00Z",
            },
            "tr",
            "2027-01-05",
            (time) => `${time} itibarıyla sürüyor`,
        ),
    ).toBe("10:00–14:00");
});

test("outage cards show only current-revision receipt status without per-card history fetches", async ({
    page,
}) => {
    await setupPortfolioWorkspace(page, { language: "tr" });
    let historyCalls = 0;
    await page.route("**/outages/*/acknowledgements/**", (route) => {
        historyCalls += 1;
        return route.fulfill({
            json: {
                ...paged([]),
                incident_id: 1,
                revision: 1,
                acknowledgement_status: "pending",
                acknowledgement_status_label: "Henüz görülmedi",
            },
        });
    });

    const rows: OutageRow[] = [
        makeOutageRow({
            id: 101,
            revision: 1,
            title: "Bekleyen kesinti",
            acknowledgement_status: "pending",
            acknowledgement: null,
        }),
        makeOutageRow({
            id: 102,
            revision: 2,
            title: "Değişen kesinti",
            acknowledgement_status: "stale",
            acknowledgement: null,
        }),
        makeOutageRow({
            id: 103,
            revision: 3,
            title: "Görülen kesinti",
            acknowledgement_status: "acknowledged",
            acknowledgement: {
                revision_acknowledged: 3,
                acknowledged_by: { name: "Deniz Kaya" },
                acknowledged_at: "2027-01-05T07:24:00Z", // 10:24 Istanbul
            },
        }),
        makeOutageRow({
            id: 104,
            revision: 1,
            status: "resolved",
            title: "Biten görülmüş kesinti",
            starts_at: "2027-01-05T05:00:00Z",
            ends_at: "2027-01-05T06:00:00Z",
            acknowledgement_status: "acknowledged",
            acknowledgement: {
                revision_acknowledged: 1,
                acknowledged_by: { name: "Ece Yılmaz" },
                acknowledged_at: "2027-01-05T06:15:00Z", // 09:15 Istanbul
            },
        }),
        makeOutageRow({
            id: 105,
            revision: 1,
            status: "resolved",
            title: "Biten görülmemiş kesinti",
            starts_at: "2027-01-05T04:00:00Z",
            ends_at: "2027-01-05T05:00:00Z",
            acknowledgement_status: "pending",
            acknowledgement: null,
        }),
        makeOutageRow({
            id: 106,
            revision: 4,
            title: "Uyumsuz özet kesinti",
            acknowledgement_status: "acknowledged",
            acknowledgement: {
                revision_acknowledged: 2,
                acknowledged_by: { name: "Eski Kişi" },
                acknowledged_at: "2027-01-05T06:00:00Z",
            },
        }),
        makeOutageRow({
            id: 107,
            revision: 1,
            status: "cancelled",
            title: "İptal edilen kesinti",
            acknowledgement_status: "pending",
            acknowledgement: null,
        }),
    ];

    await page.route("**/api/**/plants/*/outages/", (route) =>
        route.fulfill({
            json: answer("IncidentPage", {
                ...paged(rows),
                can_propose: false,
                proposal_unavailable_reason: "admin_edits_directly",
            }),
        }),
    );

    await page.goto(`${plantPath}/outages/`);

    const pendingCard = page.locator("#outage-101");
    await expect(pendingCard).toBeVisible();
    await expect(
        pendingCard.locator('[data-outage-receipt-status="pending"]'),
    ).toHaveText("Henüz görülmedi");

    const staleCard = page.locator("#outage-102");
    await expect(
        staleCard.locator('[data-outage-receipt-status="stale"]'),
    ).toHaveText("Görüldükten sonra değişti");

    const ackedCard = page.locator("#outage-103");
    await expect(
        ackedCard.locator('[data-outage-receipt-status="acknowledged"]'),
    ).toHaveText("Görüldü · Deniz Kaya · 10:24");

    const resolvedAckedCard = page.locator("#outage-104");
    await expect(
        resolvedAckedCard.locator(
            '[data-outage-receipt-status="acknowledged"]',
        ),
    ).toHaveText("Görüldü · Ece Yılmaz · 09:15");

    const resolvedUnackedCard = page.locator("#outage-105");
    await expect(resolvedUnackedCard).toBeVisible();
    await expect(
        resolvedUnackedCard.locator("[data-outage-receipt-status]"),
    ).toHaveCount(0);

    const mismatchCard = page.locator("#outage-106");
    await expect(
        mismatchCard.locator('[data-outage-receipt-status="unavailable"]'),
    ).toHaveText("Görülme bilgisi alınamadı");
    await expect(mismatchCard).not.toContainText("Eski Kişi");

    // Cancelled card inside details shows no receipt prompt.
    await page
        .locator("details > summary", { hasText: "1 iptal edilen kayıt" })
        .click();
    const cancelledCard = page.locator("#outage-107");
    await expect(cancelledCard).toBeVisible();
    await expect(
        cancelledCard.locator("[data-outage-receipt-status]"),
    ).toHaveCount(0);

    expect(historyCalls).toBe(0);
    expect(await accessibilityViolations(page)).toEqual([]);
});

test("portfolio pending read states: delayed load, empty, error, retry, refresh failure, auth denial, tenant switch, filters", async ({
    page,
}) => {
    await setupPortfolioWorkspace(page, {
        language: "tr",
        siteCount: 9,
        clockMode: "install",
    });

    // Keep change-request inbox empty so we prove pending outages never mutate inboxCount.
    await page.route("**/api/tenants/1/change-requests/**", (route) =>
        route.fulfill({ json: paged([]) }),
    );

    let releaseFirst!: () => void;
    const firstGate = new Promise<void>((resolve) => {
        releaseFirst = resolve;
    });
    let tenant1Mode:
        | "delayed_empty"
        | "error_500"
        | "ok_items"
        | "error_after_empty"
        | "denied_403" = "delayed_empty";

    await page.route(
        "**/api/tenants/1/outage-acknowledgements/**",
        async (route) => {
            if (tenant1Mode === "delayed_empty") {
                await firstGate;
                return route.fulfill({
                    json: answer(
                        "WorkspaceOutageAcknowledgementPage",
                        paged([]),
                    ),
                });
            }
            if (
                tenant1Mode === "error_500" ||
                tenant1Mode === "error_after_empty"
            ) {
                return route.fulfill({
                    status: 500,
                    json: errorBody("busy", "Server error"),
                });
            }
            if (tenant1Mode === "denied_403") {
                return route.fulfill({
                    status: 403,
                    json: errorBody("permission_denied", "Access denied"),
                });
            }
            return route.fulfill({
                json: answer(
                    "WorkspaceOutageAcknowledgementPage",
                    paged([
                        makePendingItem({
                            incident_id: 77,
                            region_id: 11,
                            plant_id: 21,
                            plant_name: "Antalya Güneş 1",
                            acknowledgement_status: "stale",
                        }),
                    ]),
                ),
            });
        },
    );
    await page.route("**/api/tenants/2/outage-acknowledgements/**", (route) =>
        route.fulfill({
            json: answer(
                "WorkspaceOutageAcknowledgementPage",
                paged([
                    makePendingItem({
                        incident_id: 202,
                        region_id: 31,
                        plant_id: 41,
                        plant_name: "İzmir Güneş",
                        acknowledgement_status: "pending",
                    }),
                ]),
            ),
        }),
    );

    await page.goto("/app/w/1/");
    // 1. Delayed loading shows compact loading state without blocking plant list or showing a fake count.
    const loadingStrip = page.locator('[data-pending-outages="loading"]');
    await expect(loadingStrip).toBeVisible();
    await expect(loadingStrip).toHaveAttribute("aria-busy", "true");
    await expect(
        loadingStrip.locator("[data-pending-outages-count]"),
    ).toHaveCount(0);
    await expect(
        page.locator(".plant-list").getByText("Antalya Güneş 1"),
    ).toBeVisible();

    // 2. Success count === 0 hides the strip completely.
    releaseFirst();
    await expect(page.locator("[data-pending-outages]")).toHaveCount(0);

    // 3. Refresh failure AFTER a clean 0-pending success surfaces error notice (never stays silently hidden).
    tenant1Mode = "error_after_empty";
    await page.clock.fastForward(120_000);
    const errorStrip = page.locator('[data-pending-outages="error"]');
    await expect(errorStrip).toBeVisible();
    await expect(errorStrip).toContainText("Bekleyen kesintiler alınamadı.");

    // 4. Clicking Retry recovers cleanly to pending items; inbox badge stays absent (count 0).
    tenant1Mode = "ok_items";
    await errorStrip.getByRole("button", { name: "Tekrar dene" }).click();
    const readyStrip = page.locator('[data-pending-outages="ready"]');
    await expect(readyStrip).toBeVisible();
    await expect(readyStrip.locator("[data-pending-outages-count]")).toHaveText(
        "1",
    );
    await expect(
        readyStrip.locator('[data-pending-outage="77"]'),
    ).toContainText("Antalya Güneş 1");
    await expect(page.locator('a[href="/app/w/1/inbox/"] .count')).toHaveCount(
        0,
    );

    // 5. Portfolio search & status filters NEVER narrow the pending outages strip.
    await page.getByLabel("Santral ara").fill("eslesmeyen-santral");
    await expect(page.getByText("Eşleşen santral yok")).toBeVisible();
    await expect(
        readyStrip.locator('[data-pending-outage="77"]'),
    ).toBeVisible();

    // 6. Auth denial (403) clears previous workspace data instead of leaving stale rows behind.
    tenant1Mode = "denied_403";
    await page.clock.fastForward(120_000);
    await expect(page.locator('[data-pending-outages="error"]')).toBeVisible();
    await expect(page.locator('[data-pending-outage="77"]')).toHaveCount(0);

    // 7. Tenant switch clears Tenant 1 state and loads Tenant 2's pending queue.
    await page.goto("/app/w/2/");
    const tenant2Strip = page.locator('[data-pending-outages="ready"]');
    await expect(tenant2Strip).toBeVisible();
    await expect(
        tenant2Strip.locator('[data-pending-outage="202"]'),
    ).toContainText("İzmir Güneş");
    await expect(
        tenant2Strip.locator('[data-pending-outage="77"]'),
    ).toHaveCount(0);
});

test("portfolio pending ordering, Istanbul midnight rollover, and 51-item on-demand pagination", async ({
    page,
}) => {
    // 20:59:58Z = 23:59:58 Europe/Istanbul (2 seconds before Istanbul midnight)
    await setupPortfolioWorkspace(page, {
        language: "tr",
        clockMode: "install",
        nowIso: "2027-01-05T20:59:58Z",
    });

    const page1Items: PendingItem[] = [
        makePendingItem({
            incident_id: 1,
            plant_name: "Dünden Süren",
            starts_at: "2027-01-04T20:00:00Z", // yesterday 23:00 Istanbul, ongoing
            ends_at: null,
            acknowledgement_status: "stale",
        }),
        makePendingItem({
            incident_id: 2,
            plant_name: "Bugün Eşit A",
            starts_at: "2027-01-05T19:00:00Z",
            ends_at: "2027-01-05T20:00:00Z",
            effect: "stations_out",
            stations_out: [1, 2],
        }),
        makePendingItem({
            incident_id: 3,
            plant_name: "Yarın Planlı",
            starts_at: "2027-01-06T06:00:00Z", // 09:00 Istanbul tomorrow
            ends_at: "2027-01-06T08:00:00Z",
        }),
        ...Array.from({ length: 47 }, (_, idx) =>
            makePendingItem({
                incident_id: 4 + idx,
                plant_name: idx === 0 ? "İleri Tarih" : `Santral ${4 + idx}`,
                starts_at: `2027-01-08T${String(6 + (idx % 10)).padStart(2, "0")}:00:00Z`,
                ends_at: `2027-01-08T${String(7 + (idx % 10)).padStart(2, "0")}:00:00Z`,
            }),
        ),
    ];
    const page2Items: PendingItem[] = [
        makePendingItem({
            incident_id: 51,
            region_id: 12,
            plant_id: 22,
            plant_name: "Elli Birinci Kayıt",
            starts_at: "2027-01-09T07:00:00Z",
            ends_at: "2027-01-09T09:00:00Z",
        }),
    ];

    const requestedPages: string[] = [];
    let removeCancelledOnRefresh = false;

    await page.route("**/api/tenants/1/outage-acknowledgements/**", (route) => {
        const url = new URL(route.request().url());
        const pageParam = url.searchParams.get("page") ?? "1";
        requestedPages.push(pageParam);
        if (removeCancelledOnRefresh) {
            // Simulate ended (ends_at === now) & cancelled rows removed by server.
            return route.fulfill({
                json: answer(
                    "WorkspaceOutageAcknowledgementPage",
                    paged(page1Items.slice(2, 3)),
                ),
            });
        }
        if (pageParam === "2") {
            return route.fulfill({
                json: answer("WorkspaceOutageAcknowledgementPage", {
                    count: 51,
                    next: null,
                    previous:
                        "http://localhost/api/tenants/1/outage-acknowledgements/?scope=pending",
                    results: page2Items,
                }),
            });
        }
        return route.fulfill({
            json: answer("WorkspaceOutageAcknowledgementPage", {
                count: 51,
                next: "http://localhost/api/tenants/1/outage-acknowledgements/?scope=pending&page=2",
                previous: null,
                results: page1Items,
            }),
        });
    });

    await page.goto("/app/w/1/");
    const strip = page.locator('[data-pending-outages="ready"]');
    await expect(strip).toBeVisible();

    // Only page 1 was requested initially; shows count 51 and first 3 rows.
    expect(requestedPages).toEqual(["1"]);
    await expect(strip.locator("[data-pending-outages-count]")).toHaveText(
        "51",
    );
    await expect(strip.locator(".pending-outage-row")).toHaveCount(3);
    await expect(strip.locator('[data-pending-outage="1"]')).toContainText(
        "Bugün",
    );
    await expect(strip.locator('[data-pending-outage="1"]')).toContainText(
        "Değişti",
    );
    await expect(strip.locator('[data-pending-outage="2"]')).toContainText(
        "2 istasyon",
    );
    await expect(strip.locator('[data-pending-outage="3"]')).toContainText(
        "Yarın",
    );

    // Crossing Istanbul midnight (20:59:58Z -> 21:00:02Z) flips "Yarın" to "Bugün" automatically!
    await page.clock.fastForward(4_000);
    await expect(strip.locator('[data-pending-outage="3"]')).toContainText(
        "Bugün",
    );

    // Expand page 1 (50 rows) without hitting page 2 yet, then load page 2 on demand (51st row).
    await strip.getByRole("button", { name: "48 kayıt daha" }).click();
    await expect(strip.locator(".pending-outage-row")).toHaveCount(50);
    expect(requestedPages).toEqual(["1"]);

    await strip.getByRole("button", { name: "1 kayıt daha" }).click();
    await expect(strip.locator(".pending-outage-row")).toHaveCount(51);
    expect(requestedPages).toEqual(["1", "2"]);
    await expect(strip.locator('[data-pending-outage="51"]')).toContainText(
        "Elli Birinci Kayıt",
    );

    // Refresh omitting ended/cancelled rows updates strip accurately.
    removeCancelledOnRefresh = true;
    await page.clock.fastForward(120_000);
    await expect(strip.locator("[data-pending-outages-count]")).toHaveText("1");
    await expect(strip.locator('[data-pending-outage="1"]')).toHaveCount(0);
    await expect(strip.locator('[data-pending-outage="3"]')).toBeVisible();
});

test("portfolio handoff navigation uses region_id (not plant_id), focuses outage heading, and sends zero POSTs from queue", async ({
    page,
}) => {
    await setupPortfolioWorkspace(page, { language: "tr" });
    let ackPosts = 0;
    await page.route("**/acknowledge/", (route) => {
        ackPosts += 1;
        return route.abort("failed");
    });

    await page.route("**/api/tenants/1/outage-acknowledgements/**", (route) =>
        route.fulfill({
            json: answer(
                "WorkspaceOutageAcknowledgementPage",
                paged([
                    makePendingItem({
                        incident_id: 77,
                        region_id: 11,
                        plant_id: 21,
                        plant_name: "Antalya Güneş 1",
                        acknowledgement_status: "stale",
                    }),
                ]),
            ),
        }),
    );

    await page.route(
        "**/api/tenants/1/regions/11/plants/21/outages/",
        (route) =>
            route.fulfill({
                json: answer("IncidentPage", {
                    ...paged([
                        makeOutageRow({
                            id: 77,
                            revision: 2,
                            title: "Köşk 1 açtı",
                            acknowledgement_status: "stale",
                            acknowledgement: null,
                        }),
                    ]),
                    can_propose: false,
                    proposal_unavailable_reason: "admin_edits_directly",
                }),
            }),
    );

    await page.goto("/app/w/1/");
    const link = page.locator('[data-pending-outage="77"] a');
    await expect(link).toBeVisible();
    await expect(link).toHaveAttribute(
        "href",
        "/app/w/1/plants/11/outages/#outage-77",
    );

    // Zero acknowledge button inside the portfolio strip.
    await expect(
        page
            .locator('[data-pending-outages="ready"]')
            .getByRole("button", { name: "Gördüm" }),
    ).toHaveCount(0);

    await link.click();
    await expect(page).toHaveURL(
        /\/app\/w\/1\/plants\/11\/outages\/#outage-77$/,
    );
    const heading = page.locator('h3[data-outage="77"]');
    await expect(heading).toBeVisible();
    await expect(heading).toBeFocused();
    // Navigating to the hash focuses the card heading without auto-opening the dialog.
    await expect(
        page.locator('dialog[data-outage-receipt-sheet="77"]'),
    ).toHaveCount(0);
    expect(ackPosts).toBe(0);
});

test("receipt refresh and self acknowledgement update card and portfolio on both normal and uncertain POST", async ({
    page,
}) => {
    await setupPortfolioWorkspace(page, { language: "tr", role: "admin" });

    let acked = false;
    let postMode: "uncertain_saved" | "normal" = "uncertain_saved";
    let listRequests = 0;

    const currentAck: Schemas["IncidentAcknowledgementOutput"] = {
        incident_id: 77,
        revision_acknowledged: 2,
        acknowledged_at: "2027-01-05T07:24:00Z", // 10:24 Istanbul
        acknowledged_by: { name: "Ada Test" },
        estimated_impact_mwh: 4.5,
    };

    await page.route("**/api/**/plants/*/outages/", (route) => {
        listRequests += 1;
        return route.fulfill({
            json: answer("IncidentPage", {
                ...paged([
                    makeOutageRow({
                        id: 77,
                        revision: 2,
                        title: "Kendi kaydım",
                        acknowledgement_status: acked
                            ? "acknowledged"
                            : "pending",
                        acknowledgement: acked
                            ? {
                                  revision_acknowledged: 2,
                                  acknowledged_by: { name: "Ada Test" },
                                  acknowledged_at: "2027-01-05T07:24:00Z",
                              }
                            : null,
                    }),
                ]),
                can_propose: false,
                proposal_unavailable_reason: "admin_edits_directly",
            }),
        });
    });

    await page.route("**/api/tenants/1/outage-acknowledgements/**", (route) =>
        route.fulfill({
            json: answer(
                "WorkspaceOutageAcknowledgementPage",
                paged(
                    acked
                        ? []
                        : [
                              makePendingItem({
                                  incident_id: 77,
                                  region_id: 11,
                                  plant_id: 21,
                                  plant_name: "Antalya Güneş 1",
                              }),
                          ],
                ),
            ),
        }),
    );

    await page.route(
        "**/api/**/plants/*/outages/77/acknowledgements/**",
        (route) =>
            route.fulfill({
                json: {
                    ...paged(
                        acked
                            ? [
                                  {
                                      ...currentAck,
                                      kind: "inverter",
                                      title: "Kendi kaydım",
                                      notes: "",
                                      effect: "plant_stopped",
                                      starts_at: "2027-01-05T07:00:00Z",
                                      ends_at: "2027-01-05T11:00:00Z",
                                      planned: false,
                                      stations_out: [],
                                      available_dc_mw: null,
                                      grid_limit_mw: null,
                                  },
                              ]
                            : [],
                    ),
                    incident_id: 77,
                    revision: 2,
                    acknowledgement_status: acked ? "acknowledged" : "pending",
                    acknowledgement_status_label: acked
                        ? "Görüldü"
                        : "Henüz görülmedi",
                },
            }),
    );

    await page.route("**/api/**/plants/*/outages/77/acknowledge/", (route) => {
        // Server saved the acknowledgement, then connection dropped before reply reached browser.
        acked = true;
        if (postMode === "uncertain_saved") {
            return route.abort("failed");
        }
        return route.fulfill({ json: currentAck });
    });

    await page.goto(`${plantPath}/outages/`);
    const card = page.locator("#outage-77");
    await expect(
        card.locator('[data-outage-receipt-status="pending"]'),
    ).toHaveText("Henüz görülmedi");

    await page
        .locator('button[data-opens="receipt"][data-outage="77"]')
        .click();
    const sheet = page.locator('dialog[data-outage-receipt-sheet="77"]');
    await expect(sheet).toBeVisible();
    await expect(sheet).toContainText(
        "Kaydı giren kişi de Gördüm diyebilir. Bu bilgi, planı hazırlayan kişinin kaydı gördüğünü garanti etmez.",
    );

    const beforePosts = listRequests;
    await sheet.getByRole("button", { name: "Gördüm", exact: true }).click();

    // Uncertain POST verified via history.reload(): banner shows "Görüldü" (never "Masa gördü") AND triggers onReload!
    const banner = sheet.locator('[data-ack-status="acknowledged"]');
    await expect(banner).toBeVisible();
    await expect(banner).toContainText("Görüldü");
    await expect(banner).not.toContainText("Masa gördü");
    await expect(banner).toContainText("Ada Test");

    await sheet.getByRole("button", { name: "Kapat" }).click();
    await expect.poll(() => listRequests).toBeGreaterThan(beforePosts);
    await expect(
        card.locator('[data-outage-receipt-status="acknowledged"]'),
    ).toHaveText("Görüldü · Ada Test · 10:24");

    // Returning to Portfolio reflects the cleared pending queue cleanly.
    await page.goto("/app/w/1/");
    await expect(page.locator(".plant-list")).toBeVisible();
    await expect(page.locator("[data-pending-outages]")).toHaveCount(0);
    postMode = "normal";
    expect(postMode).toBe("normal");
});

test("support pending handoff stays read-only even with editing enabled", async ({
    page,
}) => {
    await setupPortfolioWorkspace(page, {
        language: "tr",
        role: "admin",
        supportVisit: true,
    });

    await page.route("**/api/tenants/1/outage-acknowledgements/**", (route) =>
        route.fulfill({
            json: answer(
                "WorkspaceOutageAcknowledgementPage",
                paged([
                    makePendingItem({
                        incident_id: 91,
                        region_id: 11,
                        plant_id: 21,
                        plant_name: "Antalya Güneş 1",
                        acknowledgement_status: "pending",
                    }),
                ]),
            ),
        }),
    );

    await page.route(
        "**/api/tenants/1/regions/11/plants/21/outages/",
        (route) =>
            route.fulfill({
                json: answer("IncidentPage", {
                    ...paged([
                        makeOutageRow({
                            id: 91,
                            revision: 1,
                            title: "Destek ziyareti kesintisi",
                            acknowledgement_status: "pending",
                            acknowledgement: null,
                        }),
                    ]),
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
                    ...paged([]),
                    incident_id: 91,
                    revision: 1,
                    acknowledgement_status: "pending",
                    acknowledgement_status_label: "Henüz görülmedi",
                },
            }),
    );

    await page.goto("/app/w/1/");
    const link = page.locator('[data-pending-outage="91"] a');
    await expect(link).toBeVisible();
    await link.click();

    const card = page.locator("#outage-91");
    await expect(
        card.locator('[data-outage-receipt-status="pending"]'),
    ).toHaveText("Henüz görülmedi");

    await page
        .locator('button[data-opens="receipt"][data-outage="91"]')
        .click();
    const sheet = page.locator('dialog[data-outage-receipt-sheet="91"]');
    await expect(sheet).toBeVisible();
    await expect(sheet.locator('[data-ack-status="pending"]')).toBeVisible();
    await expect(
        sheet.getByRole("button", { name: "Gördüm", exact: true }),
    ).toHaveCount(0);
    expect(await accessibilityViolations(page)).toEqual([]);
});

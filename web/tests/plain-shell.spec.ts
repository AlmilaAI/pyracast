import { expect, test } from "./support/test";
import { errorBody } from "./support/errors";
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

test("header omits language, install, new-workspace button, topbar and viewer label; Account hosts language and install", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1280, height: 800 });
    await mockApi(page);
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: answer(
                "PaginatedTenantOutputList",
                paged([
                    tenantRow({
                        id: 1,
                        name: "Sunfield Energy",
                        role: "viewer",
                    }),
                ]),
            ),
        }),
    );

    await page.goto("/app/w/1/");
    await expect(
        page.getByRole("heading", { name: "Plants", level: 1 }),
    ).toBeVisible();

    const sidebar = page.locator("aside.sidebar");
    await expect(sidebar.getByLabel("Language")).toHaveCount(0);
    await expect(
        sidebar.getByRole("button", { name: "New workspace" }),
    ).toHaveCount(0);
    await expect(sidebar.locator(".workspace-readonly")).toHaveCount(0);
    await expect(sidebar).not.toContainText("Install app");
    await expect(page.locator("header.topbar")).toHaveCount(0);

    const workspaceSelect = sidebar.getByRole("combobox", {
        name: "Workspace",
    });
    await expect(workspaceSelect.locator("option").last()).toHaveText(
        "+ New workspace",
    );

    await sidebar.getByRole("button", { name: "Account" }).click();
    await expect(
        page.getByRole("heading", { name: "Account", level: 1 }),
    ).toBeVisible();
    await expect(
        page.locator("main").getByLabel("Language", { exact: true }),
    ).toBeVisible();
    await expect(page.locator("main")).toContainText("Install app");
});

test("plant list hides normal tags, eyebrow, small-list controls, off/pending email lines and setup attention", async ({
    page,
}) => {
    await mockApi(page);
    const approved = {
        ...region,
        id: 11,
        status: "approved" as const,
        attention: null,
        edit_blocked_reason: null,
        plant,
        reminder: {
            state: "paused_by_user" as const,
            last_delivery: null,
        },
    };
    const incomplete = {
        ...region,
        id: 12,
        name: "West site",
        status: "approved" as const,
        attention: "setup_incomplete" as const,
        edit_blocked_reason: null,
        plant: null,
        reminder: {
            state: "waiting_for_approval" as const,
            last_delivery: null,
        },
    };
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: answer(
                "PaginatedSiteOutputList",
                paged([approved, incomplete]),
            ),
        }),
    );

    await page.goto("/app/w/1/");
    await expect(
        page.getByRole("heading", { name: "East array", level: 2 }),
    ).toBeVisible();

    await expect(page.locator(".page-heading .eyebrow")).toHaveCount(0);
    await expect(page.getByLabel("Search plants")).toHaveCount(0);
    await expect(page.getByLabel("Status")).toHaveCount(0);
    await expect(page.locator(".region-card .tag")).toHaveCount(0);
    await expect(page.locator("main")).not.toContainText("Forecast email off");
    await expect(page.locator("main")).not.toContainText("needs action");
    await expect(page.locator(".region-card .attention")).toHaveCount(0);
    await expect(page.locator("main")).toContainText("Finish adding the plant");
});

test.describe("plant header timezone visibility", () => {
    test.use({ timezoneId: "Europe/Istanbul" });

    test("plant header hides eyebrow, approved tag, pending notice and matching device timezone", async ({
        page,
    }) => {
        await mockApi(page);
        await page.goto("/app/w/1/plants/11/forecast/");
        await expect(
            page.getByRole("heading", { name: "East array", level: 1 }),
        ).toBeVisible();

        await expect(page.locator(".plant-identity .eyebrow")).toHaveCount(0);
        await expect(page.locator(".plant-identity .tag")).toHaveCount(0);
        await expect(page.locator(".plant-time")).toHaveCount(0);
    });
});

test.describe("plant header differing timezone", () => {
    test.use({ timezoneId: "UTC" });

    test("plant header shows plant time when plant timezone differs from device", async ({
        page,
    }) => {
        await mockApi(page);
        await page.goto("/app/w/1/plants/11/forecast/");
        await expect(
            page.getByRole("heading", { name: "East array", level: 1 }),
        ).toBeVisible();
        await expect(page.locator(".plant-time")).toHaveText(
            "Plant time: UTC+3",
        );
    });
});

test("inbox auto-opens a single waiting edited outage and shows only the changed field", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-12-21T12:00:00Z") });
    await mockApi(page);
    const summary = {
        id: 41,
        kind: "incident" as const,
        status: "pending" as const,
        plant_id: 10,
        plant_name: "East array",
        timezone: "Europe/Istanbul",
        proposed_by: { id: 2, name: "Selin Kaya" },
        former_member: false,
        reviewed_by: null,
        created_at: "2026-12-15T09:30:00Z",
        decided_at: null,
        unread: false,
        period_start: "2026-12-10T00:00:00Z",
        period_end: null,
        item_count: 1,
        incident_action: "update" as const,
        incident_title: "Panel repair",
        can_review: true,
        can_withdraw: false,
    };
    const detail = {
        ...summary,
        reason: "",
        decision_reason: "",
        review_fingerprint: "fp-41",
        conflict: null,
        production_items: [],
        incident: {
            action: "update" as const,
            incident_id: 5,
            ends_at: null,
            before: {
                title: "Panel repair",
                kind: "panels" as const,
                starts_at: "2026-12-10T00:00:00Z",
                ends_at: null,
                expected_return_on: "2026-12-16",
                effect: "stations_out" as const,
                stations_out: [1],
                available_dc_mw: null,
                notes: "",
            },
            values: {
                title: "Panel repair",
                kind: "panels" as const,
                starts_at: "2026-12-10T00:00:00Z",
                ends_at: null,
                expected_return_on: "2026-12-20",
                effect: "stations_out" as const,
                stations_out: [1],
                available_dc_mw: null,
                notes: "",
            },
        },
    };
    await page.route("**/api/tenants/1/change-requests/?*", (route) =>
        route.fulfill({
            json: answer("PaginatedChangeRequestSummaryOutputList", {
                count: 1,
                next: null,
                previous: null,
                results: [summary],
            }),
        }),
    );
    await page.route("**/api/tenants/1/change-requests/41/", (route) =>
        route.fulfill({ json: answer("ChangeRequestOutput", detail) }),
    );

    await page.goto("/app/w/1/inbox/");
    const card = page.locator("article.inbox-card");
    await expect(
        card.getByRole("heading", {
            name: "Outage change · Panel repair",
            level: 2,
        }),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Refresh list" }),
    ).toHaveCount(0);
    await expect(
        card.getByRole("button", { name: "Refresh details" }),
    ).toHaveCount(0);
    await expect(card.locator(".inbox-unread-dot")).toHaveCount(0);
    await expect(card.getByText("Unread", { exact: true })).toHaveCount(0);
    await expect(card.locator(".tag")).toHaveCount(0);
    await expect(card.locator(".proposal-comparison")).toHaveCount(0);
    // Single waiting request is auto-opened and shows only the changed field in short style.
    const rows = card.locator("dl.incident-proposal-values > div");
    await expect(rows).toHaveCount(1);
    await expect(rows.first()).toContainText("Expected return");
    await expect(rows.first()).toContainText("16 Dec → 20 Dec");
    await expect(
        card.getByRole("button", { name: "Approve", exact: true }),
    ).toBeVisible();
});

test("inbox keeps an automatically opened request and rejection draft when a poll adds a second request", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-12-21T12:00:00Z") });
    await mockApi(page);
    const makeSummary = (id: number, title: string) => ({
        id,
        kind: "incident" as const,
        status: "pending" as const,
        plant_id: 10,
        plant_name: "East array",
        timezone: "Europe/Istanbul",
        proposed_by: { id: 2, name: "Selin Kaya" },
        former_member: false,
        reviewed_by: null,
        created_at: "2026-12-15T09:30:00Z",
        decided_at: null,
        unread: false,
        period_start: "2026-12-10T00:00:00Z",
        period_end: null,
        item_count: 1,
        incident_action: "update" as const,
        incident_title: title,
        can_review: true,
        can_withdraw: false,
    });
    const makeDetail = (id: number, title: string) => ({
        ...makeSummary(id, title),
        reason: "",
        decision_reason: "",
        review_fingerprint: `fp-${id}`,
        conflict: null,
        production_items: [],
        incident: {
            action: "update" as const,
            incident_id: id,
            ends_at: null,
            before: {
                title,
                kind: "panels" as const,
                starts_at: "2026-12-10T00:00:00Z",
                ends_at: null,
                expected_return_on: "2026-12-16",
                effect: "stations_out" as const,
                stations_out: [1],
                available_dc_mw: null,
                notes: "",
            },
            values: {
                title,
                kind: "panels" as const,
                starts_at: "2026-12-10T00:00:00Z",
                ends_at: null,
                expected_return_on: "2026-12-20",
                effect: "stations_out" as const,
                stations_out: [1],
                available_dc_mw: null,
                notes: "",
            },
        },
    });
    const first = makeSummary(41, "Panel repair");
    const second = makeSummary(42, "Inverter trip");
    let listed = [first];
    await page.route("**/api/tenants/1/change-requests/?*", (route) =>
        route.fulfill({
            json: answer("PaginatedChangeRequestSummaryOutputList", {
                count: listed.length,
                next: null,
                previous: null,
                results: listed,
            }),
        }),
    );
    await page.route("**/api/tenants/1/change-requests/41/", (route) =>
        route.fulfill({
            json: answer("ChangeRequestOutput", makeDetail(41, "Panel repair")),
        }),
    );
    await page.route("**/api/tenants/1/change-requests/42/", (route) =>
        route.fulfill({
            json: answer(
                "ChangeRequestOutput",
                makeDetail(42, "Inverter trip"),
            ),
        }),
    );

    await page.goto("/app/w/1/inbox/");
    const firstDetail = page.locator("#request-41");
    await firstDetail
        .getByRole("button", { name: "Reject", exact: true })
        .click();
    const reason = firstDetail.getByLabel("Reason for rejection");
    await expect(reason).toBeVisible();
    await reason.fill("Needs meter confirmation");

    listed = [first, second];
    const pollAdded = page.waitForResponse("**/change-requests/?*");
    await page.clock.fastForward(35_000);
    await pollAdded;
    await expect(page.locator("article.inbox-card")).toHaveCount(2);
    await expect(firstDetail).toBeVisible();
    await expect(reason).toHaveValue("Needs meter confirmation");

    // Once the opened request disappears leaving a single waiting request, that one opens.
    listed = [second];
    const pollRemoved = page.waitForResponse("**/change-requests/?*");
    await page.clock.fastForward(35_000);
    await pollRemoved;
    await expect(page.locator("#request-41")).toHaveCount(0);
    await expect(page.locator("#request-42")).toBeVisible();
});

test("unread decided request shows visual dot and accessible text, clears after read receipt, and own requests omit name", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-12-21T12:00:00Z") });
    await mockApi(page);
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: answer(
                "PaginatedTenantOutputList",
                paged([
                    {
                        ...tenantRow({
                            id: 1,
                            name: "Sunfield Energy",
                            role: "viewer",
                        }),
                        unread_outcome_count: 1,
                    },
                ]),
            ),
        }),
    );
    const pending = {
        id: 41,
        kind: "incident" as const,
        status: "pending" as const,
        plant_id: 10,
        plant_name: "East array",
        timezone: "Europe/Istanbul",
        proposed_by: { id: 1, name: "solar.user" },
        former_member: false,
        reviewed_by: null,
        created_at: "2026-12-15T09:30:00Z",
        decided_at: null,
        unread: false,
        period_start: "2026-12-10T00:00:00Z",
        period_end: null,
        item_count: 1,
        incident_action: "update" as const,
        incident_title: "Panel repair",
        can_review: false,
        can_withdraw: true,
    };
    let decidedUnread = true;
    const decided = () => ({
        ...pending,
        id: 42,
        status: "approved" as const,
        incident_title: "Cable replacement",
        reviewed_by: { id: 9, name: "Admin" },
        decided_at: "2026-12-16T10:00:00Z",
        unread: decidedUnread,
        can_withdraw: false,
    });
    const detailFor = (summary: ReturnType<typeof decided>) => ({
        ...summary,
        reason: "",
        decision_reason: "",
        review_fingerprint: null,
        conflict: null,
        production_items: [],
        incident: {
            action: "update" as const,
            incident_id: summary.id,
            ends_at: null,
            before: {
                title: summary.incident_title,
                kind: "panels" as const,
                starts_at: "2026-12-10T00:00:00Z",
                ends_at: null,
                expected_return_on: "2026-12-16",
                effect: "stations_out" as const,
                stations_out: [1],
                available_dc_mw: null,
                notes: "",
            },
            values: {
                title: summary.incident_title,
                kind: "panels" as const,
                starts_at: "2026-12-10T00:00:00Z",
                ends_at: null,
                expected_return_on: "2026-12-20",
                effect: "stations_out" as const,
                stations_out: [1],
                available_dc_mw: null,
                notes: "",
            },
        },
    });
    await page.route("**/api/tenants/1/change-requests/?*", (route) =>
        route.fulfill({
            json: answer("PaginatedChangeRequestSummaryOutputList", {
                count: 2,
                next: null,
                previous: null,
                results: [pending, decided()],
            }),
        }),
    );
    await page.route("**/api/tenants/1/change-requests/42/", (route) =>
        route.fulfill({
            json: answer("ChangeRequestOutput", detailFor(decided())),
        }),
    );
    await page.route("**/api/tenants/1/change-requests/42/seen/", (route) => {
        decidedUnread = false;
        return route.fulfill({ status: 204 });
    });

    await page.goto("/app/w/1/inbox/");
    const pendingCard = page
        .locator("article.inbox-card")
        .filter({ hasText: "Panel repair" });
    const decidedCard = page
        .locator("article.inbox-card")
        .filter({ hasText: "Cable replacement" });

    await expect(pendingCard.locator(".inbox-unread-dot")).toHaveCount(0);
    await expect(pendingCard.getByText("Unread", { exact: true })).toHaveCount(
        0,
    );
    await expect(pendingCard.locator(".tag")).toHaveText(
        "Waiting for approval",
    );
    await expect(pendingCard).not.toContainText("solar.user");

    await expect(decidedCard.locator(".inbox-unread-dot")).toBeVisible();
    await expect(decidedCard.getByText("Unread", { exact: true })).toHaveCount(
        1,
    );
    await expect(decidedCard.locator(".tag")).toHaveText("Approved");
    await expect(decidedCard).not.toContainText("solar.user");

    await decidedCard
        .getByRole("button", { name: "Review", exact: true })
        .click();
    await expect(decidedCard.locator(".inbox-unread-dot")).toHaveCount(0);
    await expect(decidedCard.getByText("Unread", { exact: true })).toHaveCount(
        0,
    );
});

test("balance group period accepts inclusive last day and stores the following day as ends_before", async ({
    page,
}) => {
    await mockApi(page);
    let posted: Record<string, unknown> | null = null;
    let posts = 0;
    const participant = {
        revision: 1,
        organization_id: "1234",
        name: "Sunfield AS",
        field_sources: { organization_id: "declared", name: "declared" },
        balance_groups: [
            {
                id: 10,
                starts_on: "2026-06-15",
                ends_before: "2026-07-01",
                group_name: "Alpha DSG",
                group_code: null,
                damping_pct: null,
                field_sources: {
                    starts_on: "declared",
                    ends_before: "declared",
                },
                warnings: [],
            },
        ],
    };
    await page.route("**/api/tenants/1/members/", (route) =>
        route.fulfill({
            json: answer("WorkspaceMembersOutput", {
                members: [],
                plants_at_recipient_limit: 0,
            }),
        }),
    );
    await page.route("**/api/tenants/1/invitations/", (route) =>
        route.fulfill({
            json: answer("WorkspaceInvitationsOutput", { invitations: [] }),
        }),
    );
    await page.route("**/api/tenants/1/market-participant/", (route) =>
        route.fulfill({ json: participant }),
    );
    await page.route(
        "**/api/tenants/1/market-participant/balance-groups/",
        async (route) => {
            posts += 1;
            posted = route.request().postDataJSON() as Record<string, unknown>;
            await route.fulfill({ json: participant });
        },
    );

    await page.goto("/app/w/1/members/");
    await expect(
        page.getByRole("heading", { name: "Market registration", level: 2 }),
    ).toBeVisible();
    await page.getByRole("button", { name: "Fix this period" }).click();
    const lastDay = page.getByLabel("Last day (optional)");
    await expect(lastDay).toHaveValue("2026-06-30");

    // Adjacent invalid last day before start date is rejected locally with an inclusive message.
    await lastDay.fill("2026-06-14");
    await page
        .getByRole("button", { name: "Save balance group period" })
        .click();
    await expect(
        page.getByText("Last day must be the start date or later.").first(),
    ).toBeVisible();
    expect(posts).toBe(0);

    // Same-day one-day period is valid and submits the following day as ends_before.
    await lastDay.fill("2026-06-15");
    await page
        .getByRole("button", { name: "Save balance group period" })
        .click();
    await expect.poll(() => posted?.ends_before).toBe("2026-06-16");
});

test("pending invitations stays visible with retry when refresh fails after inviting on an empty list", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/api/tenants/1/members/", (route) =>
        route.fulfill({
            json: answer("WorkspaceMembersOutput", {
                members: [],
                plants_at_recipient_limit: 0,
            }),
        }),
    );
    await page.route("**/api/tenants/1/market-participant/", (route) =>
        route.fulfill({
            json: {
                revision: 1,
                organization_id: null,
                name: null,
                field_sources: {},
                balance_groups: [],
            },
        }),
    );
    let mode: "empty" | "fail" | "loaded" = "empty";
    await page.route("**/api/tenants/1/invitations/", (route) => {
        if (route.request().method() === "POST") {
            mode = "fail";
            return route.fulfill({
                status: 201,
                json: {
                    id: 71,
                    email: "new.member@example.com",
                    state: "pending",
                    delivery_status: "sent",
                    created_at: "2026-12-21T10:00:00Z",
                    expires_at: "2026-12-28T10:00:00Z",
                },
            });
        }
        if (mode === "fail") {
            return route.fulfill({
                status: 503,
                json: errorBody("busy", "Invitations could not be loaded."),
            });
        }
        return route.fulfill({
            json: answer("WorkspaceInvitationsOutput", {
                invitations:
                    mode === "loaded"
                        ? [
                              {
                                  id: 71,
                                  email: "new.member@example.com",
                                  state: "pending",
                                  delivery_status: "sent",
                                  created_at: "2026-12-21T10:00:00Z",
                                  expires_at: "2026-12-28T10:00:00Z",
                              },
                          ]
                        : [],
            }),
        });
    });

    await page.goto("/app/w/1/members/");
    await expect(
        page.getByRole("heading", { name: "Members", level: 1 }),
    ).toBeVisible();
    await expect(
        page.getByRole("heading", { name: "Invitations", level: 2 }),
    ).toHaveCount(0);

    await page
        .getByLabel("Email address", { exact: true })
        .fill("new.member@example.com");
    await page.getByRole("button", { name: "Send invitation" }).click();

    const invitationsHeading = page.getByRole("heading", {
        name: "Invitations",
        level: 2,
    });
    await expect(invitationsHeading).toBeVisible();
    const invitationsPanel = page
        .locator("section.panel")
        .filter({ has: invitationsHeading });
    await expect(invitationsPanel).toContainText(
        "Invitations could not be loaded.",
    );
    mode = "loaded";
    await invitationsPanel
        .getByRole("button", { name: "Try again", exact: true })
        .click();
    await expect(invitationsPanel).toContainText("new.member@example.com");
});

test("plant list hides status filter below eight plants, offers only present statuses from eight, and hides zero count badge", async ({
    page,
}) => {
    await mockApi(page);
    const makeSite = (id: number, status: "approved" | "pending") => ({
        ...region,
        id,
        name: `Site ${id}`,
        status,
        plant: { ...plant, id: id + 100, name: `Plant ${id}` },
    });
    let list: ReturnType<typeof makeSite>[] = [];
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: answer("PaginatedSiteOutputList", paged(list)),
        }),
    );

    await page.goto("/app/w/1/");
    await expect(
        page.getByRole("heading", { name: "Plants", level: 1 }),
    ).toBeVisible();
    await expect(page.locator("h1 .count")).toHaveCount(0);

    list = [makeSite(1, "approved"), makeSite(2, "pending")];
    await page.reload();
    await expect(page.locator(".region-card")).toHaveCount(2);
    await expect(page.locator("h1 .count")).toHaveText("2");
    await expect(page.getByLabel("Status", { exact: true })).toHaveCount(0);

    list = [
        ...Array.from({ length: 7 }, (_, i) => makeSite(i + 1, "approved")),
        makeSite(8, "pending"),
    ];
    await page.reload();
    const statusFilter = page.getByLabel("Status", { exact: true });
    await expect(statusFilter).toBeVisible();
    await expect(statusFilter.locator("option")).toHaveText([
        "All statuses",
        "In review",
        "Approved",
    ]);
});

for (const {
    timezoneId,
    nearMidnightEn,
    nearMidnightTr,
    standardEn,
    standardTr,
    nextYearEn,
    nextYearTr,
} of [
    {
        timezoneId: "Europe/Istanbul",
        standardEn: "Can be restored until 10 Dec, 14:30",
        standardTr: "10 Aralık 14:30'a kadar geri alınabilir",
        nearMidnightEn: "Can be restored until 11 Dec, 01:30",
        nearMidnightTr: "11 Aralık 01:30'a kadar geri alınabilir",
        nextYearEn: "Can be restored until 5 Jan 2027, 15:00",
        nextYearTr: "5 Ocak 2027 15:00'e kadar geri alınabilir",
    },
    {
        timezoneId: "UTC",
        standardEn: "Can be restored until 10 Dec, 11:30",
        standardTr: "10 Aralık 11:30'a kadar geri alınabilir",
        nearMidnightEn: "Can be restored until 10 Dec, 22:30",
        nearMidnightTr: "10 Aralık 22:30'a kadar geri alınabilir",
        nextYearEn: "Can be restored until 5 Jan 2027, 12:00",
        nextYearTr: "5 Ocak 2027 12:00'ye kadar geri alınabilir",
    },
] as const) {
    test.describe(`deleted plant restoration deadline in ${timezoneId}`, () => {
        test.use({ timezoneId });

        test(`shows localized date and time to the minute in ${timezoneId} for standard, near-midnight, and next-year deadlines`, async ({
            page,
        }) => {
            await page.clock.install({
                time: new Date("2026-12-01T12:00:00Z"),
            });
            const account = await mockApi(page);
            let language: "en" | "tr" = "en";
            await page.route("**/api/session/", (route) =>
                route.fulfill({
                    json: {
                        ...sessionIdentity(account.current),
                        language,
                    },
                }),
            );
            await page.route("**/api/tenants/1/trash/regions/", (route) =>
                route.fulfill({
                    json: paged([
                        {
                            id: 11,
                            name: "Standard plant",
                            plant_name: "Standard plant",
                            latitude: 37,
                            longitude: 31,
                            deleted_at: "2026-11-10T11:30:00Z",
                            purge_after: "2026-12-10T11:30:00Z",
                            restore_blocker: null,
                        },
                        {
                            id: 12,
                            name: "Midnight plant",
                            plant_name: "Midnight plant",
                            latitude: 38,
                            longitude: 32,
                            deleted_at: "2026-11-10T22:30:00Z",
                            purge_after: "2026-12-10T22:30:00Z",
                            restore_blocker: null,
                        },
                        {
                            id: 13,
                            name: "Next year plant",
                            plant_name: "Next year plant",
                            latitude: 39,
                            longitude: 33,
                            deleted_at: "2026-12-06T12:00:00Z",
                            purge_after: "2027-01-05T12:00:00Z",
                            restore_blocker: null,
                        },
                    ]),
                }),
            );

            await page.goto("/app/w/1/trash/");
            await expect(page.locator("#bin-11")).toHaveText(standardEn);
            await expect(page.locator("#bin-12")).toHaveText(nearMidnightEn);
            await expect(page.locator("#bin-13")).toHaveText(nextYearEn);

            language = "tr";
            account.current = accountWith({ language_preference: "tr" });
            await page.reload();
            await expect(page.locator("#bin-11")).toHaveText(standardTr);
            await expect(page.locator("#bin-12")).toHaveText(nearMidnightTr);
            await expect(page.locator("#bin-13")).toHaveText(nextYearTr);
        });
    });
}

test("public home start text and sign-up heading omit workspace wording and duplicate visual heading", async ({
    page,
}) => {
    await page.goto("/");
    await expect(
        page.getByText("Create an account and add your plant.", {
            exact: true,
        }),
    ).toBeVisible();

    await page.goto("/tr/");
    await expect(
        page.getByText("Hesabınızı oluşturun ve santralinizi ekleyin.", {
            exact: true,
        }),
    ).toBeVisible();

    await page.route("**/api/session/", (route) =>
        route.fulfill({ json: { authenticated: false, language: "en" } }),
    );
    await page.route("**/api/auth/browser/v1/**", (route) =>
        route.fulfill({
            status: 401,
            json: {
                status: 401,
                data: { flows: [{ id: "login" }, { id: "signup" }] },
                meta: { is_authenticated: false },
            },
        }),
    );
    await page.goto("/app/?signup=1");
    await expect(page.locator("h1#auth-title")).toHaveClass(/\bsr-only\b/);
});

test("inbox shows zoned short times when a pending request crosses a daylight-saving shift", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-10-26T12:00:00Z") });
    await mockApi(page);
    const summary = {
        id: 51,
        kind: "incident" as const,
        status: "pending" as const,
        plant_id: 10,
        plant_name: "Berlin array",
        timezone: "Europe/Berlin",
        proposed_by: { id: 2, name: "Selin Kaya" },
        former_member: false,
        reviewed_by: null,
        created_at: "2026-10-25T09:30:00Z",
        decided_at: null,
        unread: false,
        period_start: "2026-10-25T00:00:00Z",
        period_end: "2026-10-25T03:00:00Z",
        item_count: 1,
        incident_action: "create" as const,
        incident_title: "Autumn clock shift outage",
        can_review: true,
        can_withdraw: false,
    };
    const detail = {
        ...summary,
        reason: "Night grid trip",
        decision_reason: "",
        review_fingerprint: "fp-51",
        conflict: null,
        production_items: [],
        incident: {
            action: "create" as const,
            incident_id: null,
            ends_at: "2026-10-25T03:00:00Z",
            before: null,
            values: {
                title: "Autumn clock shift outage",
                kind: "grid" as const,
                starts_at: "2026-10-25T00:00:00Z",
                ends_at: "2026-10-25T03:00:00Z",
                expected_return_on: null,
                effect: "plant_stopped" as const,
                stations_out: [],
                available_dc_mw: null,
                notes: "",
            },
        },
    };
    await page.route("**/api/tenants/1/change-requests/?*", (route) =>
        route.fulfill({
            json: answer("PaginatedChangeRequestSummaryOutputList", {
                count: 1,
                next: null,
                previous: null,
                results: [summary],
            }),
        }),
    );
    await page.route("**/api/tenants/1/change-requests/51/", (route) =>
        route.fulfill({ json: answer("ChangeRequestOutput", detail) }),
    );

    await page.goto("/app/w/1/inbox/");
    const card = page.locator("article.inbox-card");
    await expect(card).toContainText(
        "25 Oct, 02:00 (UTC+2) – 25 Oct, 04:00 (UTC+1)",
    );
});

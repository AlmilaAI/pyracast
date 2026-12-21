import { expect, test } from "./support/test";
import {
    answer,
    mockApi,
    paged,
    plant,
    region,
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
        unread: true,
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
            name: "Edit outage · Panel repair",
            level: 2,
        }),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Refresh list" }),
    ).toHaveCount(0);
    await expect(
        card.getByRole("button", { name: "Refresh details" }),
    ).toHaveCount(0);
    await expect(card.locator(".inbox-unread")).toHaveCount(0);
    // Single waiting request is auto-opened and shows only the changed field.
    const rows = card.locator("dl.incident-proposal-values > div");
    await expect(rows).toHaveCount(1);
    await expect(rows.first()).toContainText("Expected back on");
    await expect(rows.first()).toContainText("16 Dec 2026 → 20 Dec 2026");
    await expect(
        card.getByRole("button", { name: "Approve", exact: true }),
    ).toBeVisible();
});

test("balance group period accepts inclusive last day and stores the following day as ends_before", async ({
    page,
}) => {
    await mockApi(page);
    let posted: Record<string, unknown> | null = null;
    const participant = {
        revision: 1,
        organization_id: "1234",
        name: "Sunfield AS",
        field_sources: { organization_id: "declared", name: "declared" },
        balance_groups: [
            {
                id: 10,
                starts_on: "2026-01-01",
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
    await lastDay.fill("2026-12-31");
    await page
        .getByRole("button", { name: "Save balance group period" })
        .click();
    await expect.poll(() => posted?.ends_before).toBe("2027-01-01");
});

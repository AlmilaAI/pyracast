import type { Locator } from "@playwright/test";
import enCore from "../messages/en/core.json";
import trCore from "../messages/tr/core.json";
import enWorkspace from "../messages/en/workspace.json";
import trWorkspace from "../messages/tr/workspace.json";
import { test, expect, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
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
    user,
    type Mock,
} from "./support/workspace";
import type { components } from "../src/lib/schema";
import { nativeProductionHistory } from "./support/native-production";
import { errorBody } from "./support/errors";

const reading = {
    energy_mwh: 1,
    quality: "valid",
    source: "meter",
    source_kind: "manual",
    provisional: false,
    aggregated: false,
};
function proposal(id = 1) {
    return {
        id,
        kind: "production",
        status: "pending",
        plant_id: 21,
        region_id: 11,
        plant_name: "East array",
        configuration_id: 31,
        timezone: "Europe/Istanbul",
        item_count: 1,
        period_start: "2026-11-09T08:00:00+03:00",
        period_end: "2026-11-09T08:30:00+03:00",
        incident_action: null,
        incident_title: null,
        proposed_by: { name: "Member" },
        created_at: "2026-11-09T12:00:00Z",
        reason: "Verified meter reading",
        reviewed_by: null,
        closed_at: null,
        decision_reason: "",
        former_member: false,
        can_review: true,
        can_withdraw: false,
        unread: false,
        display_units: defaultDisplayUnits,
        conflict: null,
        review_fingerprint: "context-1",
        incident: null,
        production_items: [
            {
                id: 1,
                starts_at: "2026-11-09T08:00:00+03:00",
                ends_at: "2026-11-09T08:30:00+03:00",
                action: "set",
                expected_revision_id: null,
                baseline_energy_mwh: 1,
                baseline_source_kind: "manual",
                current: reading,
                automatic: reading,
                proposed: { ...reading, energy_mwh: 0.75 },
                energy_mwh: 0.75,
                quality: "valid",
                source: "meter",
                applied_observation_id: null,
            },
        ],
    };
}

async function member(page: Page, language = "en") {
    await page.clock.setFixedTime(new Date("2026-11-10T12:00:00Z"));
    const account = await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                {
                    id: 1,
                    name: "Workspace",
                    role: "viewer",
                    pending_review_count: null,
                    unread_outcome_count: 0,
                },
            ]),
        }),
    );
    await page.route("**/change-requests/?*", (route) =>
        route.fulfill({ json: paged([]) }),
    );
}

async function openPlant(page: Page, tab: string) {
    await page.goto("/app/");
    await page
        .getByRole("link", { name: /East array|Antalya solar park/ })
        .click();
    await page.getByRole("button", { name: tab, exact: true }).click();
}

type OutageRow = components["schemas"]["IncidentListOutput"];

function outagePage(results: Mock<OutageRow>[], reason: string | null = null) {
    return answer("IncidentPage", {
        ...paged(results),
        can_propose: reason === null,
        proposal_unavailable_reason: reason,
    });
}

function draft(page: Page) {
    return page.getByRole("region", {
        name: "Correction not sent yet",
        exact: true,
    });
}

async function stage(page: Page, start: string, energy: string) {
    await page.getByRole("button", { name: `Edit ${start}` }).click();
    const editor = page.locator(".production-row-editor");
    await editor.getByRole("textbox").first().fill(energy);
    await editor
        .getByRole("button", { name: "Add to change request", exact: true })
        .click();
}

test("the correction reason is named by its label and carries no help text", async ({
    page,
}) => {
    await member(page);
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        return route.fulfill({
            json: nativeProductionHistory(date, "Europe/Istanbul", [
                {
                    starts_at: `${date}T08:00:00+03:00`,
                    ends_at: `${date}T08:30:00+03:00`,
                    effective: reading,
                    can_edit: false,
                    can_propose: true,
                    can_propose_revert: false,
                    revision_id: null,
                    observation: null,
                },
            ]),
        });
    });
    await openPlant(page, "Production");
    await page.getByRole("button", { name: /^Edit \d/ }).click();
    await expect(
        page
            .locator(".production-row-editor")
            .getByRole("textbox", { name: "Reason (optional)" }),
    ).toHaveCount(0);
    await page.getByRole("button", { name: "Add to change request" }).click();
    const reason = draft(page).getByRole("textbox", {
        name: "Reason (optional)",
        exact: true,
    });
    await expect(reason).toHaveAccessibleDescription("");
});

test("member submits a native production correction, sent again after a refusal under its own key, and no live write", async ({
    page,
}, testInfo) => {
    await member(page);
    await page.setViewportSize({ width: 320, height: 844 });
    const submissions: Record<string, unknown>[] = [];
    let canRevert = false;
    const direct: string[] = [];
    page.on("request", (request) => {
        if (
            request.method() !== "GET" &&
            request.url().includes("production/changes/")
        )
            direct.push(request.url());
    });
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        return route.fulfill({
            json: nativeProductionHistory(date, "Europe/Istanbul", [
                {
                    starts_at: `${date}T08:00:00+03:00`,
                    ends_at: `${date}T08:30:00+03:00`,
                    effective: reading,
                    can_edit: false,
                    can_propose: true,
                    can_propose_revert: canRevert,
                    revision_id: canRevert ? 4 : null,
                    observation: canRevert
                        ? {
                              id: 4,
                              configuration_id: 31,
                              measurement_basis: "net_export" as const,
                              starts_at: `${date}T08:00:00+03:00`,
                              ends_at: `${date}T08:30:00+03:00`,
                              energy_mwh: 1,
                              quality: "valid",
                              source: "meter",
                              created_at: `${date}T09:00:00Z`,
                              supersedes_id: null,
                              is_reverted: false,
                          }
                        : null,
                },
            ]),
        });
    });
    await page.route("**/change-requests/production/", (route) => {
        expect(route.request().headers()["x-csrftoken"]).toBe("signed-token");
        submissions.push(route.request().postDataJSON());
        return submissions.length === 1
            ? route.fulfill({
                  status: 503,
                  json: errorBody(
                      "busy",
                      "This could not be saved right now. Try again in a moment.",
                      { retry_after: 1 },
                  ),
              })
            : route.fulfill({ status: 201, json: proposal() });
    });
    await openPlant(page, "Production");
    await stage(page, "08:00", "0,75");
    const staged = draft(page);
    await staged.getByLabel("Reason (optional)").fill("Checked meter");
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.screenshot({
        path: testInfo.outputPath("production-proposal-320.png"),
        fullPage: true,
    });
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(320);
    await staged
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect(
        staged.getByText(
            "This could not be saved right now. Try again in a moment.",
        ),
    ).toBeVisible();
    await expect(staged.getByLabel("Reason (optional)")).toHaveValue(
        "Checked meter",
    );
    await staged
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect(page.getByText(/^Sent for approval\./)).toBeVisible();
    await expect(staged).toHaveCount(0);
    expect(submissions).toHaveLength(2);
    expect(submissions[0]?.idempotency_key).toEqual(expect.any(String));
    expect(submissions[1]?.idempotency_key).toEqual(expect.any(String));
    expect(submissions[0]?.idempotency_key).not.toBe(
        submissions[1]?.idempotency_key,
    );
    expect({ ...submissions[1], idempotency_key: null }).toEqual({
        ...submissions[0],
        idempotency_key: null,
    });
    expect(submissions[1]).toMatchObject({
        reason: "Checked meter",
        unit: "MWh",
        changes: [
            {
                energy: 0.75,
                starts_at: expect.stringContaining("T08:00:00"),
                ends_at: expect.stringContaining("T08:30:00"),
                expected_revision_id: null,
            },
        ],
    });
    expect(direct).toEqual([]);
    await expect(
        page.getByRole("button", {
            name: "Upload production file",
            exact: true,
        }),
    ).toHaveCount(0);
    canRevert = true;
    await openPlant(page, "Production");
    await page.getByRole("button", { name: /^Edit \d/ }).click();
    await page
        .getByRole("button", { name: /^Remove entered value for/ })
        .click();
    await draft(page)
        .getByLabel("Reason (optional)")
        .fill("Restore the automatic reading");
    await draft(page)
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect(page.getByText(/^Sent for approval\./)).toBeVisible();
    expect(submissions[2]).toMatchObject({
        reason: "Restore the automatic reading",
        changes: [{ action: "revert", expected_revision_id: 4 }],
    });
    expect(
        (submissions[2]?.changes as Record<string, unknown>[] | undefined)?.[0],
    ).not.toHaveProperty("energy");
    expect(submissions[2]?.idempotency_key).not.toBe(
        submissions[1]?.idempotency_key,
    );
    expect(direct).toEqual([]);
});

test("a member's staged revert shows the post-undo value and source in the editor and proposal draft", async ({
    page,
}) => {
    await member(page);
    const submissions: Record<string, unknown>[] = [];
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        const at = (time: string) => `${date}T${time}:00+03:00`;
        const entered = (
            start: string,
            end: string,
            id: number,
            revert_effective: {
                intervals: {
                    starts_at: string;
                    ends_at: string;
                    energy_mwh: number;
                    quality: "valid";
                    source_kind: "earlier_entered" | "meter";
                    provisional: boolean;
                }[];
                token: string;
            },
            originals: [string, string, number][],
        ): Parameters<typeof nativeProductionHistory>[2][number] => ({
            starts_at: at(start),
            ends_at: at(end),
            effective: reading,
            revert_effective,
            can_edit: false,
            can_propose: true,
            can_propose_revert: true,
            revision_id: id,
            observation: {
                id,
                configuration_id: 31,
                measurement_basis: "net_export" as const,
                starts_at: at(start),
                ends_at: at(end),
                energy_mwh: 4,
                quality: "valid",
                source: "meter",
                created_at: `${date}T12:00:00Z`,
                supersedes_id: null,
                is_reverted: false,
            },
            provider_originals: originals.map(([from, to, energy]) => ({
                starts_at: at(from),
                ends_at: at(to),
                energy_mwh: energy,
                quality: "valid",
                source_kind: "settlement_injection",
                provisional: false,
            })),
        });
        return route.fulfill({
            json: nativeProductionHistory(date, "Europe/Istanbul", [
                entered(
                    "08:00",
                    "09:00",
                    4,
                    {
                        intervals: [
                            {
                                starts_at: at("08:00"),
                                ends_at: at("09:00"),
                                energy_mwh: 2,
                                quality: "valid",
                                source_kind: "earlier_entered",
                                provisional: false,
                            },
                        ],
                        token: "v1:earlier-2",
                    },
                    [["08:00", "09:00", 3]],
                ),
                entered(
                    "09:00",
                    "10:00",
                    5,
                    {
                        intervals: [
                            {
                                starts_at: at("09:00"),
                                ends_at: at("10:00"),
                                energy_mwh: 3,
                                quality: "valid",
                                source_kind: "meter",
                                provisional: false,
                            },
                        ],
                        token: "v1:meter-3",
                    },
                    [["09:00", "10:00", 3]],
                ),
                entered(
                    "10:00",
                    "11:00",
                    6,
                    { intervals: [], token: "v1:empty" },
                    [],
                ),
            ]),
        });
    });
    await page.route("**/production/changes/preview/", (route) => {
        const body = route.request().postDataJSON() as {
            changes: { starts_at: string; ends_at: string; action: string }[];
        };
        return route.fulfill({
            json: {
                changes: body.changes.map((change) => {
                    if (change.action !== "revert")
                        return {
                            starts_at: change.starts_at,
                            ends_at: change.ends_at,
                            revert_effective: null,
                        };
                    if (change.starts_at.includes("T08:00:00"))
                        return {
                            starts_at: change.starts_at,
                            ends_at: change.ends_at,
                            revert_effective: {
                                intervals: [
                                    {
                                        starts_at: change.starts_at,
                                        ends_at: change.ends_at,
                                        energy_mwh: 2,
                                        quality: "valid",
                                        source_kind: "earlier_entered",
                                        provisional: false,
                                    },
                                ],
                                token: "v1:earlier-2",
                            },
                        };
                    if (change.starts_at.includes("T09:00:00"))
                        return {
                            starts_at: change.starts_at,
                            ends_at: change.ends_at,
                            revert_effective: {
                                intervals: [
                                    {
                                        starts_at: change.starts_at,
                                        ends_at: change.ends_at,
                                        energy_mwh: 3,
                                        quality: "valid",
                                        source_kind: "meter",
                                        provisional: false,
                                    },
                                ],
                                token: "v1:meter-3",
                            },
                        };
                    return {
                        starts_at: change.starts_at,
                        ends_at: change.ends_at,
                        revert_effective: { intervals: [], token: "v1:empty" },
                    };
                }),
            },
        });
    });
    await page.route("**/change-requests/production/", (route) => {
        submissions.push(route.request().postDataJSON());
        return route.fulfill({ status: 201, json: proposal() });
    });
    await openPlant(page, "Production");
    const outcomes = [
        [
            "08:00–09:00",
            "When removed, the value entered earlier applies: 2.000\u00a0MWh.",
        ],
        [
            "09:00–10:00",
            "When removed, the meter reading applies: 3.000\u00a0MWh.",
        ],
        ["10:00–11:00", "When removed, no value remains for this interval."],
    ] as const;
    for (const [interval, consequence] of outcomes) {
        await page
            .getByRole("button", { name: `Edit ${interval}`, exact: true })
            .click();
        const revert = page
            .locator(".production-row-editor")
            .getByRole("button", {
                name: `Remove entered value for ${interval}`,
                exact: true,
            });
        await expect(revert).toHaveText("Remove entered value");
        await expect(revert).toHaveAccessibleDescription(consequence);
        await expect(
            page.getByText(consequence, { exact: true }),
        ).toBeVisible();
        await revert.click();
    }
    const items = draft(page).getByRole("listitem");
    await expect(items).toHaveCount(3);
    for (const [index, [interval, consequence]] of outcomes.entries()) {
        await expect(items.nth(index).locator("span").first()).toHaveText(
            `${interval} Remove entered value`,
        );
        await expect(
            items.nth(index).getByText(consequence, { exact: true }),
        ).toBeVisible();
    }
    await draft(page).getByLabel("Reason (optional)").fill("Checked meter");
    await draft(page)
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect(page.getByText(/^Sent for approval\./)).toBeVisible();
    expect(submissions[0]).toMatchObject({
        changes: [
            {
                action: "revert",
                expected_revision_id: 4,
                expected_revert_token: "v1:earlier-2",
            },
            {
                action: "revert",
                expected_revision_id: 5,
                expected_revert_token: "v1:meter-3",
            },
            {
                action: "revert",
                expected_revision_id: 6,
                expected_revert_token: "v1:empty",
            },
        ],
    });
});

test("a server error shows its reference", async ({ page }) => {
    await member(page);
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        return route.fulfill({
            json: nativeProductionHistory(date, "Europe/Istanbul", [
                {
                    starts_at: `${date}T08:00:00+03:00`,
                    ends_at: `${date}T08:30:00+03:00`,
                    effective: reading,
                    can_edit: false,
                    can_propose: true,
                    can_propose_revert: false,
                    revision_id: null,
                    observation: null,
                },
            ]),
        });
    });
    await page.route("**/change-requests/production/", (route) =>
        route.fulfill({
            status: 500,
            json: errorBody(
                "server_error",
                "Something went wrong. Try again.",
                { request_id: "0123456789abcdef0123456789abcdef" },
            ),
        }),
    );
    await openPlant(page, "Production");
    await stage(page, "08:00", "0,75");
    const staged = draft(page);
    await staged.getByLabel("Reason (optional)").fill("Checked meter");
    await staged
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect(
        staged.getByText(
            "Something went wrong. Try again. Reference: 0123456789abcdef0123456789abcdef",
            { exact: true },
        ),
    ).toBeVisible();
});

test("member outage reports remain proposals and use explicit action envelopes", async ({
    page,
}, testInfo) => {
    await member(page);
    await page.setViewportSize({ width: 320, height: 844 });
    const submissions: Record<string, unknown>[] = [];
    const outage: OutageRow = {
        id: 4,
        revision: 2,
        kind: "inverter",
        title: "Inverter offline",
        notes: "",
        starts_at: "2026-11-09T08:00:00Z",
        ends_at: null,
        planned: false,
        ended_from_production: false,
        expected_return_on: null,
        effect: "unknown",
        stations_out: [],
        available_dc_mw: null,
        status: "active",
        declared_configuration_id: 31,
        created_at: "2026-11-09T08:10:00Z",
        updated_at: "2026-11-09T08:10:00Z",
        pending_request_id: null,
        pending_return_request_id: null,
        open_loss_question: null,
        open_loss_next_ask_on: null,
        open_loss_answer_id: null,
        open_loss_recorded_by: null,
        open_loss_confirmed_on: null,
        open_loss_stations_back: [],
    };
    await page.route("**/api/**/outages/", (route) => {
        expect(route.request().method()).toBe("GET");
        return route.fulfill({ json: outagePage([outage]) });
    });
    await page.route("**/change-requests/incidents/", (route) => {
        submissions.push(route.request().postDataJSON());
        return route.fulfill({ status: 201, json: proposal() });
    });
    await openPlant(page, "Outages");
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    const editor = page.getByRole("region", {
        name: "Report outage",
        exact: true,
    });
    await editor.getByLabel("Title").fill("New outage");
    await editor.getByLabel("Effect").selectOption("unknown");
    await editor.getByLabel("Type", { exact: true }).selectOption("inverter");
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.screenshot({
        path: testInfo.outputPath("outage-proposal-320.png"),
        fullPage: true,
    });
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(320);
    await editor.getByRole("button", { name: "Send for approval" }).click();
    await expect
        .poll(() => submissions[0])
        .toMatchObject({
            action: "create",
            values: {
                title: "New outage",
                effect: "unknown",
                stations_out: [],
                available_dc_mw: null,
            },
        });
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    await page.getByLabel("Title").fill("Corrected title");
    await page
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect
        .poll(() => submissions[1])
        .toMatchObject({
            action: "update",
            incident_id: 4,
            expected_revision: 2,
            values: { title: "Corrected title" },
        });
    await page
        .getByRole("button", { name: "Back in service", exact: true })
        .click();
    await page
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect
        .poll(() => submissions[2])
        .toMatchObject({
            action: "resolve",
            incident_id: 4,
            expected_revision: 2,
            ends_at: expect.any(String),
        });
    await page.getByText("Cancel this record", { exact: true }).click();
    await page
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect
        .poll(() => submissions[3])
        .toMatchObject({
            action: "cancel",
            incident_id: 4,
            expected_revision: 2,
        });
    await expect(
        page.getByRole("heading", { name: "Inverter offline" }),
    ).toBeVisible();
    expect(new Set(submissions.map((item) => item.idempotency_key)).size).toBe(
        4,
    );
});

test.describe("mobile admin review in UTC", () => {
    test.use({ timezoneId: "UTC" });

    test("mobile admin reviews current context, refreshes a conflict and approves explicitly", async ({
        page,
    }, testInfo) => {
        await page.clock.install({ time: new Date("2026-11-15T12:00:00Z") });
        await mockApi(page);
        await page.setViewportSize({ width: 320, height: 844 });
        let item = {
            ...proposal(),
            former_member: true,
            production_items: [
                {
                    ...proposal().production_items[0],
                    current: null,
                    provider_intervals: [
                        {
                            starts_at: "2026-11-09T08:00:00+03:00",
                            ends_at: "2026-11-09T09:00:00+03:00",
                            energy_mwh: 1,
                            quality: "valid",
                            source_kind: "settlement_injection",
                        },
                    ],
                    warnings: [
                        {
                            code: "energy_exceeds_capacity",
                            starts_at: "2026-11-09T08:00:00+03:00",
                            ends_at: "2026-11-09T08:30:00+03:00",
                        },
                    ],
                },
            ],
        };
        let failed = false;
        let count = 1;
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({
                json: paged([
                    {
                        id: 1,
                        name: "Workspace",
                        role: "admin",
                        pending_review_count: count,
                        unread_outcome_count: 0,
                    },
                ]),
            }),
        );
        await page.route("**/change-requests/?*", (route) => {
            const scope = new URL(route.request().url()).searchParams.get(
                "scope",
            );
            return route.fulfill({
                json: paged(
                    scope === "pending" && item.status !== "pending"
                        ? []
                        : [item],
                ),
            });
        });
        await page.route("**/change-requests/1/", (route) =>
            route.fulfill({ json: item }),
        );
        await page.route("**/change-requests/1/approve/", (route) => {
            expect(route.request().postDataJSON()).toEqual({
                review_fingerprint: failed ? "context-2" : "context-1",
            });
            if (!failed) {
                failed = true;
                item = { ...item, review_fingerprint: "context-2" };
                return route.fulfill({
                    status: 409,
                    json: errorBody(
                        "review_context_changed",
                        "Review context changed.",
                    ),
                });
            }
            item = { ...item, status: "approved", can_review: false };
            count = 0;
            return route.fulfill({ json: item });
        });
        await page.goto("/app/");
        const inbox = page.getByRole("button", {
            name: "Change requests 1",
            exact: true,
        });
        await expect(inbox).toHaveAccessibleDescription("1 to review");
        await inbox.click();
        await expect(page.getByText(/Former member/)).toBeVisible();
        await expect(page.getByText("Configuration 31")).toHaveCount(0);
        await expect(
            page.locator(".proposal-energy").filter({ hasText: "0.750 MWh" }),
        ).toBeVisible();
        const detail = page.locator(".inbox-detail");
        await expect(
            detail.getByText(
                "This value is more than the plant can produce. Check the unit.",
            ),
        ).toBeVisible();
        await detail.getByText("Meter readings", { exact: true }).click();
        await expect(detail.locator("details li")).toHaveText(
            "9 Nov, 08:00 (UTC+3) – 9 Nov, 09:00 (UTC+3): 1.000\xa0MWh",
        );
        await expect(detail.getByText("0.5 MWh", { exact: true })).toHaveCount(
            0,
        );
        await expect(
            detail.getByRole("button", { name: "Reject", exact: true }),
        ).toBeVisible();
        await expect(
            detail.getByRole("button", {
                name: "Refresh details",
                exact: true,
            }),
        ).toHaveCount(0);
        await detail
            .getByRole("button", { name: "Approve", exact: true })
            .click();
        await expect(
            detail.getByRole("button", { name: "Approve" }),
        ).toBeDisabled();
        await detail
            .getByRole("button", { name: "Refresh details", exact: true })
            .click();
        await expect(
            detail.getByRole("button", { name: "Approve" }),
        ).toBeEnabled();
        await expect(inbox).toBeVisible();
        await expect(inbox).toHaveAccessibleDescription("1 to review");
        await page.evaluate(() => window.scrollTo(0, 0));
        await page.screenshot({
            path: testInfo.outputPath("inbox-admin-320.png"),
            fullPage: true,
        });
        expect(await accessibilityViolations(page, "main")).toEqual([]);
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(320);
        await detail.getByRole("button", { name: "Approve" }).click();
        await expect(
            page.getByRole("button", { name: "Change requests", exact: true }),
        ).toBeVisible();
        await expect(page.getByText("Approved", { exact: true })).toBeVisible();
        await expect(page.locator(".inbox-card")).toHaveCount(0);
        await expect(
            page.getByText("Approved", { exact: true }).locator(".."),
        ).toBeFocused();
        await page
            .getByRole("button", { name: "History", exact: true })
            .click();
        await page.getByRole("button", { name: "Review", exact: true }).click();
        await expect(
            page.getByRole("heading", {
                name: "Value at decision",
                exact: true,
            }),
        ).toBeVisible();
    });
});

for (const [
    label,
    starts_at,
    ends_at,
    replacement,
    revert_effective,
    lines,
    absent,
] of [
    [
        "earlier entered value",
        "2026-11-09T05:00:00Z",
        "2026-11-09T06:00:00Z",
        { ...reading, energy_mwh: 2, source_kind: "manual" },
        {
            intervals: [
                {
                    starts_at: "2026-11-09T05:00:00Z",
                    ends_at: "2026-11-09T06:00:00Z",
                    energy_mwh: 2,
                    quality: "valid",
                    source_kind: "earlier_entered",
                    provisional: false,
                },
            ],
            token: "v1:earlier-2",
        },
        [
            "Remove entered value",
            "When removed, the value entered earlier applies: 2.000\u00a0MWh.",
        ],
        [/Use meter reading/, /meter reading applies/],
    ],
    [
        "the meter reading",
        "2026-11-09T05:00:00Z",
        "2026-11-09T06:00:00Z",
        { ...reading, energy_mwh: 0, source_kind: "settlement_injection" },
        {
            intervals: [
                {
                    starts_at: "2026-11-09T05:00:00Z",
                    ends_at: "2026-11-09T06:00:00Z",
                    energy_mwh: 0,
                    quality: "valid",
                    source_kind: "meter",
                    provisional: false,
                },
            ],
            token: "v1:meter-0",
        },
        [
            "Remove entered value",
            "When removed, the meter reading applies: 0.000\u00a0MWh.",
        ],
        [/Use meter reading/, /value entered earlier/],
    ],
    [
        "no value",
        "2026-11-09T05:00:00Z",
        "2026-11-09T06:00:00Z",
        null,
        { intervals: [], token: "v1:empty" },
        [
            "Remove entered value",
            "When removed, no value remains for this interval.",
        ],
        [/Use meter reading/, /applies:/],
    ],
    [
        "wider meter reading for a half-hour correction",
        "2026-11-09T07:00:00Z",
        "2026-11-09T07:30:00Z",
        null,
        {
            intervals: [
                {
                    starts_at: "2026-11-09T07:00:00Z",
                    ends_at: "2026-11-09T08:00:00Z",
                    energy_mwh: 3,
                    quality: "valid",
                    source_kind: "meter",
                    provisional: false,
                },
            ],
            token: "v1:wider-meter-3",
        },
        [
            "Remove entered value",
            "When removed, the meter reading for 10:00–11:00 applies: 3.000\u00a0MWh.",
            "10:00–11:00",
            "3.000\u00a0MWh",
        ],
        ["No value", "When removed, no value remains for this interval."],
    ],
    [
        "multiple meter readings for an offset correction",
        "2026-11-09T06:30:00Z",
        "2026-11-09T07:30:00Z",
        null,
        {
            intervals: [
                {
                    starts_at: "2026-11-09T06:00:00Z",
                    ends_at: "2026-11-09T07:00:00Z",
                    energy_mwh: 3,
                    quality: "valid",
                    source_kind: "meter",
                    provisional: false,
                },
                {
                    starts_at: "2026-11-09T07:00:00Z",
                    ends_at: "2026-11-09T08:00:00Z",
                    energy_mwh: 4,
                    quality: "valid",
                    source_kind: "meter",
                    provisional: false,
                },
            ],
            token: "v1:offset-two",
        },
        [
            "Remove entered value",
            "When removed, these values apply: 09:00–10:00 (meter reading: 3.000\u00a0MWh); 10:00–11:00 (meter reading: 4.000\u00a0MWh).",
            "09:00–10:00",
            "3.000\u00a0MWh",
            "10:00–11:00",
            "4.000\u00a0MWh",
        ],
        ["No value", "When removed, no value remains for this interval."],
    ],
    [
        "partial earlier entered value",
        "2026-11-09T08:00:00Z",
        "2026-11-09T09:00:00Z",
        null,
        {
            intervals: [
                {
                    starts_at: "2026-11-09T08:00:00Z",
                    ends_at: "2026-11-09T08:30:00Z",
                    energy_mwh: 1.5,
                    quality: "valid",
                    source_kind: "earlier_entered",
                    provisional: false,
                },
            ],
            token: "v1:partial-earlier",
        },
        [
            "Remove entered value",
            "When removed, the value entered earlier for 11:00–11:30 applies: 1.500\u00a0MWh.",
            "11:00–11:30",
            "1.500\u00a0MWh",
        ],
        ["No value", "When removed, no value remains for this interval."],
    ],
] as const)
    test(`a revert in the inbox says what the interval will hold: ${label}`, async ({
        page,
    }) => {
        await mockApi(page);
        const item = {
            ...proposal(),
            production_items: [
                {
                    ...proposal().production_items[0],
                    starts_at,
                    ends_at,
                    action: "revert",
                    expected_revision_id: 4,
                    proposed: replacement,
                    revert_effective,
                    energy_mwh: null,
                },
            ],
        };
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({
                json: paged([
                    {
                        id: 1,
                        name: "Workspace",
                        role: "admin",
                        pending_review_count: 1,
                        unread_outcome_count: 0,
                    },
                ]),
            }),
        );
        await page.route("**/change-requests/?*", (route) =>
            route.fulfill({ json: paged([item]) }),
        );
        await page.route("**/change-requests/1/", (route) =>
            route.fulfill({ json: item }),
        );
        await page.goto("/app/w/1/inbox/");
        const row = page.locator(".inbox-detail .proposal-comparison");
        for (const line of lines)
            await expect(row.getByText(line, { exact: true })).toBeVisible();
        for (const line of absent)
            await expect(
                typeof line === "string"
                    ? row.getByText(line, { exact: true })
                    : row.getByText(line),
            ).toHaveCount(0);
    });

test("Turkish inbox shows all three post-undo outcomes for a member revert proposal", async ({
    page,
}) => {
    const account = await mockApi(page);
    account.current = accountWith({ language_preference: "tr" });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "tr" },
        }),
    );
    const base = proposal().production_items[0]!;
    const item = {
        ...proposal(),
        item_count: 4,
        production_items: [
            {
                ...base,
                id: 1,
                starts_at: "2026-11-09T05:00:00Z",
                ends_at: "2026-11-09T06:00:00Z",
                action: "revert",
                expected_revision_id: 4,
                proposed: { ...reading, energy_mwh: 2, source_kind: "manual" },
                revert_effective: {
                    intervals: [
                        {
                            starts_at: "2026-11-09T05:00:00Z",
                            ends_at: "2026-11-09T06:00:00Z",
                            energy_mwh: 2,
                            quality: "valid",
                            source_kind: "earlier_entered",
                            provisional: false,
                        },
                    ],
                    token: "v1:earlier-2",
                },
                energy_mwh: null,
            },
            {
                ...base,
                id: 2,
                starts_at: "2026-11-09T06:00:00Z",
                ends_at: "2026-11-09T07:00:00Z",
                action: "revert",
                expected_revision_id: 5,
                proposed: {
                    ...reading,
                    energy_mwh: 3,
                    source_kind: "settlement_injection",
                },
                revert_effective: {
                    intervals: [
                        {
                            starts_at: "2026-11-09T06:00:00Z",
                            ends_at: "2026-11-09T07:00:00Z",
                            energy_mwh: 3,
                            quality: "valid",
                            source_kind: "meter",
                            provisional: false,
                        },
                    ],
                    token: "v1:meter-3",
                },
                energy_mwh: null,
            },
            {
                ...base,
                id: 3,
                starts_at: "2026-11-09T07:00:00Z",
                ends_at: "2026-11-09T08:00:00Z",
                action: "revert",
                expected_revision_id: 6,
                proposed: null,
                revert_effective: { intervals: [], token: "v1:empty" },
                energy_mwh: null,
            },
            {
                ...base,
                id: 4,
                starts_at: "2026-11-09T10:30:00Z",
                ends_at: "2026-11-09T11:30:00Z",
                action: "revert",
                expected_revision_id: 7,
                proposed: null,
                revert_effective: {
                    intervals: [
                        {
                            starts_at: "2026-11-09T10:00:00Z",
                            ends_at: "2026-11-09T11:00:00Z",
                            energy_mwh: 1,
                            quality: "valid",
                            source_kind: "meter",
                            provisional: false,
                        },
                        {
                            starts_at: "2026-11-09T11:00:00Z",
                            ends_at: "2026-11-09T12:00:00Z",
                            energy_mwh: 2,
                            quality: "valid",
                            source_kind: "meter",
                            provisional: false,
                        },
                    ],
                    token: "v1:tr-offset",
                },
                energy_mwh: null,
            },
        ],
    };
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                {
                    id: 1,
                    name: "Workspace",
                    role: "admin",
                    pending_review_count: 1,
                    unread_outcome_count: 0,
                },
            ]),
        }),
    );
    await page.route("**/change-requests/?*", (route) =>
        route.fulfill({ json: paged([item]) }),
    );
    await page.route("**/change-requests/1/", (route) =>
        route.fulfill({ json: item }),
    );
    await page.goto("/app/w/1/inbox/");
    const comparisons = page.locator(".inbox-detail .proposal-comparison");
    await expect(comparisons).toHaveCount(4);
    await expect(
        comparisons
            .nth(0)
            .getByText(
                "Kaldırılınca daha önce girilen değer geçerli olur: 2,000\u00a0MWh.",
                { exact: true },
            ),
    ).toBeVisible();
    await expect(
        comparisons
            .nth(1)
            .getByText(
                "Kaldırılınca sayaç değeri geçerli olur: 3,000\u00a0MWh.",
                {
                    exact: true,
                },
            ),
    ).toBeVisible();
    await expect(
        comparisons
            .nth(2)
            .getByText("Kaldırılınca bu aralık için değer kalmaz.", {
                exact: true,
            }),
    ).toBeVisible();
    await expect(
        comparisons
            .nth(3)
            .getByText(
                "Kaldırılınca şu değerler geçerli olur: 13:00–14:00 (sayaç değeri: 1,000\u00a0MWh); 14:00–15:00 (sayaç değeri: 2,000\u00a0MWh).",
                { exact: true },
            ),
    ).toBeVisible();
    await expect(
        comparisons.nth(3).getByText("Değer yok", { exact: true }),
    ).toHaveCount(0);
    await expect(page.getByText(/Sayaç değerini kullan/)).toHaveCount(0);
});

test("Turkish member can withdraw and an opened outcome is marked read at 320px", async ({
    page,
}, testInfo) => {
    await member(page, "tr");
    await page.setViewportSize({ width: 320, height: 844 });
    let item = {
        ...proposal(),
        proposed_by: { name: "solar.user" },
        can_review: false,
        can_withdraw: true,
        unread: false,
    };
    let seen = 0;
    let unread = 1;
    let outcome = {
        ...proposal(2),
        proposed_by: { name: "solar.user" },
        status: "approved",
        can_review: false,
        can_withdraw: false,
        unread: true,
    };
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                {
                    id: 1,
                    name: "Workspace",
                    role: "viewer",
                    pending_review_count: null,
                    unread_outcome_count: unread,
                },
            ]),
        }),
    );
    await page.route("**/change-requests/?*", (route) => {
        expect(new URL(route.request().url()).searchParams.get("scope")).toBe(
            "mine",
        );
        return route.fulfill({ json: paged([item, outcome]) });
    });
    await page.route("**/change-requests/1/", (route) =>
        route.fulfill({ json: item }),
    );
    await page.route("**/change-requests/2/", (route) =>
        route.fulfill({ json: outcome }),
    );
    await page.route("**/change-requests/1/withdraw/", (route) => {
        item = {
            ...item,
            status: "withdrawn",
            can_withdraw: false,
            unread: false,
        };
        return route.fulfill({ json: item });
    });
    await page.route("**/change-requests/2/seen/", (route) => {
        seen++;
        outcome = { ...outcome, unread: false };
        unread = 0;
        return route.fulfill({ json: outcome });
    });
    await page.goto("/app/");
    const inbox = page.getByRole("button", {
        name: "Değişiklik talepleri 1",
        exact: true,
    });
    await expect(inbox).toHaveAccessibleDescription("1 okunmamış");
    await inbox.click();
    await page
        .getByRole("button", { name: "İncele", exact: true })
        .first()
        .click();
    await expect(page.getByRole("button", { name: "Onayla" })).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Listeyi yenile", exact: true }),
    ).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Ayrıntıları yenile", exact: true }),
    ).toHaveCount(0);
    for (const removed of [
        "Yapılandırma 31",
        "Başvuruyu değiştirmek için geri çekip yeniden gönderin.",
    ])
        await expect(page.getByText(removed)).toHaveCount(0);
    await page
        .getByRole("button", {
            name: "Değişiklik talebini geri çek",
            exact: true,
        })
        .click();
    await expect(
        page.getByRole("status").filter({ hasText: /^Geri çekildi$/ }),
    ).toBeVisible();
    await expect(inbox).toBeVisible();
    await expect(inbox).toHaveAccessibleDescription("1 okunmamış");
    expect(seen).toBe(0);
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.screenshot({
        path: testInfo.outputPath("inbox-member-tr-320.png"),
        fullPage: true,
    });
    await page
        .locator(".inbox-card")
        .filter({ hasText: "Onaylandı" })
        .getByRole("button", { name: "İncele", exact: true })
        .click();
    await expect(
        page.getByRole("button", { name: "Değişiklik talepleri", exact: true }),
    ).toBeVisible();
    expect(seen).toBe(1);
});

function decidedOwnRequest() {
    return {
        ...proposal(2),
        proposed_by: { name: "solar.user" },
        status: "rejected",
        decision_reason: "Meter reading differs",
        can_review: false,
        can_withdraw: false,
        unread: true,
    };
}

async function memberWithOutcome(page: Page, seen: () => number) {
    await member(page);
    let outcome = decidedOwnRequest();
    let unread = 1;
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow(
                    { id: 1, name: "Workspace", role: "viewer" },
                    { unread_outcome_count: unread },
                ),
            ]),
        }),
    );
    await page.route("**/change-requests/?*", (route) =>
        route.fulfill({ json: paged([outcome]) }),
    );
    await page.route("**/change-requests/2/", (route) =>
        route.fulfill({ json: outcome }),
    );
    await page.route("**/change-requests/2/seen/", async (route) => {
        expect(route.request().method()).toBe("POST");
        const status = seen();
        if (status === 200) {
            outcome = { ...outcome, unread: false };
            unread = 0;
            return route.fulfill({ json: outcome });
        }
        return route.fulfill({
            status,
            json: errorBody("server_error", "Server error."),
        });
    });
}

test("opening one's own decided request marks it read once", async ({
    page,
}) => {
    let posts = 0;
    await memberWithOutcome(page, () => {
        posts++;
        return 200;
    });
    await page.goto("/app/");
    const inbox = page.getByRole("button", {
        name: "Change requests 1",
        exact: true,
    });
    await expect(inbox).toHaveAccessibleDescription("1 unread");
    await inbox.click();
    const card = page.locator(".inbox-card").filter({ hasText: "Rejected" });
    await card.getByRole("button", { name: "Review" }).click();

    await expect(
        page.getByRole("button", { name: "Change requests", exact: true }),
    ).toBeVisible();
    await expect(card.getByText("Meter reading differs")).toBeVisible();
    await expect(card.getByRole("heading", { name: "Review" })).toBeFocused();
    await expect(card.getByText("Unread", { exact: true })).toHaveCount(0);
    await card.getByRole("button", { name: "Close", exact: true }).click();
    await card.getByRole("button", { name: "Review" }).click();
    await expect(card.getByText("Meter reading differs")).toBeVisible();
    expect(posts).toBe(1);
});

test("a failed read receipt keeps the decided request readable", async ({
    page,
}) => {
    let posts = 0;
    await memberWithOutcome(page, () => {
        posts++;
        return 500;
    });
    await page.goto("/app/w/1/inbox/");
    const card = page.locator(".inbox-card").filter({ hasText: "Rejected" });
    await card.getByRole("button", { name: "Review" }).click();

    await expect(card.getByText("Meter reading differs")).toBeVisible();
    await expect(
        card.getByRole("button", { name: "Mark as read", exact: true }),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Change requests 1", exact: true }),
    ).toHaveAccessibleDescription("1 unread");
    expect(posts).toBe(1);
});

test("inbox loads bounded pages and requires an explicit rejection reason", async ({
    page,
}) => {
    await mockApi(page);
    const requests: string[] = [];
    let rejected = false;
    let rejection: unknown;
    const values = {
        kind: "grid",
        title: "Grid unavailable",
        notes: "",
        starts_at: "2026-11-09T08:00:00Z",
        ends_at: null,
        effect: "plant_stopped",
        stations_out: [],
        available_dc_mw: null,
    };
    const item = () => ({
        ...proposal(2),
        kind: "incident",
        production_items: [],
        status: rejected ? "rejected" : "pending",
        can_review: !rejected,
        decision_reason: rejected ? "Please verify the start time" : "",
        conflict: {
            code: "request_conflict",
            message:
                "The plant's technical details changed after this change request was sent, so it cannot be approved.",
        },
        incident: {
            action: "create",
            incident_id: null,
            expected_revision: null,
            values,
            ends_at: null,
            before: null,
            applied_revision_id: null,
        },
    });
    await page.route("**/change-requests/?*", (route) => {
        const url = new URL(route.request().url());
        const scope = url.searchParams.get("scope")!;
        const pageNumber = url.searchParams.get("page")!;
        requests.push(`${scope}:${pageNumber}`);
        const base = `/api/tenants/1/change-requests/?scope=${scope}`;
        return route.fulfill({
            json: {
                count: 51,
                next: pageNumber === "1" ? `${base}&page=2` : null,
                previous: pageNumber === "2" ? `${base}&page=1` : null,
                results:
                    pageNumber === "1"
                        ? [{ ...proposal(), plant_name: "First page plant" }]
                        : [item()],
            },
        });
    });
    await page.route("**/change-requests/2/", (route) =>
        route.fulfill({ json: item() }),
    );
    await page.route("**/change-requests/2/reject/", (route) => {
        rejection = route.request().postDataJSON();
        rejected = true;
        return route.fulfill({ json: item() });
    });
    await page.goto("/app/");
    await page
        .getByRole("button", { name: "Change requests", exact: true })
        .click();
    await expect(
        page.getByText("First page plant", { exact: true }),
    ).toBeVisible();
    expect(new Set(requests)).toEqual(new Set(["pending:1"]));
    await page.getByRole("button", { name: "Next", exact: true }).click();
    await expect(
        page.getByText("First page plant", { exact: true }),
    ).toHaveCount(0);
    await page.getByRole("button", { name: "Review", exact: true }).click();
    await expect(
        page.getByText(
            "Approving this ongoing outage changes the forecasts at once.",
        ),
    ).toBeVisible();
    const detail = page.locator(".inbox-detail");
    await expect(
        detail.getByRole("button", { name: "Approve", exact: true }),
    ).toBeDisabled();
    await detail.getByRole("button", { name: "Reject", exact: true }).click();
    expect(rejection).toBeUndefined();
    await detail
        .getByLabel("Reason for rejection")
        .fill(" Please verify the start time ");
    await detail
        .getByRole("button", { name: "Send rejection", exact: true })
        .click();
    await expect(
        page.getByRole("status").filter({ hasText: /^Rejected$/ }),
    ).toBeVisible();
    expect(rejection).toEqual({ reason: "Please verify the start time" });
    await page.getByRole("button", { name: "History", exact: true }).click();
    await expect(
        page.getByText("First page plant", { exact: true }),
    ).toBeVisible();
    expect(requests).toContain("pending:2");
    expect(requests).toContain("history:1");
    expect(requests).not.toContain("history:2");
});

for (const [language, words] of [
    [
        "en",
        {
            title: "New outage · Inverter",
            state: "Rejected",
            decision: "Decision: The start is wrong",
            review: "Review",
            facts: ["Type", "Effect"],
            tabs: ["Waiting for approval", "History"],
            approve: "Approve",
            reject: "Reject",
            reason: "Reason for rejection",
        },
    ],
    [
        "tr",
        {
            title: "Yeni kesinti · İnverter",
            state: "Reddedildi",
            decision: "Karar: The start is wrong",
            review: "İncele",
            facts: ["Tür", "Etki"],
            tabs: ["Onay bekliyor", "Geçmiş"],
            approve: "Onayla",
            reject: "Reddet",
            reason: "Ret gerekçesi",
        },
    ],
] as const) {
    const request = (status: "pending" | "rejected", can_review: boolean) => ({
        ...proposal(),
        kind: "incident" as const,
        status,
        can_review,
        can_withdraw: false,
        decision_reason: status === "rejected" ? "The start is wrong" : "",
        period_start: "2026-11-09T08:00:00Z",
        period_end: "2026-11-09T10:00:00Z",
        incident_action: "create" as const,
        incident_title: "",
        incident_kind: "inverter" as const,
        production_items: [],
        incident: {
            action: "create" as const,
            incident_id: null,
            before: null,
            ends_at: null,
            values: {
                title: "",
                kind: "inverter" as const,
                starts_at: "2026-11-09T08:00:00Z",
                ends_at: "2026-11-09T10:00:00Z",
                effect: "plant_stopped" as const,
                stations_out: [],
                available_dc_mw: null,
                notes: "",
            },
        },
    });

    test(`a member reads the state and the decision of a refused report once in ${language}`, async ({
        page,
    }) => {
        await member(page, language);
        await page.setViewportSize({ width: 390, height: 844 });
        const refused = request("rejected", false);
        await page.route("**/change-requests/?*", (route) =>
            route.fulfill({ json: paged([refused]) }),
        );
        await page.route(`**/change-requests/${refused.id}/`, (route) =>
            route.fulfill({ json: refused }),
        );
        await page.goto("/app/w/1/inbox/");
        const card = page.locator(".inbox-card");
        await expect(
            card.getByRole("heading", { name: words.title, level: 2 }),
        ).toBeVisible();
        await expect(card.locator(".tag")).toHaveText(words.state);
        await expect(card).toContainText("11:00–13:00");
        await expect(card.getByText(words.decision)).toHaveCount(1);
        await expect(page.locator(".inbox-filters")).toHaveCount(0);
        await card.getByRole("button", { name: words.review }).click();
        await expect(card.locator("dt")).toHaveText([...words.facts]);
        await expect(card.getByText(words.decision)).toHaveCount(1);
    });

    test(`an administrator approves or opens the reason to refuse, side by side, in ${language}`, async ({
        page,
    }) => {
        const account = await mockApi(page);
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language },
            }),
        );
        await page.setViewportSize({ width: 390, height: 844 });
        const waiting = request("pending", true);
        await page.route("**/change-requests/?*", (route) =>
            route.fulfill({ json: paged([waiting]) }),
        );
        await page.route(`**/change-requests/${waiting.id}/`, (route) =>
            route.fulfill({ json: waiting }),
        );
        await page.goto("/app/w/1/inbox/");
        await expect(
            page.locator(".inbox-filters").getByRole("button"),
        ).toHaveText([...words.tabs]);
        const [approve, reject] = [words.approve, words.reject].map((name) =>
            page.getByRole("button", { name, exact: true }),
        );
        await expect(approve!).toBeVisible();
        expect((await approve!.boundingBox())!.y).toBe(
            (await reject!.boundingBox())!.y,
        );
        const reason = page.getByLabel(words.reason);
        await expect(reason).toBeHidden();
        await reject!.click();
        await expect(reason).toBeFocused();
        await reason.fill("The start is wrong");
        await reject!.click();
        await expect(reason).toBeHidden();
        await reject!.click();
        await expect(reason).toHaveValue("The start is wrong");
        expect(await accessibilityViolations(page)).toEqual([]);
    });
}

const partialWords = {
    en: {
        inbox: "Change requests",
        details: "Review",
        notice: "Approving this outage updates the forecasts for the days it covers.",
        immediate:
            "Approving this ongoing outage changes the forecasts at once.",
        effect: "Effect",
        stations: "Stations out",
        panels: "Panel capacity still in service (MWp)",
        value: (before: string, after: string) => `${before} → ${after}`,
        stationsOut: "Inverter stations out",
        reducedPanels: "Some panels out",
    },
    tr: {
        inbox: "Değişiklik talepleri",
        details: "İncele",
        notice: "Bu kesintiyi onaylarsanız kapsadığı günlerin tahminleri güncellenir.",
        immediate:
            "Devam eden bu kesintiyi onaylarsanız tahminler hemen değişir.",
        effect: "Etki",
        stations: "Devre dışı istasyonlar",
        panels: "Devrede kalan panel gücü (MWp)",
        value: (before: string, after: string) => `${before} → ${after}`,
        stationsOut: "İnverter istasyonları devre dışı",
        reducedPanels: "Panellerin bir kısmı devre dışı",
    },
};

const partialBefore = {
    kind: "inverter",
    title: "Stations tripped",
    notes: "",
    starts_at: "2026-11-02T21:00:00Z",
    ends_at: null,
};

for (const language of ["en", "tr"] as const)
    for (const { name, before, values, shown, hidden } of [
        {
            name: "stations",
            before: {
                ...partialBefore,
                effect: "stations_out",
                stations_out: [10],
                available_dc_mw: null,
            },
            values: { stations_out: [10, 12] },
            shown: (words: (typeof partialWords)["en"]): [string, string][] => [
                [words.stations, words.value("10", "10, 12")],
            ],
            hidden: (words: (typeof partialWords)["en"]) => words.panels,
        },
        {
            name: "panels",
            before: {
                ...partialBefore,
                effect: "reduced_capacity",
                stations_out: [],
                available_dc_mw: 120,
            },
            values: { available_dc_mw: 80 },
            shown: (words: (typeof partialWords)["en"]): [string, string][] => [
                [words.panels, words.value("120", "80")],
            ],
            hidden: (words: (typeof partialWords)["en"]) => words.stations,
        },
    ])
        test(`the inbox compares a ${name} proposal only on the rows its effect uses and says when it changes the forecasts in ${language}`, async ({
            page,
        }) => {
            const words = partialWords[language];
            const account = await mockApi(page);
            await page.route("**/api/session/", (route) =>
                route.fulfill({
                    json: { ...sessionIdentity(account.current), language },
                }),
            );
            const item = {
                ...proposal(3),
                kind: "incident",
                production_items: [],
                status: "pending",
                can_review: true,
                decision_reason: "",
                conflict: null,
                incident: {
                    action: "update",
                    incident_id: 4,
                    expected_revision: 1,
                    values: { ...before, ...values },
                    ends_at: null,
                    before,
                    applied_revision_id: null,
                },
            };
            await page.route("**/change-requests/?*", (route) =>
                route.fulfill({ json: paged([item]) }),
            );
            await page.route("**/change-requests/3/", (route) =>
                route.fulfill({ json: item }),
            );
            await page.goto("/app/");
            await page
                .getByRole("button", { name: words.inbox, exact: true })
                .click();
            await expect(
                page.getByText(words.notice, { exact: true }),
            ).toBeVisible();
            await expect(page.getByText(words.immediate)).toHaveCount(0);
            const row = (label: string) =>
                page
                    .locator(".incident-proposal-values > div")
                    .filter({ has: page.getByText(label, { exact: true }) });
            for (const [label, text] of shown(words))
                await expect(row(label).locator("dd")).toHaveText(text);
            await expect(row(hidden(words))).toHaveCount(0);
        });

test("workspace and current role changes clear review controls and previous tenant data", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-11-10T12:00:00Z") });
    await mockApi(page);
    let role = "admin";
    const scopes: string[] = [];
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                {
                    id: 1,
                    name: "One",
                    role,
                    pending_review_count: role === "admin" ? 1 : null,
                    unread_outcome_count: 0,
                },
                {
                    id: 2,
                    name: "Two",
                    role: "viewer",
                    pending_review_count: null,
                    unread_outcome_count: 0,
                },
            ]),
        }),
    );
    await page.route("**/change-requests/?*", (route) => {
        const url = new URL(route.request().url());
        scopes.push(url.searchParams.get("scope")!);
        return route.fulfill({
            json: paged(
                url.pathname.includes("/tenants/2/")
                    ? []
                    : [{ ...proposal(), can_review: role === "admin" }],
            ),
        });
    });
    await page.route("**/change-requests/1/", (route) =>
        route.fulfill({
            json: { ...proposal(), can_review: role === "admin" },
        }),
    );
    await page.goto("/app/");
    const inbox = page.getByRole("button", {
        name: "Change requests 1",
        exact: true,
    });
    await expect(inbox).toHaveAccessibleDescription("1 to review");
    await inbox.click();
    await expect(
        page.getByRole("button", { name: "Approve", exact: true }),
    ).toBeVisible();
    role = "viewer";
    await page.clock.runFor(120_001);
    await expect(
        page.getByRole("button", { name: "Approve", exact: true }),
    ).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "History", exact: true }),
    ).toHaveCount(0);
    await expect.poll(() => scopes.at(-1)).toBe("mine");
    await page
        .getByRole("combobox", { name: "Workspace", exact: true })
        .selectOption("2");
    await expect(page.getByText("East array", { exact: true })).toHaveCount(0);
    await expect(
        page.getByText("No change requests.", { exact: true }),
    ).toBeVisible();
});

for (const removal of ["decision", "concurrent"] as const) {
    test(`the final pending page remains navigable after ${removal} removal`, async ({
        page,
    }) => {
        if (removal === "concurrent")
            await page.clock.install({
                time: new Date("2026-11-10T12:00:00Z"),
            });
        await mockApi(page);
        let finalPending = true;
        let invalidPageRequests = 0;
        const firstPage = Array.from({ length: 50 }, (_, index) => ({
            ...proposal(100 + index),
            plant_name:
                index === 0 ? "First page plant" : `Other plant ${index}`,
        }));
        await page.route("**/change-requests/?*", (route) => {
            const second =
                new URL(route.request().url()).searchParams.get("page") === "2";
            if (second && !finalPending) {
                invalidPageRequests++;
                return route.fulfill({
                    status: 404,
                    json: errorBody("not_found", "Invalid page."),
                });
            }
            return route.fulfill({
                json: {
                    count: finalPending ? 51 : 50,
                    next:
                        !second && finalPending
                            ? "/api/tenants/1/change-requests/?scope=pending&page=2"
                            : null,
                    previous: second
                        ? "/api/tenants/1/change-requests/?scope=pending&page=1"
                        : null,
                    results: second ? [proposal(2)] : firstPage,
                },
            });
        });
        await page.route("**/change-requests/2/", (route) =>
            route.fulfill({ json: proposal(2) }),
        );
        await page.route("**/change-requests/2/approve/", (route) => {
            finalPending = false;
            return route.fulfill({
                json: { ...proposal(2), status: "approved", can_review: false },
            });
        });
        await page.goto("/app/");
        await page
            .getByRole("button", { name: "Change requests", exact: true })
            .click();
        await page.getByRole("button", { name: "Next", exact: true }).click();
        await expect(page.getByText("Page 2", { exact: true })).toBeVisible();
        await expect(page.getByRole("article")).toHaveCount(1);
        if (removal === "decision") {
            await page
                .getByRole("button", { name: "Review", exact: true })
                .click();
            await page
                .getByRole("button", { name: "Approve", exact: true })
                .click();
            await expect(
                page.getByText("First page plant", { exact: true }),
            ).toBeVisible();
            await expect(
                page.getByText("Approved", { exact: true }).locator(".."),
            ).toBeFocused();
            expect(invalidPageRequests).toBe(0);
        } else {
            finalPending = false;
            await page.clock.runFor(30_000);
            await expect(
                page.getByText("Invalid page.", { exact: true }),
            ).toBeVisible();
            await page
                .getByRole("button", { name: "Previous", exact: true })
                .click();
            await expect(
                page.getByText("First page plant", { exact: true }),
            ).toBeVisible();
            expect(invalidPageRequests).toBe(1);
        }
    });
}

test("a poll that was already reading cannot bring a decided request back to the first page", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-11-10T12:00:00Z") });
    await mockApi(page);
    let decided = false;
    let holding = false;
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
        release = resolve;
    });
    let reading!: () => void;
    const held = new Promise<void>((resolve) => {
        reading = resolve;
    });
    await page.route("**/change-requests/?*", async (route) => {
        const answer = paged(decided ? [] : [proposal(1)]);
        if (holding) {
            holding = false;
            reading();
            await gate;
        }
        await route.fulfill({ json: answer }).catch(() => {});
    });
    await page.route("**/change-requests/1/", (route) =>
        route.fulfill({ json: proposal(1) }),
    );
    await page.route("**/change-requests/1/approve/", (route) => {
        decided = true;
        return route.fulfill({
            json: { ...proposal(1), status: "approved", can_review: false },
        });
    });
    await page.goto("/app/");
    await page.getByRole("button", { name: /^Change requests/ }).click();
    await expect(
        page.getByRole("button", { name: "Approve", exact: true }),
    ).toBeVisible();
    holding = true;
    await page.clock.runFor(30_000);
    await held;
    await page.getByRole("button", { name: "Approve", exact: true }).click();
    await expect(
        page.getByRole("status").filter({ hasText: /^Approved$/ }),
    ).toBeVisible();
    release();
    await expect(
        page.getByText("No change requests.", { exact: true }),
    ).toBeVisible();
    await expect(page.locator(".inbox-card")).toHaveCount(0);
});

for (const { pending, unread, language, role, label, total, description } of [
    {
        pending: 2,
        unread: 0,
        language: "en",
        role: "admin",
        label: "Change requests",
        total: 2,
        description: "2 to review",
    },
    {
        pending: 0,
        unread: 3,
        language: "en",
        role: "admin",
        label: "Change requests",
        total: 3,
        description: "3 unread",
    },
    {
        pending: 1,
        unread: 2,
        language: "en",
        role: "admin",
        label: "Change requests",
        total: 3,
        description: "2 unread, 1 to review",
    },
    {
        pending: 1,
        unread: 2,
        language: "tr",
        role: "admin",
        label: "Değişiklik talepleri",
        total: 3,
        description: "2 okunmamış, 1 onay bekleyen",
    },
    {
        pending: null,
        unread: 1,
        language: "en",
        role: "viewer",
        label: "Change requests",
        total: 1,
        description: "1 unread",
    },
    {
        pending: null,
        unread: 1,
        language: "tr",
        role: "viewer",
        label: "Değişiklik talepleri",
        total: 1,
        description: "1 okunmamış",
    },
    {
        pending: 0,
        unread: 0,
        language: "en",
        role: "admin",
        label: "Change requests",
        total: 0,
        description: "",
    },
    {
        pending: null,
        unread: 0,
        language: "tr",
        role: "viewer",
        label: "Değişiklik talepleri",
        total: 0,
        description: "",
    },
] as const)
    test(`the ${role} Inbox shows ${total} items with a matching name and separate breakdown in ${language} (${pending} pending, ${unread} unread)`, async ({
        page,
    }) => {
        const account = await mockApi(page);
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language },
            }),
        );
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({
                json: paged([
                    tenantRow(
                        { id: 1, name: "Workspace", role },
                        {
                            pending_review_count: pending,
                            unread_outcome_count: unread,
                        },
                    ),
                ]),
            }),
        );
        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto("/app/w/1/");
        const inbox = page.getByRole("button", {
            name: new RegExp(`^${label}`),
        });
        const name = total ? `${label} ${total}` : label;
        await expect(inbox).toBeVisible();
        const badge = inbox.locator(".inbox-badge");
        if (total) {
            await expect(badge).toBeVisible();
            await expect(badge).toHaveText(String(total));
        } else await expect(badge).toHaveCount(0);
        expect
            .soft((await inbox.innerText()).replace(/\s+/g, " ").trim())
            .toBe(name);
        await expect.soft(inbox).toHaveAccessibleName(name);
        await expect.soft(inbox).toHaveAccessibleDescription(description);
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(390);
        if (role === "viewer" ? total === 1 : pending === 1 && unread === 2)
            expect(await accessibilityViolations(page)).toEqual([]);
        await inbox.click();
        await expect(page).toHaveURL("/app/w/1/inbox/");
        await expect(
            page.getByRole("heading", { name: label, level: 1, exact: true }),
        ).toBeVisible();
    });

async function expectOriginalCase(text: Locator, expected: string) {
    await expect(text).toBeVisible();
    expect.soft(await text.innerText()).toBe(expected);
    expect
        .soft(
            await text.evaluate(
                (element) => getComputedStyle(element).textTransform,
            ),
        )
        .toBe("none");
}

async function detailLayout(detail: Locator) {
    return detail.evaluate((element) => {
        const panel = element.parentElement!;
        const panelStyle = getComputedStyle(panel);
        const style = getComputedStyle(element);
        const detailTop = element.getBoundingClientRect().top;
        const panelInset =
            parseFloat(panelStyle.paddingTop) +
            parseFloat(panelStyle.borderTopWidth);
        const previous = element.previousElementSibling;
        return {
            divider: parseFloat(style.borderTopWidth),
            margin: parseFloat(style.marginTop),
            padding: parseFloat(style.paddingTop),
            panelInset,
            panelOffset: detailTop - panel.getBoundingClientRect().top,
            precedingGap: previous
                ? detailTop - previous.getBoundingClientRect().bottom
                : null,
            pageWidth: document.documentElement.scrollWidth,
        };
    });
}

for (const language of ["en", "tr"] as const) {
    const core = language === "en" ? enCore : trCore;
    const words = (language === "en" ? enWorkspace : trWorkspace)
        .ChangeRequests;
    for (const role of ["admin", "viewer"] as const)
        test(`workspace and plant names keep their case and ${role} request details are separated only in the list in ${language}`, async ({
            page,
        }) => {
            const account = await mockApi(page);
            const workspaceName = "Mavi İzmir iLab";
            const plantName = "İzmir iLab PV";
            await page.route("**/api/session/", (route) =>
                route.fulfill({
                    json: { ...sessionIdentity(account.current), language },
                }),
            );
            await page.route("**/api/tenants/", (route) =>
                route.fulfill({
                    json: paged([
                        tenantRow({ id: 1, name: workspaceName, role }),
                    ]),
                }),
            );
            await page.route("**/api/tenants/1/sites/", (route) =>
                route.fulfill({
                    json: paged([
                        {
                            ...region,
                            name: plantName,
                            plant: { ...plant, name: plantName },
                            reminder: null,
                        },
                    ]),
                }),
            );
            if (role === "admin") {
                await page.route("**/api/tenants/1/members/", (route) =>
                    route.fulfill({
                        json: answer("WorkspaceMembersOutput", {
                            members: [{ id: user.id, email: user.email, role }],
                        }),
                    }),
                );
                await page.route("**/api/tenants/1/invitations/", (route) =>
                    route.fulfill({
                        json: answer("WorkspaceInvitationsOutput", {
                            invitations: [],
                        }),
                    }),
                );
            }
            const request = {
                ...proposal(7),
                plant_name: plantName,
                can_review: role === "admin",
                can_withdraw: role === "viewer",
            };
            const decided = {
                ...proposal(8),
                plant_name: plantName,
                status: "approved" as const,
                reviewed_by: { name: "Admin User" },
                closed_at: "2026-11-09T13:00:00Z",
                can_review: false,
                can_withdraw: false,
            };
            await page.route("**/api/tenants/1/change-requests/?*", (route) => {
                const scope = new URL(route.request().url()).searchParams.get(
                    "scope",
                );
                if (scope === "history")
                    return route.fulfill({ json: paged([decided]) });
                if (scope === "mine")
                    return route.fulfill({ json: paged([request, decided]) });
                return route.fulfill({ json: paged([request]) });
            });
            await page.route("**/api/tenants/1/change-requests/7/", (route) =>
                route.fulfill({ json: request }),
            );
            await serveDays(page, () => [{ pending_request_id: 7 }]);
            await page.setViewportSize({ width: 390, height: 844 });
            await page.goto("/app/w/1/");
            const main = page.getByRole("main");
            const workspaceSelect = page.getByRole("combobox", {
                name: core.Dashboard.workspace,
                exact: true,
            });
            await expect(
                main.getByRole("heading", {
                    name: core.Dashboard.plants,
                    level: 1,
                    exact: true,
                }),
            ).toBeVisible();
            await expect(
                workspaceSelect.locator('option[value="1"]'),
            ).toHaveText(workspaceName);
            await expect(workspaceSelect).toHaveValue("1");
            await expect(workspaceSelect).toHaveCSS("text-transform", "none");
            await expect(workspaceSelect).toHaveCSS("letter-spacing", "normal");
            const members = page.getByRole("button", {
                name: core.Dashboard.members,
                exact: true,
            });
            if (role === "admin") {
                await members.click();
                await expect(
                    main.getByRole("heading", {
                        name: core.Dashboard.members,
                        level: 1,
                        exact: true,
                    }),
                ).toBeVisible();
                await expect(
                    workspaceSelect.locator('option[value="1"]'),
                ).toHaveText(workspaceName);
            } else await expect(members).toHaveCount(0);

            await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
            await page
                .getByRole("link")
                .filter({ hasText: words.waitingForApproval })
                .click();
            await expect(page).toHaveURL("/app/w/1/inbox/?request=7");
            const linked = main.getByRole("region", {
                name: words.linkedRequest,
                exact: true,
            });
            const linkedHeading = linked.getByRole("heading", {
                name: words.details,
                level: 2,
                exact: true,
            });
            await expect(linkedHeading).toBeFocused();
            await expect(
                linked.getByText(request.reason, { exact: true }),
            ).toBeVisible();
            for (const width of [320, 390, 1280]) {
                await page.setViewportSize({ width, height: 900 });
                const layout = await detailLayout(
                    linked.locator(".inbox-detail"),
                );
                expect.soft(layout).toMatchObject({
                    divider: 0,
                    margin: 0,
                    padding: 0,
                    precedingGap: null,
                });
                expect(layout.panelInset).toBeGreaterThan(0);
                expect
                    .soft(layout.panelOffset)
                    .toBeCloseTo(layout.panelInset, 0);
                expect(layout.pageWidth).toBe(width);
                await page.screenshot({
                    path: test
                        .info()
                        .outputPath(`linked-${role}-${language}-${width}.png`),
                });
            }

            await page
                .getByRole("button", { name: words.inbox, exact: true })
                .click();
            await expect(page).toHaveURL("/app/w/1/inbox/");
            const card = main.getByRole("article").filter({
                has: page.locator('button[aria-controls="request-7"]'),
            });
            const plantLabel = card.getByText(plantName, { exact: true });
            await expectOriginalCase(plantLabel, plantName);
            await expect(plantLabel).toHaveCSS("letter-spacing", "normal");
            const pending = core.Enums.ChangeRequestStatus.pending;
            await expect(card.locator(".tag")).toHaveText(
                role === "viewer" ? [pending] : [],
            );
            if (role === "admin") {
                await expect(
                    card.getByText(request.reason, { exact: true }),
                ).toBeVisible();
                await card
                    .getByRole("button", {
                        name: words.close,
                        exact: true,
                    })
                    .click();
            }
            await card
                .getByRole("button", { name: words.details, exact: true })
                .click();
            const inlineHeading = card.getByRole("heading", {
                name: words.details,
                level: 3,
                exact: true,
            });
            await expect(inlineHeading).toBeFocused();
            await expect(
                card.getByText(request.reason, { exact: true }),
            ).toBeVisible();
            if (role === "admin") {
                const approve = card.getByRole("button", {
                    name: words.approve,
                    exact: true,
                });
                const reject = card.getByRole("button", {
                    name: words.reject,
                    exact: true,
                });
                const close = card.getByRole("button", {
                    name: words.close,
                    exact: true,
                });
                await expect(approve).not.toHaveClass(/\bsecondary\b/);
                await expect(reject).toHaveClass(/\bsecondary\b/);
                // Close stands after the request detail at the end of the card.
                expect(
                    await card.evaluate((el) => {
                        const detail = el.querySelector("#request-7");
                        const btn = el.querySelector(
                            'button[aria-controls="request-7"]',
                        );
                        return (
                            detail != null &&
                            btn != null &&
                            Boolean(
                                detail.compareDocumentPosition(btn) &
                                Node.DOCUMENT_POSITION_FOLLOWING,
                            )
                        );
                    }),
                ).toBe(true);
                await expect(close).toBeVisible();
            }
            for (const width of [320, 390, 1280]) {
                await page.setViewportSize({ width, height: 900 });
                const layout = await detailLayout(
                    card.locator(".inbox-detail"),
                );
                expect(layout.divider).toBeGreaterThan(0);
                expect(layout.padding).toBeGreaterThan(0);
                expect(layout.margin).toBeGreaterThan(0);
                expect(layout.precedingGap).toBeGreaterThanOrEqual(
                    layout.margin,
                );
                expect(layout.pageWidth).toBe(width);
                await page.screenshot({
                    path: test
                        .info()
                        .outputPath(
                            `expanded-${role}-${language}-${width}.png`,
                        ),
                });
            }
            await card
                .getByRole("button", { name: words.close, exact: true })
                .click();
            await expect(
                card.getByRole("button", { name: words.details, exact: true }),
            ).toBeFocused();
            if (role === "admin") {
                await page
                    .getByRole("button", { name: words.history, exact: true })
                    .click();
            }
            const decidedCard = main.getByRole("article").filter({
                has: page.locator('button[aria-controls="request-8"]'),
            });
            const approved = core.Enums.ChangeRequestStatus.approved;
            await expectOriginalCase(decidedCard.locator(".tag"), approved);
        });
}

async function routeUnavailableRows(
    page: Page,
    reasons: (string | null)[],
    role: "member" | "admin",
) {
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        );
        if (date === null) throw new Error("The production read names no day.");
        const hour = (value: number) =>
            `${date}T${String(value).padStart(2, "0")}:00:00+03:00`;
        return route.fulfill({
            json: nativeProductionHistory(
                date,
                "Europe/Istanbul",
                reasons.map((reason, index) => ({
                    starts_at: hour(8 + index),
                    ends_at: hour(9 + index),
                    effective: reading,
                    ...(role === "member"
                        ? {
                              can_edit: false,
                              edit_unavailable_reason: "workspace_readonly",
                              can_propose: reason === null,
                              proposal_unavailable_reason: reason,
                          }
                        : {
                              can_edit: reason === null,
                              edit_unavailable_reason: reason,
                          }),
                })),
            ),
        });
    });
}

test("a member sees why an interval cannot be proposed", async ({ page }) => {
    await member(page);
    await routeUnavailableRows(
        page,
        [null, "interval_not_completed"],
        "member",
    );
    await openPlant(page, "Production");
    const rows = page.locator(".production-table tbody tr");
    await expect(
        rows.nth(0).getByRole("button", { name: /^Edit \d/ }),
    ).toBeVisible();
    await expect(rows.nth(1)).toContainText(
        "Only completed intervals can be changed.",
    );
});

test("a member sees one notice when no interval of the day can be proposed", async ({
    page,
}) => {
    await member(page);
    await routeUnavailableRows(
        page,
        [
            "configuration_not_current",
            "observation_overlap",
            "configuration_not_current",
        ],
        "member",
    );
    await openPlant(page, "Production");
    await expect(
        page.getByText(
            "Nothing on this day can be changed. Values saved with earlier technical details cannot be changed.",
        ),
    ).toBeVisible();
    await expect(page.getByRole("button", { name: /^Edit \d/ })).toHaveCount(0);
});

test("an administrator sees why an interval cannot be edited", async ({
    page,
}) => {
    await mockApi(page);
    await page.clock.setFixedTime(new Date("2026-11-10T12:00:00Z"));
    await routeUnavailableRows(page, [null, "observation_overlap"], "admin");
    await openPlant(page, "Production");
    const rows = page.locator(".production-table tbody tr");
    await expect(
        rows.nth(0).getByRole("button", { name: /^Edit / }),
    ).toBeVisible();
    await expect(rows.nth(1)).toContainText(
        "A saved value overlaps this interval.",
    );
});

test("review cards show the period, item count and outage title", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/change-requests/?*", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...proposal(1),
                    item_count: 2,
                    period_start: "2026-11-09T05:00:00Z",
                    period_end: "2026-11-09T06:00:00Z",
                    incident_action: null,
                    incident_title: null,
                },
                {
                    ...proposal(2),
                    kind: "incident",
                    production_items: [],
                    item_count: 1,
                    period_start: "2026-11-09T08:00:00Z",
                    period_end: null,
                    incident_action: "create",
                    incident_title: "Grid unavailable",
                },
            ]),
        }),
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: "Change requests", exact: true })
        .click();
    const cards = page.locator(".inbox-card");
    await expect(cards.nth(0)).toContainText("2 values");
    await expect(
        cards.nth(0).locator('time[datetime="2026-11-09T05:00:00Z"]'),
    ).toHaveCount(1);
    await expect(
        cards.nth(0).locator('time[datetime="2026-11-09T06:00:00Z"]'),
    ).toHaveCount(1);
    await expect(cards.nth(1)).toContainText("New outage · Grid unavailable");
    await expect(cards.nth(1)).toContainText("Ongoing");
    await expect(
        cards.nth(1).locator('time[datetime="2026-11-09T08:00:00Z"]'),
    ).toHaveCount(1);
});

test("a member marks every decided request read at once", async ({ page }) => {
    await mockApi(page);
    let unread = 2;
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: answer(
                "PaginatedTenantOutputList",
                paged([
                    tenantRow(
                        { id: 1, name: "Sunfield Energy", role: "viewer" },
                        { unread_outcome_count: unread },
                    ),
                ]),
            ),
        }),
    );
    await page.route(
        "**/api/tenants/1/change-requests/seen/",
        async (route) => {
            expect(route.request().method()).toBe("POST");
            unread = 0;
            await route.fulfill({
                json: answer("SeenAllOutput", { marked: 2 }),
            });
        },
    );
    await page.goto("/app/w/1/inbox/");

    await page.getByRole("button", { name: "Mark all as read" }).click();

    await expect(
        page.getByRole("button", { name: "Mark all as read" }),
    ).toHaveCount(0);
});

function dayRows(
    date: string,
    rows: Partial<Parameters<typeof nativeProductionHistory>[2][number]>[],
) {
    return nativeProductionHistory(
        date,
        "Europe/Istanbul",
        rows.map((row, index) => {
            const minutes = 8 * 60 + index * 30;
            const clock = (value: number) =>
                `${String(Math.floor(value / 60)).padStart(2, "0")}:${String(value % 60).padStart(2, "0")}`;
            return {
                starts_at: `${date}T${clock(minutes)}:00+03:00`,
                ends_at: `${date}T${clock(minutes + 30)}:00+03:00`,
                effective: reading,
                can_edit: false,
                can_propose: true,
                ...row,
            };
        }),
    );
}

test("a member stages several intervals of one day and sends them as one request", async ({
    page,
}) => {
    await member(page);
    const submissions: Record<string, unknown>[] = [];
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        return route.fulfill({
            json: dayRows(date, [
                {},
                {},
                {
                    revision_id: 4,
                    can_propose_revert: true,
                    observation: {
                        id: 4,
                        configuration_id: 31,
                        measurement_basis: "net_export" as const,
                        starts_at: `${date}T09:00:00+03:00`,
                        ends_at: `${date}T09:30:00+03:00`,
                        energy_mwh: 1,
                        quality: "valid",
                        source: "meter",
                        created_at: `${date}T10:00:00Z`,
                        supersedes_id: null,
                        is_reverted: false,
                    },
                },
                {},
            ]),
        });
    });
    await page.route("**/production/changes/preview/", (route) => {
        const body = route.request().postDataJSON() as {
            changes: { starts_at: string; ends_at: string; action: string }[];
        };
        return route.fulfill({
            json: {
                changes: body.changes.map((change) => ({
                    starts_at: change.starts_at,
                    ends_at: change.ends_at,
                    revert_effective:
                        change.action === "revert"
                            ? { intervals: [], token: "v1:empty" }
                            : null,
                })),
            },
        });
    });
    await page.route("**/change-requests/production/", (route) => {
        submissions.push(route.request().postDataJSON());
        return route.fulfill({ status: 201, json: proposal() });
    });
    await openPlant(page, "Production");
    await stage(page, "08:00", "0,5");
    await expect(
        page
            .getByRole("status")
            .filter({ hasText: /^08:00.08:30 added to the request\.$/ }),
    ).toBeVisible();
    await expect(
        page.getByRole("heading", { name: "Correction not sent yet" }),
    ).toBeFocused();
    await stage(page, "08:30", "0,6");
    await expect(
        page.getByRole("button", { name: "Edit 08:30" }),
    ).toBeFocused();
    await page.getByRole("button", { name: "Edit 09:00" }).click();
    await page
        .getByRole("button", { name: /^Remove entered value for 09:00/ })
        .click();
    await stage(page, "09:30", "0,8");
    const staged = draft(page);
    await expect(staged.getByRole("listitem")).toHaveCount(4);
    await expect(
        page.getByRole("button", { name: "Previous day" }),
    ).toBeDisabled();
    await expect(staged).toContainText(
        "Send or discard this change request before you choose another day.",
    );

    await staged
        .getByRole("button", { name: /^Remove the correction for 09:30/ })
        .click();
    await expect(staged.getByRole("listitem")).toHaveCount(3);
    await expect(
        page.getByRole("status").filter({
            hasText: /^09:30.10:00 removed from the request\.$/,
        }),
    ).toBeVisible();
    await staged
        .getByRole("button", { name: /^Edit the correction for 08:30/ })
        .click();
    const editor = page.locator(".production-row-editor");
    await expect(editor.getByRole("textbox").first()).toHaveValue("0.600");
    await editor.getByRole("textbox").first().fill("0,65");
    await editor
        .getByRole("button", { name: "Update in change request", exact: true })
        .click();
    await expect(
        page.getByRole("status").filter({
            hasText: /^08:30.09:00 updated in the request\.$/,
        }),
    ).toBeVisible();
    await staged.getByLabel("Reason (optional)").fill("Meter read on site");
    await staged
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();

    await expect(page.getByText(/^Sent for approval\./)).toBeVisible();
    await expect(staged).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Previous day" }),
    ).toBeEnabled();
    expect(submissions).toHaveLength(1);
    expect(submissions[0]).toMatchObject({
        reason: "Meter read on site",
        unit: "MWh",
        changes: [
            {
                action: "set",
                energy: 0.5,
                starts_at: expect.stringContaining("T08:00:00"),
                expected_revision_id: null,
            },
            {
                action: "set",
                energy: 0.65,
                starts_at: expect.stringContaining("T08:30:00"),
            },
            {
                action: "revert",
                starts_at: expect.stringContaining("T09:00:00"),
                expected_revision_id: 4,
            },
        ],
    });
});

test("a refused request keeps the draft and names the concerned interval", async ({
    page,
}) => {
    await member(page);
    let revision: number | null = null;
    const answers = [
        {
            status: 409,
            json: errorBody(
                "production_revision_changed",
                "These production values changed in the meantime. Check the current values and save again.",
            ),
        },
        {
            status: 400,
            json: errorBody("invalid_request", "The request is invalid.", {
                fields: {
                    "changes.0.energy":
                        "Ensure this value is less than 1000000.",
                },
            }),
        },
        {
            status: 409,
            json: errorBody(
                "pending_request_limit",
                "You have too many pending submissions for this plant.",
            ),
        },
        { status: 201, json: proposal() },
    ];
    const submissions: Record<string, unknown>[] = [];
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        return route.fulfill({
            json: dayRows(date, [{}, { revision_id: revision }]),
        });
    });
    await page.route("**/change-requests/production/", (route) => {
        submissions.push(route.request().postDataJSON());
        if (submissions.length === 1) revision = 8;
        return route.fulfill(answers[submissions.length - 1]);
    });
    await openPlant(page, "Production");
    await stage(page, "08:00", "5");
    await stage(page, "08:30", "6");
    const staged = draft(page);
    await staged.getByLabel("Reason (optional)").fill("Meter read on site");
    const send = staged.getByRole("button", {
        name: "Send for approval",
        exact: true,
    });

    await send.click();
    const second = staged.getByRole("listitem").nth(1);
    await expect(second).toContainText(
        "This interval changed after you added it. Edit or remove it.",
    );
    await expect(staged.getByRole("listitem").nth(0)).not.toContainText(
        "changed after you added it",
    );
    await staged
        .getByRole("button", { name: /^Edit the correction for 08:30/ })
        .click();
    await page
        .locator(".production-row-editor")
        .getByRole("button", { name: "Update in change request", exact: true })
        .click();
    await expect(second).not.toContainText("changed after you added it");

    await send.click();
    await expect(staged.getByRole("listitem").nth(0)).toContainText(
        "Ensure this value is less than 1000000.",
    );
    await send.click();
    await expect(staged).toContainText(
        "You have too many pending submissions for this plant.",
    );
    await expect(staged.getByRole("listitem")).toHaveCount(2);
    await expect(staged.getByLabel("Reason (optional)")).toHaveValue(
        "Meter read on site",
    );

    await send.click();
    await expect(page.getByText(/^Sent for approval\./)).toBeVisible();
    expect(submissions).toHaveLength(4);
    expect(submissions[1]).toMatchObject({
        changes: [{ expected_revision_id: null }, { expected_revision_id: 8 }],
    });
    expect(submissions[0]?.idempotency_key).not.toBe(
        submissions[1]?.idempotency_key,
    );
});

test("a member sees which intervals wait for approval and opens the request", async ({
    page,
}) => {
    await member(page);
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        return route.fulfill({
            json: dayRows(date, [{ pending_request_id: 7 }, {}]),
        });
    });
    await page.route("**/api/tenants/1/change-requests/7/", (route) =>
        route.fulfill({
            json: { ...proposal(7), can_review: false, can_withdraw: true },
        }),
    );
    await openPlant(page, "Production");
    const rows = page.locator(".production-table tbody tr");
    const marker = rows.nth(0).getByRole("link", {
        name: /^Waiting for approval · View \(08:00.08:30\)$/,
    });
    await expect(marker).toHaveText("Waiting for approval · View");
    await expect(marker).toHaveAttribute("href", "/app/w/1/inbox/?request=7");
    await expect(
        rows.nth(0).getByRole("button", { name: /^Edit \d/ }),
    ).toHaveCount(0);
    await expect(
        rows.nth(1).getByRole("button", { name: /^Edit \d/ }),
    ).toBeVisible();
    await expect(rows.nth(1).getByRole("link")).toHaveCount(0);

    await marker.click();
    await expect(page).toHaveURL(/\/app\/w\/1\/inbox\/\?request=7$/);
    const linked = page.getByRole("region", { name: "Change request" });
    await expect(linked.getByRole("heading", { name: "Review" })).toBeFocused();
    await expect(
        linked.getByRole("button", { name: "Withdraw change request" }),
    ).toBeVisible();
});

test("a waiting marker opened in a new tab leaves the page where it is", async ({
    page,
}) => {
    await member(page);
    await serveDays(page, () => [{ pending_request_id: 7 }, {}]);
    await openPlant(page, "Production");
    const marker = page.getByRole("link", {
        name: /^Waiting for approval · View \(08:00.08:30\)$/,
    });
    await expect(marker).toBeVisible();
    const before = page.url();
    const opened = page.context().waitForEvent("page");
    await marker.click({ modifiers: ["ControlOrMeta"] });
    const tab = await opened;
    await tab.waitForURL(/\/app\/w\/1\/inbox\/\?request=7$/, {
        waitUntil: "commit",
    });
    await tab.close();
    expect(page.url()).toBe(before);
    await expect(
        page.getByRole("group", { name: "Actual production values" }),
    ).toBeVisible();
});

function proposalControls(page: Page, title: string) {
    const card = page.locator("article").filter({
        has: page.getByRole("heading", { name: title }),
    });
    return [
        card.getByRole("button", { name: "Edit outage", exact: true }),
        card.getByRole("button", { name: "Back in service", exact: true }),
        card.getByText("Cancel this record", { exact: true }),
    ] as const;
}

test("a member sees which outages wait for approval", async ({ page }) => {
    await member(page);
    await page.route("**/api/**/outages/", (route) =>
        route.fulfill({
            json: outagePage([
                { ...activeOutage(), pending_request_id: 9 },
                { ...activeOutage(), id: 5, title: "Export limited" },
            ]),
        }),
    );
    await openPlant(page, "Outages");
    await expect(
        page.getByRole("link", {
            name: "Waiting for approval · View (Inverter offline)",
        }),
    ).toHaveAttribute("href", "/app/w/1/inbox/?request=9");
    for (const control of proposalControls(page, "Inverter offline"))
        await expect(control).toHaveCount(0);
    for (const control of proposalControls(page, "Export limited"))
        await expect(control).toBeVisible();
});

function activeOutage(): OutageRow {
    return {
        id: 4,
        revision: 2,
        kind: "inverter",
        title: "Inverter offline",
        notes: "",
        starts_at: "2026-11-09T08:00:00Z",
        ends_at: null,
        planned: false,
        ended_from_production: false,
        expected_return_on: null,
        effect: "unknown",
        stations_out: [],
        available_dc_mw: null,
        status: "active",
        declared_configuration_id: 31,
        created_at: "2026-11-09T08:10:00Z",
        updated_at: "2026-11-09T08:10:00Z",
        pending_request_id: null,
        pending_return_request_id: null,
        open_loss_question: null,
        open_loss_next_ask_on: null,
        open_loss_answer_id: null,
        open_loss_recorded_by: null,
        open_loss_confirmed_on: null,
        open_loss_stations_back: [],
    };
}

for (const [reason, explanation] of [
    [
        "configuration_unavailable",
        "You can report outages after Pyracast approves the technical details.",
    ],
    [
        "pending_request_limit",
        "Too many of your change requests for this plant are waiting for approval. Withdraw one or wait for a decision before you send another.",
    ],
] as const) {
    test(`a member sees why a new outage cannot be submitted: ${reason}`, async ({
        page,
    }) => {
        await member(page);
        await page.route("**/api/**/outages/", (route) =>
            route.fulfill({ json: outagePage([activeOutage()], reason) }),
        );
        await openPlant(page, "Outages");
        await expect(page.getByText(explanation)).toBeVisible();
        await expect(
            page.getByRole("button", { name: "Report outage", exact: true }),
        ).toHaveCount(0);
        await expect(
            page.getByRole("heading", { name: "Inverter offline" }),
        ).toBeVisible();
        const [change, resolution, cancellation] = proposalControls(
            page,
            "Inverter offline",
        );
        if (reason === "pending_request_limit")
            for (const control of [change, resolution, cancellation])
                await expect(control).toHaveCount(0);
        else await expect(resolution).toBeVisible();
    });
}

test("the sent notice of an outage proposal clears on the next action", async ({
    page,
}) => {
    await member(page);
    await page.route("**/api/**/outages/", (route) =>
        route.fulfill({ json: outagePage([activeOutage()]) }),
    );
    await page.route("**/change-requests/incidents/", (route) =>
        route.fulfill({ status: 201, json: proposal() }),
    );
    await openPlant(page, "Outages");
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    await page.getByLabel("Title").fill("Corrected title");
    await page
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    const sent = page.getByText(/^Sent for approval\./);
    await expect(sent).toBeVisible();

    await page
        .getByRole("button", { name: "Back in service", exact: true })
        .click();
    await expect(sent).toHaveCount(0);
});

test("an administrator who edits directly sees no proposal draft", async ({
    page,
}) => {
    await mockApi(page);
    await page.clock.setFixedTime(new Date("2026-11-10T12:00:00Z"));
    const writes: Record<string, unknown>[] = [];
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        return route.fulfill({
            json: dayRows(date, [{ can_edit: true, can_propose: false }]),
        });
    });
    await page.route("**/production/changes/", (route) => {
        writes.push(route.request().postDataJSON());
        return route.fulfill({
            json: { created: 1, existing: 0, total: 1, ids: [5] },
        });
    });
    await openPlant(page, "Production");
    await page.getByRole("button", { name: /^Edit 08:00/ }).click();
    const editor = page.locator(".production-row-editor");
    await expect(
        editor.getByRole("button", { name: "Add to change request" }),
    ).toHaveCount(0);
    await editor.getByRole("textbox").first().fill("0,5");
    await editor.getByRole("button", { name: "Save", exact: true }).click();
    await expect(page.getByText("Saved.", { exact: true })).toBeVisible();
    expect(writes).toHaveLength(1);
    await expect(draft(page)).toHaveCount(0);
});

async function serveDays(
    page: Page,
    rows: () => Parameters<typeof dayRows>[1],
) {
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        return route.fulfill({ json: dayRows(date, rows()) });
    });
}

function showDay(page: Page, date: string) {
    return page.evaluate((date) => {
        const url = new URL(window.location.href);
        url.searchParams.set("date", date);
        window.history.pushState(null, "", url);
    }, date);
}

// A full page load drops an unsent draft, so leaving the page is confirmed first.
function leavingIsConfirmed(page: Page) {
    return page.evaluate(() => {
        const leaving = new Event("beforeunload", { cancelable: true });
        window.dispatchEvent(leaving);
        return leaving.defaultPrevented;
    });
}

test("a staged interval that comes to wait for the member's own request is named and cannot be edited", async ({
    page,
}) => {
    await memberOnClock(page);
    let pending: number | null = null;
    await serveDays(page, () => [{ pending_request_id: pending }, {}]);
    await openPlant(page, "Production");
    await stage(page, "08:00", "0,5");
    pending = 7;
    await readOnFocus(page);

    const rows = page.locator(".production-table tbody tr");
    await expect(
        rows.nth(0).getByRole("link", {
            name: /^Waiting for approval · View \(08:00.08:30\)$/,
        }),
    ).toBeVisible();
    await expect(
        rows.nth(0).getByRole("button", { name: /^Edit \d/ }),
    ).toHaveCount(0);
    const item = draft(page).getByRole("listitem");
    await expect(item).toContainText(
        "A change request of yours for this interval already waits for approval. Remove it here, or withdraw that change request first.",
    );
    await expect(
        item.getByRole("button", { name: /^Edit the correction for 08:00/ }),
    ).toBeDisabled();
});

test("editing a staged interval outside daylight shows its row and discarding closes the editor", async ({
    page,
}) => {
    await member(page);
    await serveDays(page, () => [{ effective: null }, {}, {}]);
    await openPlant(page, "Production");
    const fullDay = page.getByRole("checkbox", { name: "Show full day" });
    const night = page.getByRole("button", {
        name: "Edit 08:00",
    });
    await expect(night).toHaveCount(0);
    await fullDay.check();
    await stage(page, "08:00", "0,4");
    await fullDay.uncheck();
    await expect(night).toHaveCount(0);
    const staged = draft(page);
    const edit = staged.getByRole("button", {
        name: /^Edit the correction for 08:00/,
    });

    await edit.click();
    const editor = page.locator(".production-row-editor");
    await expect(editor.getByRole("textbox").first()).toHaveValue("0.400");
    await expect(fullDay).toBeChecked();
    await editor.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(night).toBeFocused();

    await edit.click();
    await expect(editor).toHaveCount(1);
    await staged
        .getByRole("button", { name: "Discard change request", exact: true })
        .click();
    await expect(page.getByText("Change request discarded.")).toBeVisible();
    await expect(editor).toHaveCount(0);
    await expect(fullDay).toBeEnabled();
    await expect(night).toBeEnabled();
    await expect(
        page.getByRole("button", { name: "Previous day" }),
    ).toBeEnabled();
});

test("a reason of only spaces is refused at its field and a refused reason is shown there", async ({
    page,
}) => {
    await member(page);
    const submissions: unknown[] = [];
    await serveDays(page, () => [{}, {}]);
    await page.route("**/change-requests/production/", (route) => {
        submissions.push(route.request().postDataJSON());
        return route.fulfill({
            status: 400,
            json: errorBody(
                "invalid_request",
                "Check the highlighted values and try again.",
                {
                    fields: {
                        reason: "This field may not be blank.",
                        changes: "Send 1 to 100 values in one change request.",
                    },
                },
            ),
        });
    });
    await openPlant(page, "Production");
    await stage(page, "08:00", "0,5");
    const staged = draft(page);
    const reason = staged.getByLabel("Reason (optional)");
    const send = staged.getByRole("button", {
        name: "Send for approval",
        exact: true,
    });

    await expect(reason).not.toHaveAttribute("aria-invalid", "true");
    await send.click();
    await expect(staged.getByRole("alert")).toContainText(
        "Send 1 to 100 values in one change request.",
    );
    await expect(reason).toHaveAttribute("aria-invalid", "true");
    await expect(reason).toHaveAccessibleDescription(
        /This field may not be blank\./,
    );
    expect(submissions).toHaveLength(1);
});

test("a correction is sent without a reason, from the panel above the hours", async ({
    page,
}) => {
    await member(page, "tr");
    const submissions: unknown[] = [];
    await serveDays(page, () => [{}, {}]);
    await page.route("**/change-requests/production/", (route) => {
        submissions.push(route.request().postDataJSON());
        return route.fulfill({ status: 201, json: proposal() });
    });
    await openPlant(page, "Üretim");
    await page
        .getByRole("button", {
            name: /^08:00.08:30 aralığını düzenle/,
        })
        .click();
    const editor = page.locator(".production-row-editor");
    await editor.getByRole("textbox").first().fill("0,5");
    await editor
        .getByRole("button", { name: "Değişiklik talebine ekle", exact: true })
        .click();
    const staged = page.getByRole("region", {
        name: "Gönderilmemiş düzeltme",
        exact: true,
    });
    await expect(
        staged.getByRole("heading", { name: "Gönderilmemiş düzeltme" }),
    ).toBeFocused();
    const hour = page.getByRole("row", { name: /08:00.08:30/ });
    await expect(hour).toContainText("Gönderilmedi");
    const [panelBox, hourBox] = await Promise.all([
        staged.boundingBox(),
        hour.boundingBox(),
    ]);
    expect(panelBox!.y + panelBox!.height).toBeLessThanOrEqual(hourBox!.y);
    await expect(
        staged.getByLabel("Gerekçe (isteğe bağlı)"),
    ).not.toHaveAttribute("required");
    await staged
        .getByRole("button", { name: "Onaya gönder", exact: true })
        .click();
    await expect.poll(() => submissions).toMatchObject([{ reason: "" }]);
});

test("Back with a staged draft asks before the earlier day loads, and after Stay the draft stays sendable", async ({
    page,
}) => {
    await member(page);
    await serveDays(page, () => [{}, {}]);
    await openPlant(page, "Production");
    const day = page.getByLabel("Day", { exact: true });
    await expect(day).toHaveValue("2026-11-09");
    await showDay(page, "2026-11-08");
    await expect(day).toHaveValue("2026-11-08");
    await stage(page, "08:00", "0,5");
    const staged = draft(page);
    await staged.getByLabel("Reason (optional)").fill("Meter read on site");
    await page.evaluate(() => Object.assign(window, { pyracastMarker: true }));
    const asked = new Promise<string>((resolve) =>
        page.once("dialog", (dialog) => {
            resolve(dialog.type());
            void dialog.dismiss();
        }),
    );
    await page.goBack();
    expect(await asked).toBe("beforeunload");
    await expect(day).toHaveValue("2026-11-08");
    await expect(staged).not.toContainText("This change request is for");
    await expect(
        staged.getByRole("button", { name: "Send for approval", exact: true }),
    ).toBeEnabled();
    expect(await page.evaluate(() => "pyracastMarker" in window)).toBe(true);
});

for (const route of ["answers", "fails"] as const)
    test(`the return to a draft's day changes only the address and loads nothing, also while the route ${route === "answers" ? "answers" : "would answer a server failure"}`, async ({
        page,
    }) => {
        await member(page);
        await serveDays(page, () => [{}, {}]);
        await openPlant(page, "Production");
        const day = page.getByLabel("Day", { exact: true });
        await expect(day).toHaveValue("2026-11-09");
        await showDay(page, "2026-11-08");
        await expect(day).toHaveValue("2026-11-08");
        await stage(page, "08:00", "0,5");
        const staged = draft(page);
        const send = staged.getByRole("button", {
            name: "Send for approval",
            exact: true,
        });
        await showDay(page, "2026-11-09");
        await expect(day).toHaveValue("2026-11-09");
        await expect(staged).toContainText(
            "This change request is for 8 Nov 2026. Return to that day to send it, or discard it.",
        );
        await expect(send).toBeDisabled();
        const routerRequests: string[] = [];
        page.on("request", (request) => {
            if (request.headers()["rsc"]) routerRequests.push(request.url());
        });
        if (route === "fails")
            await page.route("**/app/w/**", (held) =>
                held.request().headers()["rsc"]
                    ? held.fulfill({
                          status: 503,
                          contentType: "text/html",
                          body: "<p>Unavailable</p>",
                      })
                    : held.fallback(),
            );
        await page.evaluate(() =>
            Object.assign(window, { pyracastMarker: true }),
        );
        const asked: string[] = [];
        page.on("dialog", (dialog) => {
            asked.push(dialog.type());
            void dialog.dismiss();
        });
        await staged
            .getByRole("button", { name: "Return to 8 Nov 2026", exact: true })
            .click();
        await expect(day).toHaveValue("2026-11-08");
        await expect(page).toHaveURL(/date=2026-11-08/);
        await expect(staged).not.toContainText("This change request is for");
        await expect(staged.getByRole("listitem")).toHaveCount(1);
        await expect(send).toBeEnabled();
        expect(routerRequests).toEqual([]);
        expect(asked).toEqual([]);
        expect(await page.evaluate(() => "pyracastMarker" in window)).toBe(
            true,
        );
    });

test("a draft stays with its day when a link shows another day", async ({
    page,
}) => {
    await member(page);
    await serveDays(page, () => [{}, {}]);
    await openPlant(page, "Production");
    const day = page.getByLabel("Day", { exact: true });
    await stage(page, "08:00", "0,5");
    const staged = draft(page);
    await staged.getByLabel("Reason (optional)").fill("Meter read on site");
    expect(await leavingIsConfirmed(page)).toBe(true);

    await showDay(page, "2026-11-07");
    await expect(day).toHaveValue("2026-11-07");
    await expect(staged).toContainText(
        "This change request is for 9 Nov 2026. Return to that day to send it, or discard it.",
    );
    await expect(
        staged.getByRole("button", { name: "Send for approval", exact: true }),
    ).toBeDisabled();
    await expect(
        page.getByRole("button", { name: "Edit 08:00" }),
    ).toBeDisabled();

    await staged
        .getByRole("button", { name: "Discard change request", exact: true })
        .click();
    await expect(page.getByText("Change request discarded.")).toBeVisible();
    await expect(staged).toHaveCount(0);
    await expect(day).toHaveValue("2026-11-07");
    await expect(
        page.getByRole("button", { name: "Previous day" }),
    ).toBeEnabled();
    expect(await leavingIsConfirmed(page)).toBe(false);
    await stage(page, "08:00", "0,6");
    await expect(draft(page).getByLabel("Reason (optional)")).toHaveValue("");
});

// A member whose clock runs, so reads become stale and polls and focus reads happen.
async function memberOnClock(
    page: Page,
    role: () => "viewer" | "admin" = () => "viewer",
) {
    await page.clock.install({ time: new Date("2026-11-10T12:00:00Z") });
    const account = await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "en" },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Workspace", role: role() }),
            ]),
        }),
    );
    await page.route("**/change-requests/?*", (route) =>
        route.fulfill({ json: paged([]) }),
    );
}

async function readOnFocus(page: Page) {
    await page.clock.runFor(5_000);
    await page.evaluate(() =>
        document.dispatchEvent(
            new Event("visibilitychange", { bubbles: true }),
        ),
    );
}

test("a member promoted while a draft is open can choose another day", async ({
    page,
}) => {
    let role: "viewer" | "admin" = "viewer";
    await memberOnClock(page, () => role);
    await serveDays(page, () => [{}, {}]);
    await openPlant(page, "Production");
    await stage(page, "08:00", "0,5");
    const previous = page.getByRole("button", { name: "Previous day" });
    await expect(previous).toBeDisabled();

    role = "admin";
    await page.clock.runFor(120_001);
    await expect(draft(page)).toHaveCount(0);
    await expect(
        page.getByRole("status").filter({
            hasText:
                "You can now edit production directly, so the change request you were preparing was discarded.",
        }),
    ).toHaveCount(1);
    await expect(previous).toBeEnabled();
    await previous.click();
    await expect(page.getByLabel("Day", { exact: true })).toHaveValue(
        "2026-11-08",
    );
});

test("the notice of a promotion that discarded a draft goes with the next access change and a second such promotion is announced again", async ({
    page,
}) => {
    const promoted =
        "You can now edit production directly, so the change request you were preparing was discarded.";
    let role: "viewer" | "admin" = "viewer";
    await memberOnClock(page, () => role);
    await serveDays(page, () => [{}, {}]);
    await openPlant(page, "Production");
    await stage(page, "08:00", "0,5");
    role = "admin";
    await page.clock.runFor(120_001);
    const notice = page.getByRole("status").filter({ hasText: promoted });
    await expect(notice).toHaveCount(1);

    role = "viewer";
    await page.clock.runFor(120_001);
    await expect(
        page.getByRole("button", { name: "Edit 08:00" }),
    ).toBeVisible();
    await expect(notice).toHaveCount(0);

    await stage(page, "08:00", "0,5");
    role = "admin";
    await page.clock.runFor(120_001);
    await expect(draft(page)).toHaveCount(0);
    await expect(notice).toHaveCount(1);
});

test("the manual mark as read recovers a failed read receipt", async ({
    page,
}) => {
    let posts = 0;
    await memberWithOutcome(page, () => (++posts === 1 ? 500 : 200));
    await page.goto("/app/w/1/inbox/");
    const card = page.locator(".inbox-card").filter({ hasText: "Rejected" });
    await card.getByRole("button", { name: "Review" }).click();
    await expect.poll(() => posts).toBe(1);

    const mark = card.getByRole("button", {
        name: "Mark as read",
        exact: true,
    });
    await mark.click();
    await expect(mark).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Change requests", exact: true }),
    ).toBeVisible();
    expect(posts).toBe(2);
});

test("a draft holding an interval that comes to wait for the member's own request is sent only once that interval is removed", async ({
    page,
}) => {
    await memberOnClock(page);
    let pending: number | null = null;
    const submissions: Record<string, unknown>[] = [];
    await serveDays(page, () => [{ pending_request_id: pending }, {}]);
    await page.route("**/change-requests/production/", (route) => {
        submissions.push(route.request().postDataJSON());
        return route.fulfill({ status: 201, json: proposal() });
    });
    await openPlant(page, "Production");
    await stage(page, "08:00", "0,5");
    await stage(page, "08:30", "0,6");
    const staged = draft(page);
    await staged.getByLabel("Reason (optional)").fill("Meter read on site");
    pending = 7;
    await readOnFocus(page);

    const send = staged.getByRole("button", {
        name: "Send for approval",
        exact: true,
    });
    await expect(staged.getByRole("listitem").nth(0)).toContainText(
        "A change request of yours for this interval already waits for approval.",
    );
    await expect(send).toBeDisabled();
    await expect(send).toHaveAccessibleDescription(
        "Intervals in a change request of yours that waits for approval cannot be sent again. Remove them to send this change request.",
    );
    await staged
        .getByRole("button", { name: /^Remove the correction for 08:00/ })
        .click();
    await expect(send).toBeEnabled();
    await send.click();
    await expect(page.getByText(/^Sent for approval\./)).toBeVisible();
    expect(submissions).toHaveLength(1);
    expect(submissions[0]).toMatchObject({
        changes: [{ starts_at: expect.stringContaining("T08:30:00") }],
    });
});

test("while a request is being sent nothing can be staged, edited or removed", async ({
    page,
}) => {
    await member(page);
    await serveDays(page, () => [{}, {}]);
    let answer: () => void = () => undefined;
    const answered = new Promise<void>((resolve) => {
        answer = resolve;
    });
    const submissions: unknown[] = [];
    await page.route("**/change-requests/production/", async (route) => {
        submissions.push(route.request().postDataJSON());
        await answered;
        await route.fulfill({
            status: 400,
            json: errorBody("invalid_request", "The request is invalid.", {
                fields: {
                    "changes.0.energy":
                        "Ensure this value is less than 1000000.",
                },
            }),
        });
    });
    await openPlant(page, "Production");
    await stage(page, "08:00", "5");
    const staged = draft(page);
    await staged.getByLabel("Reason (optional)").fill("Meter read on site");
    await staged
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();

    const other = page.getByRole("button", {
        name: "Edit 08:30",
    });
    await expect(
        staged.getByRole("button", { name: "Sending…", exact: true }),
    ).toBeDisabled();
    await expect(other).toBeDisabled();
    for (const name of [
        /^Edit the correction for 08:00/,
        /^Remove the correction for 08:00/,
        /^Discard change request$/,
    ])
        await expect(staged.getByRole("button", { name })).toBeDisabled();
    await expect(staged.getByLabel("Reason (optional)")).toBeDisabled();

    answer();
    await expect(staged.getByRole("listitem").nth(0)).toContainText(
        "Ensure this value is less than 1000000.",
    );
    await expect(other).toBeEnabled();
    expect(submissions).toHaveLength(1);
});

test("an open editor whose interval comes to wait for the member's own request says so and can only be closed", async ({
    page,
}) => {
    await memberOnClock(page);
    let pending: number | null = null;
    await serveDays(page, () => [{ pending_request_id: pending }, {}]);
    await openPlant(page, "Production");
    await page.getByRole("button", { name: "Edit 08:00" }).click();
    const editor = page.locator(".production-row-editor");
    await expect(
        editor.getByRole("button", {
            name: "Add to change request",
            exact: true,
        }),
    ).toBeVisible();

    pending = 7;
    await readOnFocus(page);
    await expect(editor.getByRole("alert")).toHaveText(
        "A change request of yours for this interval is waiting for approval. Cancel to choose another interval.",
    );
    await expect(
        editor.getByRole("button", {
            name: "Add to change request",
            exact: true,
        }),
    ).toHaveCount(0);
    await editor.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(editor).toHaveCount(0);
    await expect(
        page.getByRole("link", {
            name: /^Waiting for approval · View \(08:00.08:30\)$/,
        }),
    ).toBeVisible();
    await expect(
        page.getByRole("group", { name: "Actual production values" }),
    ).toBeFocused();
});

test("an open outage editor cannot send once its outage waits for the member's own request or the limit is reached", async ({
    page,
}) => {
    await memberOnClock(page);
    let held: number | null = null;
    let reason: string | null = null;
    const submissions: unknown[] = [];
    await page.route("**/api/**/outages/", (route) =>
        route.fulfill({
            json: outagePage(
                [
                    { ...activeOutage(), pending_request_id: held },
                    { ...activeOutage(), id: 5, title: "Export limited" },
                ],
                reason,
            ),
        }),
    );
    await page.route("**/change-requests/incidents/", (route) => {
        submissions.push(route.request().postDataJSON());
        return route.fulfill({ status: 201, json: proposal() });
    });
    await openPlant(page, "Outages");
    const inverter = proposalControls(page, "Inverter offline");
    await inverter[0].click();
    const editor = page.getByRole("region", { name: "Edit outage" });
    await expect(editor.getByLabel("Title")).toHaveValue("Inverter offline");
    for (const control of inverter) await expect(control).toHaveCount(0);

    held = 9;
    await readOnFocus(page);
    await expect(editor.getByRole("status")).toHaveText(
        "Your change request for this outage is waiting for approval. Withdraw it before you send another change.",
    );
    await expect(
        editor.getByRole("button", { name: "Send for approval", exact: true }),
    ).toHaveCount(0);
    await editor.getByRole("button", { name: "Close", exact: true }).click();
    await expect(editor).toHaveCount(0);

    held = null;
    await readOnFocus(page);
    for (const control of inverter) await expect(control).toBeVisible();
    await proposalControls(page, "Export limited")[0].click();
    await expect(editor.getByLabel("Title")).toHaveValue("Export limited");
    reason = "pending_request_limit";
    await readOnFocus(page);
    await expect(editor.getByRole("status")).toHaveText(
        "Too many of your change requests for this plant are waiting for approval. Withdraw one or wait for a decision before you send another.",
    );
    await expect(
        editor.getByRole("button", { name: "Send for approval", exact: true }),
    ).toHaveCount(0);
    await editor.getByRole("button", { name: "Close", exact: true }).click();
    await expect(editor).toHaveCount(0);
    expect(submissions).toHaveLength(0);
});

test("an editor closes when a link shows a day whose read fails, and refresh reads that day again", async ({
    page,
}) => {
    await member(page);
    let failing = true;
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        return date === "2026-11-07" && failing
            ? route.fulfill({
                  status: 503,
                  json: errorBody("busy", "Production is busy."),
              })
            : route.fulfill({ json: dayRows(date, [{}, {}]) });
    });
    await openPlant(page, "Production");
    await page.getByRole("button", { name: "Edit 08:00" }).click();
    const editor = page.locator(".production-row-editor");
    await expect(editor).toHaveCount(1);

    await showDay(page, "2026-11-07");
    await expect(page.getByLabel("Day", { exact: true })).toHaveValue(
        "2026-11-07",
    );
    const failure = page.getByRole("main").getByRole("alert");
    await expect(failure.locator("p")).toHaveText("Production is busy.");
    const retry = failure.getByRole("button", { name: "Try again" });
    await expect(retry).toBeVisible();
    await expect(editor).toHaveCount(0);
    failing = false;
    await retry.click();
    await expect(
        page.getByRole("button", { name: "Edit 08:00" }),
    ).toBeEnabled();
    await expect(editor).toHaveCount(0);
});

test("a staged revert is marked stale when settlement changes the post-undo outcome before submission", async ({
    page,
}) => {
    await member(page);
    let settled = false;
    const submissions: Record<string, unknown>[] = [];
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        const at = (clock: string) => `${date}T${clock}:00+03:00`;
        const meterEnergy = settled ? 3 : 2;
        return route.fulfill({
            json: nativeProductionHistory(date, "Europe/Istanbul", [
                {
                    starts_at: at("08:00"),
                    ends_at: at("09:00"),
                    effective: reading,
                    revert_effective: {
                        intervals: [
                            {
                                starts_at: at("08:00"),
                                ends_at: at("09:00"),
                                energy_mwh: meterEnergy,
                                quality: "valid",
                                source_kind: "meter",
                                provisional: !settled,
                            },
                        ],
                        token: settled ? "v1:settled-3" : "v1:provisional-2",
                    },
                    can_edit: false,
                    can_propose: true,
                    can_propose_revert: true,
                    revision_id: 4,
                },
            ]),
        });
    });
    await page.route("**/change-requests/production/", (route) => {
        const body = route.request().postDataJSON();
        submissions.push(body);
        if (body.changes[0].expected_revert_token !== "v1:settled-3")
            return route.fulfill({
                status: 409,
                json: errorBody(
                    "production_revision_changed",
                    "Production changed. Reload the current values before saving.",
                ),
            });
        return route.fulfill({ status: 201, json: proposal() });
    });
    await openPlant(page, "Production");
    await page.getByRole("button", { name: "Edit 08:00–09:00" }).click();
    await page
        .getByRole("button", {
            name: "Remove entered value for 08:00–09:00",
            exact: true,
        })
        .click();
    await expect(
        draft(page).getByText(
            "When removed, the meter reading applies: 2.000\u00a0MWh.",
            { exact: true },
        ),
    ).toBeVisible();
    settled = true;
    await draft(page)
        .getByLabel("Reason (optional)")
        .fill("Restore meter value");
    await draft(page)
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect(
        draft(page).getByText(
            "This interval changed after you added it. Edit or remove it.",
            { exact: true },
        ),
    ).toBeVisible();
    await draft(page)
        .getByRole("button", {
            name: "Edit the correction for 08:00–09:00",
            exact: true,
        })
        .click();
    await expect(
        page.getByText(
            "When removed, the meter reading applies: 3.000\u00a0MWh.",
            {
                exact: true,
            },
        ),
    ).toBeVisible();
    await page
        .getByRole("button", {
            name: "Remove entered value for 08:00–09:00",
            exact: true,
        })
        .click();
    await expect(
        draft(page).getByText(
            "When removed, the meter reading applies: 3.000\u00a0MWh.",
            { exact: true },
        ),
    ).toBeVisible();
    await draft(page)
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect(page.getByText(/^Sent for approval\./)).toBeVisible();
    expect(submissions).toHaveLength(2);
    expect(submissions[0]).toMatchObject({
        changes: [
            {
                action: "revert",
                expected_revision_id: 4,
                expected_revert_token: "v1:provisional-2",
            },
        ],
    });
    expect(submissions[1]).toMatchObject({
        changes: [
            {
                action: "revert",
                expected_revision_id: 4,
                expected_revert_token: "v1:settled-3",
            },
        ],
    });
});

test("staging both half-hour removals under one meter hour previews the restored hour and refreshes on meter update", async ({
    page,
}) => {
    await member(page);
    let meterEnergy = 5;
    let meterToken = "v1:meter-5";
    const previewBodies: Record<string, unknown>[] = [];
    const submissions: Record<string, unknown>[] = [];
    await page.route("**/api/**/production/?*", (route) => {
        const date = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        const at = (clock: string) => `${date}T${clock}:00+03:00`;
        const half = (start: string, end: string, id: number) => ({
            starts_at: at(start),
            ends_at: at(end),
            effective: reading,
            revert_effective: { intervals: [], token: "v1:empty" },
            can_edit: false,
            can_propose: true,
            can_propose_revert: true,
            revision_id: id,
            observation: {
                id,
                configuration_id: 31,
                measurement_basis: "net_export" as const,
                starts_at: at(start),
                ends_at: at(end),
                energy_mwh: 1.5,
                quality: "valid" as const,
                source: "operator",
                created_at: `${date}T16:00:00Z`,
                supersedes_id: null,
                is_reverted: false,
            },
        });
        return route.fulfill({
            json: nativeProductionHistory(date, "Europe/Istanbul", [
                half("14:00", "14:30", 41),
                half("14:30", "15:00", 42),
            ]),
        });
    });
    await page.route("**/production/changes/preview/", (route) => {
        const body = route.request().postDataJSON() as {
            changes: { starts_at: string; ends_at: string }[];
        };
        previewBodies.push(body);
        const day = body.changes[0]!.starts_at.slice(0, 10);
        const restored = {
            intervals: [
                {
                    starts_at: `${day}T14:00:00+03:00`,
                    ends_at: `${day}T15:00:00+03:00`,
                    energy_mwh: meterEnergy,
                    quality: "valid",
                    source_kind: "meter",
                    provisional: meterEnergy === 5,
                },
            ],
            token: meterToken,
        };
        return route.fulfill({
            json: {
                changes: body.changes.map((change) => ({
                    starts_at: change.starts_at,
                    ends_at: change.ends_at,
                    revert_effective: restored,
                })),
            },
        });
    });
    await page.route("**/change-requests/production/", (route) => {
        const body = route.request().postDataJSON() as {
            changes: { expected_revert_token?: string }[];
        };
        submissions.push(body);
        if (
            body.changes.some(
                (change) => change.expected_revert_token !== meterToken,
            )
        )
            return route.fulfill({
                status: 409,
                json: errorBody(
                    "production_revision_changed",
                    "Production changed. Reload the current values before saving.",
                ),
            });
        return route.fulfill({ status: 201, json: proposal() });
    });

    await openPlant(page, "Production");
    await page.getByRole("button", { name: "Edit 14:00–14:30" }).click();
    await page
        .getByRole("button", {
            name: "Remove entered value for 14:00–14:30",
            exact: true,
        })
        .click();
    await expect(
        draft(page).getByText(
            "When removed, no value remains for this interval.",
            { exact: true },
        ),
    ).toBeVisible();

    await page.getByRole("button", { name: "Edit 14:30–15:00" }).click();
    await page
        .getByRole("button", {
            name: "Remove entered value for 14:30–15:00",
            exact: true,
        })
        .click();
    await expect(
        draft(page).getByText(
            "When removed, the meter reading for 14:00–15:00 applies: 5.000\u00a0MWh.",
            { exact: true },
        ),
    ).toHaveCount(2);
    expect(previewBodies).toHaveLength(1);

    // Settlement updates the meter hour to 6 MWh between batch preview and submission.
    meterEnergy = 6;
    meterToken = "v1:meter-6";
    await draft(page)
        .getByLabel("Reason (optional)")
        .fill("Restore meter hour");
    await draft(page)
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect(
        draft(page).getByText(
            "When removed, the meter reading for 14:00–15:00 applies: 6.000\u00a0MWh.",
            { exact: true },
        ),
    ).toHaveCount(2);
    await draft(page)
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect(page.getByText(/^Sent for approval\./)).toBeVisible();
    expect(submissions).toHaveLength(2);
    expect(submissions[0]).toMatchObject({
        changes: [
            { expected_revision_id: 41, expected_revert_token: "v1:meter-5" },
            { expected_revision_id: 42, expected_revert_token: "v1:meter-5" },
        ],
    });
    expect(submissions[1]).toMatchObject({
        changes: [
            { expected_revision_id: 41, expected_revert_token: "v1:meter-6" },
            { expected_revision_id: 42, expected_revert_token: "v1:meter-6" },
        ],
    });
});

test("inbox renders an hourly undo restoring two half hours with mixed qualities and allows approval", async ({
    page,
}) => {
    await mockApi(page);
    let item = {
        ...proposal(),
        production_items: [
            {
                ...proposal().production_items[0],
                action: "revert",
                starts_at: "2026-11-09T09:00:00Z",
                ends_at: "2026-11-09T10:00:00Z",
                energy_mwh: null,
                proposed: {
                    energy_mwh: 2.5,
                    quality: "mixed",
                    source: "earlier_entered",
                    source_kind: "manual",
                    provisional: false,
                    aggregated: true,
                },
                revert_effective: {
                    intervals: [
                        {
                            starts_at: "2026-11-09T09:00:00Z",
                            ends_at: "2026-11-09T09:30:00Z",
                            energy_mwh: 1,
                            quality: "valid",
                            source_kind: "earlier_entered",
                            provisional: false,
                        },
                        {
                            starts_at: "2026-11-09T09:30:00Z",
                            ends_at: "2026-11-09T10:00:00Z",
                            energy_mwh: 1.5,
                            quality: "curtailed",
                            source_kind: "earlier_entered",
                            provisional: false,
                        },
                    ],
                    token: "v1:mixed-halves",
                },
            },
        ],
    };
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                {
                    id: 1,
                    name: "Workspace",
                    role: "admin",
                    pending_review_count: item.status === "pending" ? 1 : 0,
                    unread_outcome_count: 0,
                },
            ]),
        }),
    );
    await page.route("**/change-requests/?*", (route) => {
        const scope = new URL(route.request().url()).searchParams.get("scope");
        return route.fulfill({
            json: paged(
                scope === "pending" && item.status !== "pending" ? [] : [item],
            ),
        });
    });
    await page.route("**/change-requests/1/", (route) =>
        route.fulfill({ json: item }),
    );
    await page.route("**/change-requests/1/approve/", (route) => {
        item = { ...item, status: "approved", can_review: false };
        return route.fulfill({ json: item });
    });

    await page.goto("/app/w/1/inbox/");
    const detail = page.locator(".inbox-detail");
    await expect(
        detail.getByText(
            "When removed, these values apply: 12:00–12:30 (entered earlier: 1.000\u00a0MWh); 12:30–13:00 (entered earlier: 1.500\u00a0MWh).",
            { exact: true },
        ),
    ).toBeVisible();
    const proposed = detail.locator(".proposal-values > div").nth(1);
    await expect(
        proposed.getByText("12:00–12:30", { exact: true }),
    ).toBeVisible();
    await expect(
        proposed.getByText("12:30–13:00", { exact: true }),
    ).toBeVisible();
    await expect(
        proposed.getByText("Normal · Entered", { exact: true }),
    ).toBeVisible();
    await expect(
        proposed.getByText("Curtailed · Entered", { exact: true }),
    ).toBeVisible();
    await detail.getByRole("button", { name: "Approve", exact: true }).click();
    await expect(page.getByText("Approved", { exact: true })).toBeVisible();
});

for (const status of ["approved", "rejected"] as const)
    test(`inbox renders a pre-release ${status} revert decision without contradicting frozen proposed values`, async ({
        page,
    }) => {
        await mockApi(page);
        const decided = {
            ...proposal(),
            status,
            can_review: false,
            reviewed_by: { name: "Admin User" },
            closed_at: "2026-11-09T11:00:00Z",
            decision_reason: status === "rejected" ? "Keep manual reading" : "",
            item_count: 2,
            production_items: [
                {
                    ...proposal().production_items[0],
                    id: 101,
                    action: "revert",
                    starts_at: "2026-11-09T05:00:00Z",
                    ends_at: "2026-11-09T06:00:00Z",
                    energy_mwh: null,
                    proposed: {
                        energy_mwh: 3,
                        quality: "valid",
                        source: "epias_settlement",
                        source_kind: "settlement_injection",
                        provisional: false,
                        aggregated: false,
                    },
                    revert_effective: null,
                },
                {
                    ...proposal().production_items[0],
                    id: 102,
                    action: "revert",
                    starts_at: "2026-11-09T06:00:00Z",
                    ends_at: "2026-11-09T06:30:00Z",
                    energy_mwh: null,
                    proposed: null,
                    revert_effective: null,
                },
            ],
        };
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({
                json: paged([
                    {
                        id: 1,
                        name: "Workspace",
                        role: "admin",
                        pending_review_count: 0,
                        unread_outcome_count: 0,
                    },
                ]),
            }),
        );
        await page.route("**/change-requests/?*", (route) => {
            const scope = new URL(route.request().url()).searchParams.get(
                "scope",
            );
            return route.fulfill({
                json: paged(scope === "history" ? [decided] : []),
            });
        });
        await page.route("**/change-requests/1/", (route) =>
            route.fulfill({ json: decided }),
        );

        await page.goto("/app/w/1/inbox/");
        await page
            .getByRole("button", { name: "History", exact: true })
            .click();
        await page.getByRole("button", { name: "Review", exact: true }).click();
        const cards = page.locator(".inbox-detail .proposal-comparison");
        await expect(cards).toHaveCount(2);

        // Card 1: frozen proposed meter reading establishes the outcome.
        await expect(
            cards
                .nth(0)
                .getByText(
                    "When removed, the meter reading applies: 3.000\u00a0MWh.",
                    { exact: true },
                ),
        ).toBeVisible();
        await expect(
            cards.nth(0).locator(".proposal-energy").filter({ hasText: "3" }),
        ).toBeVisible();
        await expect(
            cards
                .nth(0)
                .getByText("When removed, no value remains for this interval."),
        ).toHaveCount(0);

        // Card 2: null proposed without revert_effective cannot establish an empty outcome,
        // so the consequence sentence is omitted rather than claiming no value remains.
        await expect(
            cards.nth(1).getByText("Remove entered value", { exact: true }),
        ).toBeVisible();
        await expect(cards.nth(1).getByText(/^When removed,/)).toHaveCount(0);
    });

test("a Turkish approval link names the production interval and opens its request", async ({
    page,
}) => {
    await member(page, "tr");
    await serveDays(page, () => [{ pending_request_id: 7 }, {}]);
    await openPlant(page, "Üretim");
    const link = page
        .locator(".production-table tbody tr")
        .first()
        .getByRole("link");
    await expect(link).toHaveText("Onay bekliyor · Görüntüle");
    await expect(link).toHaveAccessibleName(
        /^Onay bekliyor · Görüntüle \(08:00.08:30\)$/,
    );
    await expect(link).toHaveAttribute("href", "/app/w/1/inbox/?request=7");
});

test("inbox production proposal and staged draft show fixed hourly decimals for MWh plants", async ({
    page,
}) => {
    await mockApi(page);
    const item = proposal();
    await page.route("**/change-requests/?*", (route) =>
        route.fulfill({ json: paged([item]) }),
    );
    await page.route("**/change-requests/1/", (route) =>
        route.fulfill({ json: item }),
    );
    await page.goto("/app/w/1/inbox/?request=1");
    const detail = page.locator(".inbox-detail");
    await expect(detail).toContainText("1.000\u00a0MWh");
    await expect(detail).toContainText("0.750\u00a0MWh");
});

test("viewer stages four quarter removals over a provider hour after batch preview enforces coverage", async ({
    page,
}) => {
    await member(page, "en");
    const date = "2026-11-09";
    const at = (clock: string) => `${date}T${clock}:00+03:00`;
    const providerH08 = {
        starts_at: at("08:00"),
        ends_at: at("09:00"),
        energy_mwh: 2.0,
        quality: "valid",
        source_kind: "settlement_injection",
        provisional: false,
    };
    const slots = [
        ["08:00", "08:15", 11],
        ["08:15", "08:30", 12],
        ["08:30", "08:45", 13],
        ["08:45", "09:00", 14],
    ] as const;
    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: {
                plant_id: 11,
                configuration_id: 31,
                timezone: "Europe/Istanbul",
                start_date: date,
                end_date: date,
                resolution_minutes: 60,
                days: [
                    {
                        date,
                        complete: true,
                        total_mwh: 1.0,
                        daylight_windows: [
                            { starts_at: at("07:00"), ends_at: at("17:00") },
                        ],
                    },
                ],
                intervals: slots.map(([start, end, id]) => ({
                    starts_at: at(start),
                    ends_at: at(end),
                    effective: {
                        energy_mwh: 0.25,
                        quality: "valid",
                        source: "operator",
                        source_kind: "manual",
                        provisional: false,
                        aggregated: false,
                    },
                    observation: {
                        id,
                        configuration_id: 31,
                        measurement_basis: "net_export",
                        starts_at: at(start),
                        ends_at: at(end),
                        energy_mwh: 0.25,
                        quality: "valid",
                        source: "operator",
                        created_at: `${date}T12:00:00Z`,
                        supersedes_id: null,
                        is_reverted: false,
                    },
                    provider_originals: [providerH08],
                    other_basis_observations: [],
                    revision_id: id,
                    can_edit: false,
                    can_revert: false,
                    can_propose: true,
                    can_propose_revert: true,
                    edit_unavailable_reason: "workspace_readonly",
                    proposal_unavailable_reason: null,
                    pending_request_id: null,
                    revert_effective: {
                        intervals: [],
                        token: `v1:empty-${id}`,
                    },
                })),
            },
        }),
    );
    await page.route("**/production/changes/preview/", (route) => {
        const body = route.request().postDataJSON() as {
            changes: {
                starts_at: string;
                ends_at: string;
                expected_revision_id: number;
            }[];
        };
        if (body.changes.length < 4) {
            return route.fulfill({
                status: 400,
                json: {
                    code: "production_partial_hour_coverage",
                    message: "Change all four quarters of this hour together.",
                    fields: {
                        changes: [
                            "Change all four quarters of this hour together.",
                        ],
                    },
                },
            });
        }
        return route.fulfill({
            json: {
                changes: body.changes.map((c) => ({
                    starts_at: c.starts_at,
                    ends_at: c.ends_at,
                    revert_effective: {
                        intervals: [
                            {
                                starts_at: at("08:00"),
                                ends_at: at("09:00"),
                                energy_mwh: 2.0,
                                quality: "valid",
                                source_kind: "meter",
                                provisional: false,
                            },
                        ],
                        token: `v1:all4-${c.expected_revision_id}`,
                    },
                })),
            },
        });
    });
    const submissions: Record<string, unknown>[] = [];
    await page.route("**/change-requests/production/", (route) => {
        submissions.push(route.request().postDataJSON());
        return route.fulfill({ status: 201, json: proposal(99) });
    });

    await openPlant(page, "Production");
    await page.getByRole("button", { name: /^08:00.09:00$/ }).click();
    await page.getByRole("button", { name: /^Edit 08:00/ }).click();
    await page
        .getByRole("button", {
            name: /^Remove all 4 entered values for 08:00.09:00$/,
        })
        .click();
    const panel = draft(page);
    await expect(
        panel.getByRole("button", { name: "Send for approval", exact: true }),
    ).toBeEnabled();

    // Staged hour is one unit with one Take out of request button (no per-quarter remove).
    await expect(panel).toContainText(
        "08:00–09:00: the 4 entered values are removed. The meter reading applies: 2.000\u00a0MWh.",
    );
    await expect(
        panel.getByRole("button", { name: /^Take out of request/ }),
    ).toHaveCount(1);
    await expect(
        panel.getByRole("button", { name: /^Remove the correction for 08:/ }),
    ).toHaveCount(0);

    // Taking the hour out of the request clears the draft; re-staging restores all 4 quarters.
    await panel.getByRole("button", { name: /^Take out of request/ }).click();
    await expect(panel).toHaveCount(0);

    await page.getByRole("button", { name: /^Edit 08:00/ }).click();
    await page
        .getByRole("button", {
            name: /^Remove all 4 entered values for 08:00.09:00$/,
        })
        .click();
    await expect(
        panel.getByRole("button", { name: "Send for approval", exact: true }),
    ).toBeEnabled();
    await panel.getByLabel("Reason (optional)").fill("Restore meter hour");
    await panel
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect.poll(() => submissions.length).toBe(1);
    expect(submissions[0]).toMatchObject({
        changes: [
            expect.objectContaining({
                expected_revision_id: 11,
                expected_revert_token: "v1:all4-11",
                action: "revert",
            }),
            expect.objectContaining({
                expected_revision_id: 12,
                expected_revert_token: "v1:all4-12",
                action: "revert",
            }),
            expect.objectContaining({
                expected_revision_id: 13,
                expected_revert_token: "v1:all4-13",
                action: "revert",
            }),
            expect.objectContaining({
                expected_revision_id: 14,
                expected_revert_token: "v1:all4-14",
                action: "revert",
            }),
        ],
    });
});

test("viewer grouped removal handles three quarters with a gap and server-refused previews", async ({
    page,
}) => {
    await member(page, "en");
    const date = "2026-11-09";
    const at = (clock: string) => `${date}T${clock}:00+03:00`;
    const meterAt = (start: string, end: string, energy: number) => ({
        starts_at: at(start),
        ends_at: at(end),
        energy_mwh: energy,
        quality: "valid",
        source_kind: "settlement_injection",
        provisional: false,
    });
    const meter08 = meterAt("08:00", "09:00", 1.8);
    const meter09 = meterAt("09:00", "10:00", 2.0);
    const makeRow = (
        id: number,
        start: string,
        end: string,
        energy: number | null,
        originals: ReturnType<typeof meterAt>[],
    ) => ({
        starts_at: at(start),
        ends_at: at(end),
        effective:
            energy == null
                ? null
                : {
                      energy_mwh: energy,
                      quality: "valid",
                      source: "operator",
                      source_kind: "manual",
                      provisional: false,
                      aggregated: false,
                  },
        observation:
            energy == null
                ? null
                : {
                      id,
                      configuration_id: 31,
                      measurement_basis: "net_export",
                      starts_at: at(start),
                      ends_at: at(end),
                      energy_mwh: energy,
                      quality: "valid",
                      source: "operator",
                      created_at: `${date}T12:00:00Z`,
                      supersedes_id: null,
                      is_reverted: false,
                  },
        provider_originals: originals,
        other_basis_observations: [],
        revision_id: energy == null ? null : id,
        can_edit: false,
        can_revert: false,
        can_propose: true,
        can_propose_revert: energy != null,
        edit_unavailable_reason: "workspace_readonly",
        proposal_unavailable_reason: null,
        pending_request_id: null,
        revert_effective:
            energy == null ? null : { intervals: [], token: `v1:empty-${id}` },
    });

    await page.route("**/api/**/production/?*", (route) =>
        route.fulfill({
            json: {
                plant_id: 11,
                configuration_id: 31,
                timezone: "Europe/Istanbul",
                start_date: date,
                end_date: date,
                resolution_minutes: 60,
                days: [
                    {
                        date,
                        complete: false,
                        total_mwh: null,
                        daylight_windows: [
                            { starts_at: at("08:00"), ends_at: at("10:00") },
                        ],
                    },
                ],
                intervals: [
                    // Hour 08:00-09:00: 3 quarters + gap over provider hour (preview succeeds).
                    makeRow(51, "08:00", "08:15", 0.3, [meter08]),
                    makeRow(52, "08:15", "08:30", 0.4, [meter08]),
                    makeRow(53, "08:30", "08:45", 0.5, [meter08]),
                    makeRow(54, "08:45", "09:00", null, [meter08]),
                    // Hour 09:00-10:00: 3 quarters whose grouped preview the server refuses.
                    makeRow(61, "09:00", "09:15", 0.3, [meter09]),
                    makeRow(62, "09:15", "09:30", 0.4, [meter09]),
                    makeRow(63, "09:30", "09:45", 0.5, [meter09]),
                    makeRow(64, "09:45", "10:00", null, [meter09]),
                ],
            },
        }),
    );

    await page.route("**/production/changes/preview/", (route) => {
        const body = route.request().postDataJSON() as {
            changes: {
                starts_at: string;
                ends_at: string;
                expected_revision_id: number;
            }[];
        };
        if (body.changes.some((c) => c.expected_revision_id === 61)) {
            return route.fulfill({
                status: 400,
                json: {
                    code: "production_partial_hour_coverage",
                    message: "Change all four quarters of this hour together.",
                    fields: {
                        changes: [
                            "Change all four quarters of this hour together.",
                        ],
                    },
                },
            });
        }
        return route.fulfill({
            json: {
                changes: body.changes.map((c) => ({
                    starts_at: c.starts_at,
                    ends_at: c.ends_at,
                    revert_effective: {
                        intervals: [
                            {
                                starts_at: at("08:00"),
                                ends_at: at("09:00"),
                                energy_mwh: 1.8,
                                quality: "valid",
                                source_kind: "meter",
                                provisional: false,
                            },
                        ],
                        token: `v1:three-${c.expected_revision_id}`,
                    },
                })),
            },
        });
    });

    const submissions: Record<string, unknown>[] = [];
    await page.route("**/change-requests/production/", (route) => {
        submissions.push(route.request().postDataJSON());
        return route.fulfill({ status: 201, json: proposal(101) });
    });

    await openPlant(page, "Production");

    // 1. Server-refused group shows server's reason, keeps Send disabled, and submits nothing.
    await page.getByRole("button", { name: /^09:00.10:00$/ }).click();
    await page.getByRole("button", { name: /^Edit 09:00/ }).click();
    await page
        .getByRole("button", {
            name: /^Remove all 3 entered values for 09:00.10:00$/,
        })
        .click();
    const refusedPanel = draft(page);
    await expect(refusedPanel).toContainText(
        "Change all four quarters of this hour together.",
    );
    await expect(
        refusedPanel.getByRole("button", {
            name: "Send for approval",
            exact: true,
        }),
    ).toBeDisabled();
    expect(submissions).toHaveLength(0);
    await refusedPanel
        .getByRole("button", { name: "Discard change request", exact: true })
        .click();

    // 2. Three quarters + gap over provider hour -> offered, previewed, submitted with 3 tokens.
    await page.getByRole("button", { name: /^08:00.09:00$/ }).click();
    await page.getByRole("button", { name: /^Edit 08:00/ }).click();
    await page
        .getByRole("button", {
            name: /^Remove all 3 entered values for 08:00.09:00$/,
        })
        .click();
    const okPanel = draft(page);
    await expect(
        okPanel.getByRole("button", { name: "Send for approval", exact: true }),
    ).toBeEnabled();
    await okPanel
        .getByLabel("Reason (optional)")
        .fill("Restore meter hour after gap");
    await okPanel
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect.poll(() => submissions.length).toBe(1);
    expect(submissions[0]).toMatchObject({
        changes: [
            expect.objectContaining({
                expected_revision_id: 51,
                expected_revert_token: "v1:three-51",
                action: "revert",
            }),
            expect.objectContaining({
                expected_revision_id: 52,
                expected_revert_token: "v1:three-52",
                action: "revert",
            }),
            expect.objectContaining({
                expected_revision_id: 53,
                expected_revert_token: "v1:three-53",
                action: "revert",
            }),
        ],
    });
});

test.describe("quarter request review in UTC", () => {
    test.use({ timezoneId: "UTC" });
    test("quarter request review groups items by hour, shows hour totals, hides unchanged baseline, and collapses requests over two hours at 390px", async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        const kwhThree = {
            ...defaultDisplayUnits,
            energy: "kWh" as const,
            scale: 1000 as const,
            hourly_decimals: 3,
            summary_decimals: 0,
        };
        const date = "2026-11-09";
        const at = (clock: string) => `${date}T${clock}:00+03:00`;
        const qSet = (
            id: number,
            start: string,
            end: string,
            currentKwh: number,
            proposedKwh: number,
            extra: Record<string, unknown> = {},
        ) => ({
            id,
            starts_at: at(start),
            ends_at: at(end),
            action: "set",
            expected_revision_id: id,
            baseline_energy_mwh: currentKwh / 1000,
            baseline_source_kind: "manual",
            current: {
                energy_mwh: currentKwh / 1000,
                quality: "valid",
                source: "operator",
                source_kind: "manual",
                provisional: false,
                aggregated: false,
            },
            automatic: null,
            provider_intervals: [],
            warnings: [],
            proposed: {
                energy_mwh: proposedKwh / 1000,
                quality: "valid",
                source: "operator",
                source_kind: "manual",
                provisional: false,
                aggregated: false,
            },
            revert_effective: null,
            energy_mwh: proposedKwh / 1000,
            quality: "valid",
            source: "operator",
            applied_observation_id: null,
            ...extra,
        });
        const oneHour = {
            ...proposal(201),
            plant_name: "Roof 800 kW",
            proposed_by: { name: "Deniz" },
            item_count: 4,
            period_start: at("08:00"),
            period_end: at("09:00"),
            display_units: kwhThree,
            production_items: [
                qSet(1, "08:00", "08:15", 44, 45.5),
                qSet(2, "08:15", "08:30", 45, 46.2, {
                    proposed: {
                        energy_mwh: 0.0462,
                        quality: "curtailed",
                        source: "operator",
                        source_kind: "manual",
                        provisional: false,
                        aggregated: false,
                    },
                    quality: "curtailed",
                }),
                qSet(3, "08:30", "08:45", 46, 47, {
                    baseline_energy_mwh: 0.043,
                }),
                qSet(4, "08:45", "09:00", 47, 48),
            ],
        };
        const meter08 = {
            starts_at: at("08:00"),
            ends_at: at("09:00"),
            energy_mwh: 0.19,
            quality: "valid" as const,
            source_kind: "meter" as const,
            provisional: false,
        };
        const groupRemoval = {
            ...proposal(202),
            plant_name: "Roof 800 kW",
            proposed_by: { name: "Deniz" },
            item_count: 4,
            period_start: at("08:00"),
            period_end: at("09:00"),
            display_units: kwhThree,
            production_items: [
                ["08:00", "08:15", 11],
                ["08:15", "08:30", 12],
                ["08:30", "08:45", 13],
                ["08:45", "09:00", 14],
            ].map(([start, end, id]) => ({
                id,
                starts_at: at(start as string),
                ends_at: at(end as string),
                action: "revert",
                expected_revision_id: id,
                baseline_energy_mwh: 0.045,
                baseline_source_kind: "manual",
                current: {
                    energy_mwh: 0.045,
                    quality: "valid",
                    source: "operator",
                    source_kind: "manual",
                    provisional: false,
                    aggregated: false,
                },
                automatic: null,
                provider_intervals: [],
                warnings: [],
                proposed: null,
                revert_effective: {
                    intervals: [meter08],
                    token: `v1:grp-${id}`,
                },
                energy_mwh: null,
                quality: "valid",
                source: "operator",
                applied_observation_id: null,
            })),
        };
        const makeHourQuarters = (hour: number, baseId: number, kwh: number) =>
            [0, 15, 30, 45].map((min, idx) => {
                const s = `${String(hour).padStart(2, "0")}:${String(min).padStart(2, "0")}`;
                const eHour = min === 45 ? hour + 1 : hour;
                const eMin = (min + 15) % 60;
                const e = `${String(eHour).padStart(2, "0")}:${String(eMin).padStart(2, "0")}`;
                return qSet(baseId + idx, s, e, kwh, kwh + 1);
            });
        const threeHours = {
            ...proposal(203),
            plant_name: "Roof 800 kW",
            proposed_by: { name: "Deniz" },
            item_count: 12,
            period_start: at("08:00"),
            period_end: at("11:00"),
            display_units: kwhThree,
            production_items: [
                ...makeHourQuarters(8, 301, 40),
                ...makeHourQuarters(9, 311, 50),
                ...makeHourQuarters(10, 321, 60),
            ],
        };

        const wrongUnit = {
            ...threeHours,
            id: 204,
            production_items: threeHours.production_items.map((row) =>
                row.id === 311
                    ? {
                          ...row,
                          warnings: [
                              {
                                  code: "energy_exceeds_capacity",
                                  starts_at: row.starts_at,
                                  ends_at: row.ends_at,
                              },
                          ],
                      }
                    : row,
            ),
        };

        const account = await mockApi(page);
        let refreshable: object = {
            ...threeHours,
            id: 204,
            conflict: { code: "request_conflict", message: "Check again." },
        };
        await page.route("**/change-requests/204/", (route) =>
            route.fulfill({ json: refreshable }),
        );
        await page.route("**/change-requests/?*", (route) =>
            route.fulfill({ json: paged([oneHour, groupRemoval, threeHours]) }),
        );
        await page.route("**/change-requests/201/", (route) =>
            route.fulfill({ json: oneHour }),
        );
        await page.route("**/change-requests/202/", (route) =>
            route.fulfill({ json: groupRemoval }),
        );
        await page.route("**/change-requests/203/", (route) =>
            route.fulfill({ json: threeHours }),
        );

        // 1. One-hour request: open by default, compact, hour total, diff-only secondary lines.
        await page.goto("/app/w/1/inbox/?request=201");
        const linked = page.getByRole("region", { name: "Change request" });
        await expect(linked.locator(".proposal-comparison")).toHaveCount(0);
        await expect(linked).toContainText("Hour total");
        await expect(linked).toContainText("182.000 → 186.700\u00a0kWh");
        await expect(linked).toContainText("08:00–08:15");
        await expect(linked).toContainText("44.000 → 45.500\u00a0kWh");
        await expect(linked).toContainText("Normal → Curtailed");
        // Only the 08:30-08:45 quarter whose baseline differs from current shows "Value when sent".
        await expect(linked.getByText(/Value when sent/)).toHaveCount(1);
        await expect(linked).toContainText("43.000\u00a0kWh");
        // Date and zone appear once at top, never repeated in quarter rows.
        await expect(linked.getByText(/UTC\+3/)).toHaveCount(1);
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(390);

        // 2. Grouped removal request: one line in English.
        await page.goto("/app/w/1/inbox/?request=202");
        await expect(linked).toContainText(
            "08:00–09:00: the 4 entered values are removed. The meter reading applies: 190.000\u00a0kWh.",
        );
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(390);

        // 3. Three-hour request: closed by default, toggleable hour by hour.
        await page.goto("/app/w/1/inbox/?request=203");
        const h08Toggle = linked.getByRole("button", { name: /08:00–09:00/ });
        const h09Toggle = linked.getByRole("button", { name: /09:00–10:00/ });
        const h10Toggle = linked.getByRole("button", { name: /10:00–11:00/ });
        await expect(h08Toggle).toHaveAttribute("aria-expanded", "false");
        await expect(h09Toggle).toHaveAttribute("aria-expanded", "false");
        await expect(h10Toggle).toHaveAttribute("aria-expanded", "false");
        await expect(linked.getByText("08:00–08:15")).toHaveCount(0);
        await h08Toggle.click();
        await expect(h08Toggle).toHaveAttribute("aria-expanded", "true");
        await expect(linked.getByText("08:00–08:15")).toBeVisible();
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(390);

        // An hour opened by hand stays open when a refresh finds a value the plant cannot produce.
        await page.goto("/app/w/1/inbox/?request=204");
        await h09Toggle.click();
        await expect(h09Toggle).toHaveAttribute("aria-expanded", "true");
        refreshable = wrongUnit;
        await linked
            .getByRole("button", { name: "Refresh details", exact: true })
            .click();
        await expect(
            linked.getByText(/This value is more than the plant can produce/),
        ).toBeVisible();
        await expect(h09Toggle).toHaveAttribute("aria-expanded", "true");

        // An hour with a value the plant cannot produce opens by itself.
        await page.goto("/app/w/1/inbox/?request=204");
        await expect(h08Toggle).toHaveAttribute("aria-expanded", "false");
        await expect(h09Toggle).toHaveAttribute("aria-expanded", "true");
        await expect(
            linked.getByText(/This value is more than the plant can produce/),
        ).toHaveCount(1);
        await h09Toggle.click();
        await expect(h09Toggle).toHaveAttribute("aria-expanded", "false");

        // 4. Turkish grouped removal and hour total wording.
        account.current = accountWith({ language_preference: "tr" });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language: "tr" },
            }),
        );
        await page.goto("/app/w/1/inbox/?request=202");
        const linkedTr = page.getByRole("region", {
            name: "Değişiklik talebi",
        });
        await expect(linkedTr).toContainText(
            "08:00–09:00: girilen 4 değer kaldırılır. Sayaç değeri geçerli olur: 190,000\u00a0kWh.",
        );
        await page.goto("/app/w/1/inbox/?request=201");
        await expect(linkedTr).toContainText("Saat toplamı");
        await page.goto("/app/w/1/inbox/?request=204");
        await expect(linkedTr).toContainText(
            "Bu değer santralin üretebileceğinden yüksek. Birimi kontrol edin.",
        );
        await page.goto("/app/w/1/inbox/?request=201");
        await expect(linkedTr).toContainText("182,000 → 186,700\u00a0kWh");
    });
});

for (const { timezoneId, expectOffset } of [
    { timezoneId: "UTC", expectOffset: true },
    { timezoneId: "Europe/Istanbul", expectOffset: false },
] as const) {
    test.describe(`production change review cards in ${timezoneId}`, () => {
        test.use({ timezoneId });

        test(`production change review cards start with plant name, proposer, and ${expectOffset ? "zoned" : "local"} period and meter evidence when opened by link or from the list at 390px`, async ({
            page,
        }) => {
            await page.clock.install({
                time: new Date("2026-11-15T12:00:00Z"),
            });
            await page.setViewportSize({ width: 390, height: 844 });
            await mockApi(page);
            const hourlyItem = {
                ...proposal(301),
                plant_name: "North solar",
                proposed_by: { name: "Aylin" },
                period_start: "2026-11-09T08:00:00+03:00",
                period_end: "2026-11-09T09:00:00+03:00",
                item_count: 1,
                production_items: [
                    {
                        ...proposal(301).production_items[0]!,
                        starts_at: "2026-11-09T08:00:00+03:00",
                        ends_at: "2026-11-09T09:00:00+03:00",
                        provider_intervals: [
                            {
                                starts_at: "2026-11-09T08:00:00+03:00",
                                ends_at: "2026-11-09T09:00:00+03:00",
                                energy_mwh: 1,
                                quality: "valid",
                                source_kind: "settlement_injection",
                            },
                        ],
                    },
                ],
            };
            await page.route("**/change-requests/?*", (route) =>
                route.fulfill({ json: paged([hourlyItem]) }),
            );
            await page.route("**/change-requests/301/", (route) =>
                route.fulfill({ json: hourlyItem }),
            );

            const expectedPeriod = expectOffset
                ? "9 Nov, 08:00–09:00 (UTC+3)"
                : "9 Nov, 08:00–09:00";
            const expectedMeter = expectOffset
                ? "9 Nov, 08:00 (UTC+3) – 9 Nov, 09:00 (UTC+3): 1.000\xa0MWh"
                : "9 Nov, 08:00 – 9 Nov, 09:00: 1.000\xa0MWh";

            await page.goto("/app/w/1/inbox/?request=301");
            const linked = page.getByRole("region", { name: "Change request" });
            await expect(linked).toContainText("North solar");
            await expect(linked).toContainText("Aylin");
            await expect(linked).toContainText(expectedPeriod);
            if (!expectOffset) {
                await expect(linked).not.toContainText("UTC+3");
            }
            await linked.getByText("Meter readings", { exact: true }).click();
            await expect(linked.locator("details li")).toHaveText(
                expectedMeter,
            );
            // Hourly plant keeps today's per-interval comparison card.
            await expect(linked.locator(".proposal-comparison")).toHaveCount(1);
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBeLessThanOrEqual(390);

            // Opened from the list shows the same facts at the top of the card.
            await page.goto("/app/w/1/inbox/");
            const card = page.locator("article.inbox-card").first();
            await expect(card).toContainText("North solar");
            await expect(card).toContainText("Aylin");
            await expect(card).toContainText(expectedPeriod);
            if (!expectOffset) {
                await expect(card).not.toContainText("UTC+3");
            }
            await card.getByText("Meter readings", { exact: true }).click();
            await expect(card.locator("details li")).toHaveText(expectedMeter);
        });
    });
}

test("staged quarter hours act as one unit with a single Take out of request control at 390px", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const kwhThree = {
        ...defaultDisplayUnits,
        energy: "kWh" as const,
        scale: 1000 as const,
        hourly_decimals: 3,
        summary_decimals: 0,
    };
    const date = "2026-11-09";
    const at = (clock: string) => `${date}T${clock}:00+03:00`;
    const providerH08 = {
        starts_at: at("08:00"),
        ends_at: at("09:00"),
        energy_mwh: 0.19,
        quality: "valid",
        source_kind: "settlement_injection",
        provisional: false,
    };
    const slots = [
        ["08:00", "08:15", 11, 0.044],
        ["08:15", "08:30", 12, 0.045],
        ["08:30", "08:45", 13, 0.046],
        ["08:45", "09:00", 14, 0.047],
    ] as const;

    const setup = async (language: "en" | "tr") => {
        await member(page, language);
        await page.route("**/api/tenants/1/sites/", (route) =>
            route.fulfill({
                json: paged([
                    { ...region, plant: { ...plant, display_units: kwhThree } },
                ]),
            }),
        );
        await page.route("**/api/**/production/?*", (route) =>
            route.fulfill({
                json: {
                    plant_id: 11,
                    configuration_id: 31,
                    timezone: "Europe/Istanbul",
                    start_date: date,
                    end_date: date,
                    resolution_minutes: 60,
                    days: [
                        {
                            date,
                            complete: true,
                            total_mwh: 0.182,
                            daylight_windows: [
                                {
                                    starts_at: at("07:00"),
                                    ends_at: at("17:00"),
                                },
                            ],
                        },
                    ],
                    intervals: slots.map(([start, end, id, energy]) => ({
                        starts_at: at(start),
                        ends_at: at(end),
                        effective: {
                            energy_mwh: energy,
                            quality: "valid",
                            source: "operator",
                            source_kind: "manual",
                            provisional: false,
                            aggregated: false,
                        },
                        observation: {
                            id,
                            configuration_id: 31,
                            measurement_basis: "net_export",
                            starts_at: at(start),
                            ends_at: at(end),
                            energy_mwh: energy,
                            quality: "valid",
                            source: "operator",
                            created_at: `${date}T12:00:00Z`,
                            supersedes_id: null,
                            is_reverted: false,
                        },
                        provider_originals: [providerH08],
                        other_basis_observations: [],
                        revision_id: id,
                        can_edit: false,
                        can_revert: false,
                        can_propose: true,
                        can_propose_revert: true,
                        edit_unavailable_reason: "workspace_readonly",
                        proposal_unavailable_reason: null,
                        pending_request_id: null,
                        revert_effective: {
                            intervals: [],
                            token: `v1:empty-${id}`,
                        },
                    })),
                },
            }),
        );
        await page.route("**/production/changes/preview/", (route) => {
            const body = route.request().postDataJSON() as {
                changes: {
                    starts_at: string;
                    ends_at: string;
                    expected_revision_id: number;
                }[];
            };
            return route.fulfill({
                json: {
                    changes: body.changes.map((c) => ({
                        starts_at: c.starts_at,
                        ends_at: c.ends_at,
                        revert_effective: {
                            intervals: [
                                {
                                    starts_at: at("08:00"),
                                    ends_at: at("09:00"),
                                    energy_mwh: 0.19,
                                    quality: "valid",
                                    source_kind: "meter",
                                    provisional: false,
                                },
                            ],
                            token: `v1:all4-${c.expected_revision_id}`,
                        },
                    })),
                },
            });
        });
    };

    await setup("en");
    await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
    await page.getByRole("button", { name: /^08:00.09:00$/ }).click();
    await page.getByRole("button", { name: /^Edit 08:00/ }).click();
    await page
        .getByRole("button", {
            name: /^Remove all 4 entered values for 08:00.09:00$/,
        })
        .click();

    const panel = draft(page);
    await expect(panel).toContainText(
        "08:00–09:00: the 4 entered values are removed. The meter reading applies: 190.000\u00a0kWh.",
    );
    await expect(
        panel.getByRole("button", { name: /^Take out of request/ }),
    ).toHaveCount(1);
    await expect(panel.getByRole("button", { name: /^Remove/ })).toHaveCount(0);
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(390);
    await panel.getByRole("button", { name: /^Take out of request/ }).click();
    await expect(panel).toHaveCount(0);

    // Stage 4 changed quarters -> one hour unit with 4 editable quarter lines and one Take out of request button.
    for (const [start, , , energy] of slots) {
        await page
            .getByRole("button", { name: new RegExp(`^Edit ${start}`) })
            .click();
        await page
            .locator(".production-row-editor input")
            .fill(String(energy * 1000 + 1));
        await page
            .getByRole("button", { name: "Add to change request", exact: true })
            .click();
    }
    await expect(panel).toContainText("08:00–09:00");
    await expect(panel).toContainText("186.000\u00a0kWh");
    await expect(
        panel.getByRole("button", { name: /^Edit the correction for 08:/ }),
    ).toHaveCount(4);
    await expect(
        panel.getByRole("button", { name: /^Take out of request/ }),
    ).toHaveCount(1);
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(390);

    // Turkish grouped removal wording and button label.
    await setup("tr");
    await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
    await page.getByRole("button", { name: /^08:00.09:00$/ }).click();
    await page.getByRole("button", { name: /08:00.08:15.*düzenle/ }).click();
    await page
        .getByRole("button", {
            name: /^08:00.09:00 için girilen 4 değerin tamamını kaldır$/,
        })
        .click();
    const panelTr = page.locator(".production-proposal");
    await expect(panelTr).toContainText(
        "08:00–09:00: girilen 4 değer kaldırılır. Sayaç değeri geçerli olur: 190,000\u00a0kWh.",
    );
    await expect(
        panelTr.getByRole("button", { name: /^Talepten çıkar/ }),
    ).toHaveCount(1);
});

test("coverage refusal in the change request panel offers to add the other quarters of the hour without Try again at 390px", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const date = "2026-11-09";
    const at = (clock: string) => `${date}T${clock}:00+03:00`;
    const meter08 = {
        starts_at: at("08:00"),
        ends_at: at("09:00"),
        energy_mwh: 0.19,
        quality: "valid",
        source_kind: "settlement_injection",
        provisional: false,
    };
    const makeRow = (
        id: number,
        start: string,
        end: string,
        energy: number | null,
    ) => ({
        starts_at: at(start),
        ends_at: at(end),
        effective:
            energy == null
                ? null
                : {
                      energy_mwh: energy,
                      quality: "valid",
                      source: "operator",
                      source_kind: "manual",
                      provisional: false,
                      aggregated: false,
                  },
        observation:
            energy == null
                ? null
                : {
                      id,
                      configuration_id: 31,
                      measurement_basis: "net_export",
                      starts_at: at(start),
                      ends_at: at(end),
                      energy_mwh: energy,
                      quality: "valid",
                      source: "operator",
                      created_at: `${date}T12:00:00Z`,
                      supersedes_id: null,
                      is_reverted: false,
                  },
        provider_originals: [meter08],
        other_basis_observations: [],
        revision_id: energy == null ? null : id,
        can_edit: false,
        can_revert: false,
        can_propose: true,
        can_propose_revert: energy != null,
        edit_unavailable_reason: "workspace_readonly",
        proposal_unavailable_reason: null,
        pending_request_id: null,
        revert_effective:
            energy == null ? null : { intervals: [], token: `v1:empty-${id}` },
    });

    for (const language of ["en", "tr"] as const) {
        let fourthArrived = false;
        await member(page, language);
        await page.route("**/api/**/production/?*", (route) =>
            route.fulfill({
                json: {
                    plant_id: 11,
                    configuration_id: 31,
                    timezone: "Europe/Istanbul",
                    start_date: date,
                    end_date: date,
                    resolution_minutes: 60,
                    days: [
                        {
                            date,
                            complete: fourthArrived,
                            total_mwh: fourthArrived ? 0.18 : null,
                            daylight_windows: [
                                {
                                    starts_at: at("08:00"),
                                    ends_at: at("09:00"),
                                },
                            ],
                        },
                    ],
                    intervals: [
                        makeRow(81, "08:00", "08:15", 0.045),
                        makeRow(82, "08:15", "08:30", 0.045),
                        makeRow(83, "08:30", "08:45", 0.045),
                        makeRow(
                            84,
                            "08:45",
                            "09:00",
                            fourthArrived ? 0.045 : null,
                        ),
                    ],
                },
            }),
        );
        await page.route("**/production/changes/preview/", (route) => {
            const body = route.request().postDataJSON() as {
                changes: {
                    starts_at: string;
                    ends_at: string;
                    expected_revision_id: number;
                }[];
            };
            if (body.changes.length < 4) {
                fourthArrived = true;
                return route.fulfill({
                    status: 400,
                    json: {
                        code: "production_partial_hour_coverage",
                        message:
                            language === "tr"
                                ? "Bu saatin dört çeyreğini birlikte değiştirin."
                                : "Change all four quarters of this hour together.",
                        fields: {
                            changes: [
                                language === "tr"
                                    ? "Bu saatin dört çeyreğini birlikte değiştirin."
                                    : "Change all four quarters of this hour together.",
                            ],
                        },
                    },
                });
            }
            return route.fulfill({
                json: {
                    changes: body.changes.map((c) => ({
                        starts_at: c.starts_at,
                        ends_at: c.ends_at,
                        revert_effective: {
                            intervals: [
                                {
                                    starts_at: at("08:00"),
                                    ends_at: at("09:00"),
                                    energy_mwh: 0.19,
                                    quality: "valid",
                                    source_kind: "meter",
                                    provisional: false,
                                },
                            ],
                            token: `v1:all4-${c.expected_revision_id}`,
                        },
                    })),
                },
            });
        });

        await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
        await page.getByRole("button", { name: /^08:00.09:00$/ }).click();
        await page
            .getByRole("button", {
                name:
                    language === "tr" ? /08:00.08:15.*düzenle/ : /^Edit 08:00/,
            })
            .click();
        await page
            .getByRole("button", {
                name:
                    language === "tr"
                        ? /^08:00.09:00 için girilen 3 değerin tamamını kaldır$/
                        : /^Remove all 3 entered values for 08:00.09:00$/,
            })
            .click();

        const panel = page.locator(".production-proposal");
        const offerButton = panel.getByRole("button", {
            name:
                language === "tr"
                    ? "08:00–09:00 saatinin diğer çeyreklerini ekle"
                    : "Add the other quarters of 08:00–09:00",
            exact: true,
        });
        await expect(offerButton).toBeVisible();
        await expect(
            panel.getByRole("button", {
                name: language === "tr" ? "Tekrar dene" : "Try again",
                exact: true,
            }),
        ).toHaveCount(0);
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(390);

        await offerButton.click();
        await expect(
            panel.getByRole("button", {
                name: language === "tr" ? "Onaya gönder" : "Send for approval",
                exact: true,
            }),
        ).toBeEnabled();
    }
});

for (const language of ["en", "tr"] as const) {
    test(`the inbox shows Expected return for partial outage proposals and clears it on resolve in ${language}`, async ({
        page,
    }) => {
        await page.clock.install({ time: new Date("2026-12-10T12:00:00Z") });
        const en = language === "en";
        const words = partialWords[language];
        const expectedLabel = en ? "Expected return" : "Beklenen dönüş günü";
        const dayBefore = en ? "16 Dec" : "16 Aralık";
        const dayAfter = en ? "20 Dec" : "20 Aralık";
        const account = await mockApi(page);
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language },
            }),
        );
        const updateItem = {
            ...proposal(31),
            kind: "incident",
            production_items: [],
            status: "pending",
            can_review: true,
            decision_reason: "",
            conflict: null,
            incident: {
                action: "update",
                incident_id: 4,
                expected_revision: 1,
                values: {
                    ...partialBefore,
                    effect: "reduced_capacity",
                    stations_out: [],
                    available_dc_mw: 122,
                    expected_return_on: "2026-12-20",
                },
                ends_at: null,
                before: {
                    ...partialBefore,
                    effect: "reduced_capacity",
                    stations_out: [],
                    available_dc_mw: 122,
                    expected_return_on: "2026-12-16",
                },
                applied_revision_id: null,
            },
        };
        const resolveItem = {
            ...proposal(32),
            kind: "incident",
            production_items: [],
            status: "pending",
            can_review: true,
            decision_reason: "",
            conflict: null,
            incident: {
                action: "resolve",
                incident_id: 4,
                expected_revision: 1,
                values: null,
                ends_at: "2026-12-15T21:00:00Z",
                before: {
                    ...partialBefore,
                    effect: "reduced_capacity",
                    stations_out: [],
                    available_dc_mw: 122,
                    expected_return_on: "2026-12-16",
                },
                applied_revision_id: null,
            },
        };
        const fullItem = {
            ...proposal(33),
            kind: "incident",
            production_items: [],
            status: "pending",
            can_review: true,
            decision_reason: "",
            conflict: null,
            incident: {
                action: "update",
                incident_id: 5,
                expected_revision: 1,
                values: {
                    ...partialBefore,
                    effect: "plant_stopped",
                    stations_out: [],
                    available_dc_mw: null,
                    expected_return_on: null,
                },
                ends_at: null,
                before: {
                    ...partialBefore,
                    effect: "plant_stopped",
                    stations_out: [],
                    available_dc_mw: null,
                    expected_return_on: null,
                },
                applied_revision_id: null,
            },
        };
        const metadataOnlyItem = {
            ...proposal(34),
            kind: "incident",
            production_items: [],
            status: "pending",
            can_review: true,
            decision_reason: "",
            conflict: null,
            incident: {
                action: "update",
                incident_id: 6,
                expected_revision: 1,
                values: {
                    ...partialBefore,
                    kind: "panels",
                    title: "Renamed panel loss",
                    notes: "Updated note only",
                    effect: "reduced_capacity",
                    stations_out: [],
                    available_dc_mw: 122,
                    expected_return_on: "2026-12-16",
                },
                ends_at: null,
                before: {
                    ...partialBefore,
                    effect: "reduced_capacity",
                    stations_out: [],
                    available_dc_mw: 122,
                    expected_return_on: "2026-12-16",
                },
                applied_revision_id: null,
            },
        };
        const createItem = {
            ...proposal(35),
            kind: "incident",
            production_items: [],
            status: "pending",
            can_review: true,
            decision_reason: "",
            conflict: null,
            incident: {
                action: "create",
                incident_id: null,
                expected_revision: null,
                values: {
                    ...partialBefore,
                    effect: "reduced_capacity",
                    stations_out: [],
                    available_dc_mw: 122,
                    expected_return_on: "2026-12-20",
                },
                ends_at: null,
                before: null,
                applied_revision_id: null,
            },
        };
        const capacityUpdateItem = {
            ...proposal(36),
            kind: "incident",
            production_items: [],
            status: "pending",
            can_review: true,
            decision_reason: "",
            conflict: null,
            incident: {
                action: "update",
                incident_id: 7,
                expected_revision: 1,
                values: {
                    ...partialBefore,
                    effect: "reduced_capacity",
                    stations_out: [],
                    available_dc_mw: 118,
                    expected_return_on: "2026-12-20",
                },
                ends_at: null,
                before: {
                    ...partialBefore,
                    effect: "reduced_capacity",
                    stations_out: [],
                    available_dc_mw: 122,
                    expected_return_on: "2026-12-16",
                },
                applied_revision_id: null,
            },
        };
        const allItems = [
            updateItem,
            resolveItem,
            fullItem,
            metadataOnlyItem,
            createItem,
            capacityUpdateItem,
        ];
        await page.route("**/change-requests/?*", (route) =>
            route.fulfill({ json: paged(allItems) }),
        );
        for (const item of allItems)
            await page.route(`**/change-requests/${item.id}/`, (route) =>
                route.fulfill({ json: item }),
            );

        await page.goto("/app/w/1/inbox/");
        const detailRow = (id: number) =>
            page
                .locator(`#request-${id} .incident-proposal-values > div`)
                .filter({
                    has: page.locator("dt", { hasText: expectedLabel }),
                });

        // Open expected-day-only update (first card) -> shows before/after expected days and NO forecast-impact notice.
        const cards = page.locator("article.inbox-card");
        await cards
            .nth(0)
            .getByRole("button", { name: words.details, exact: true })
            .click();
        await expect(detailRow(31).locator("dd")).toHaveText(
            words.value(dayBefore, dayAfter),
        );
        await expect(
            page
                .locator("#request-31")
                .getByText(words.notice, { exact: true }),
        ).toHaveCount(0);
        await expect(
            page
                .locator("#request-31")
                .getByText(words.immediate, { exact: true }),
        ).toHaveCount(0);

        // Open resolve proposal (second card) -> shows before expected day cleared to —.
        await cards
            .nth(1)
            .getByRole("button", { name: words.details, exact: true })
            .click();
        await expect(detailRow(32).locator("dd")).toHaveText(
            words.value(dayBefore, "—"),
        );

        // Open unchanged full outage update (third card) -> hides unchanged rows and shows NO impact notice.
        await cards
            .nth(2)
            .getByRole("button", { name: words.details, exact: true })
            .click();
        await expect(page.locator("#request-33")).toBeVisible();
        await expect(
            page.locator("#request-33 .incident-proposal-values"),
        ).toHaveCount(0);
        await expect(detailRow(33)).toHaveCount(0);
        await expect(
            page
                .locator("#request-33")
                .getByText(words.immediate, { exact: true }),
        ).toHaveCount(0);

        // Open title/notes/kind-only partial update (fourth card) -> shows NO forecast-impact notice.
        await cards
            .nth(3)
            .getByRole("button", { name: words.details, exact: true })
            .click();
        await expect(
            page.locator("#request-34 .incident-proposal-values"),
        ).toBeVisible();
        await expect(
            page
                .locator("#request-34")
                .getByText(words.notice, { exact: true }),
        ).toHaveCount(0);

        // Open partial creation (fifth card) -> keeps the forecast-impact notice.
        await cards
            .nth(4)
            .getByRole("button", { name: words.details, exact: true })
            .click();
        await expect(
            page
                .locator("#request-35")
                .getByText(words.notice, { exact: true }),
        ).toBeVisible();

        // Open partial update changing available panel capacity (sixth card) -> keeps the forecast-impact notice.
        await cards
            .nth(5)
            .getByRole("button", { name: words.details, exact: true })
            .click();
        await expect(
            page
                .locator("#request-36")
                .getByText(words.notice, { exact: true }),
        ).toBeVisible();
    });
}

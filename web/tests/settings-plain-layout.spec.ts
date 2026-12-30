import { sessionAnswer } from "./support/session";
import { expect, test } from "./support/test";
import {
    firstAccount,
    mockApi,
    paged,
    plant,
    region,
} from "./support/workspace";

test("Settings opens Forecast email first with one-line deliveries and labeled quota", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/regions/11/reminders/", (route) =>
        route.fulfill({
            json: {
                enabled: true,
                state: "sending",
                send_time: "09:00",
                updates: "plan",
                next_send_at: null,
                files_plan: true,
                language: "en",
                include_workspace_members: true,
                hide_recipients: false,
                recipient_count: 2,
                recipient_limit: 20,
                revision: 1,
                member_set: "m1",
                addresses: {
                    workspace_recipients: ["owner@example.com"],
                    recipients: ["ops@example.com"],
                    members: [
                        {
                            address: "owner@example.com",
                            kind: "administrator",
                            role: null,
                            placement: "to",
                            memberships: [1],
                        },
                    ],
                    added: [
                        {
                            address: "ops@example.com",
                            eligible: true,
                            role: null,
                            placement: "bcc",
                            memberships: [],
                        },
                    ],
                },
                deliveries: [
                    {
                        id: 10,
                        scheduled_for: "2026-06-01T06:00:00Z",
                        status: "sent",
                        forecast_status: "current",
                        collected_at: "2026-06-01T05:45:00Z",
                        sent_at: "2026-06-01T06:01:00Z",
                        last_error: "",
                        recipient_count: 2,
                        recipients: ["owner@example.com", "ops@example.com"],
                        recipient_roles: [
                            { address: "owner@example.com", role: "to" },
                            { address: "ops@example.com", role: "bcc" },
                        ],
                    },
                    {
                        id: 11,
                        is_update: false,
                        scheduled_for: "2026-06-02T06:00:00Z",
                        status: "failed",
                        forecast_status: "current",
                        collected_at: null,
                        sent_at: null,
                        last_error: "mail_not_sent",
                        recipient_count: 2,
                        recipients: ["owner@example.com"],
                        recipient_roles: [
                            { address: "owner@example.com", role: "to" },
                        ],
                    },
                ],
            },
        }),
    );

    await page.goto("/app/w/1/plants/11/settings/");
    const nav = page.getByRole("navigation", { name: "Plant settings" });
    await expect(nav.getByRole("button")).toHaveText([
        "Forecast email",
        "Technical details",
        "Licence and sales",
    ]);
    await expect(
        page.getByRole("heading", { name: "Forecast email" }),
    ).toHaveClass(/sr-only/);

    await expect(
        page.getByText("Recipients (2 of at most 20)", { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText("If a member changes their sign-in email", {
            exact: false,
        }),
    ).toHaveCount(0);

    const historyPanel = page.locator("details.panel", {
        has: page.locator("summary", { hasText: "Forecast email history" }),
    });
    await historyPanel.locator("> summary").click();
    await expect(page.locator("table")).toHaveCount(0);
    const items = historyPanel.locator("ul > li");
    await expect(items).toHaveCount(2);
    const sentItem = items.nth(0);
    const failedItem = items.nth(1);
    const sentSummary = sentItem.locator("details > summary");
    const failedSummary = failedItem.locator("details > summary");
    await expect(sentSummary).toContainText("1 Jun 2026, 09:00");
    await expect(sentSummary).toContainText("Sent");
    await expect(sentItem).not.toContainText("08:45");
    await expect(sentItem).not.toContainText("09:01");
    await expect(sentItem).not.toContainText(
        "The email service could not be reached.",
    );
    await expect(failedSummary).toContainText("2 Jun 2026, 09:00");
    await expect(failedSummary).toContainText("Not sent");
    await expect(
        failedItem.getByText("The email service could not be reached."),
    ).toBeVisible();
    await expect(sentItem.getByText("owner@example.com")).toBeHidden();
    await sentSummary.click();
    await expect(sentItem.getByText("owner@example.com")).toBeVisible();
});

test("Technical details includes location row, forecast period, registration mounting labels and omits absent equipment", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    plant: {
                        ...plant,
                        capacity: {
                            ...plant.capacity,
                            rows: [
                                {
                                    ...plant.capacity.rows[0]!,
                                    storage: {
                                        present: null,
                                        power_mw: null,
                                        energy_mwh: null,
                                        coupling: null,
                                        charges_from_grid: null,
                                        in_licence: null,
                                        in_market_unit: null,
                                    },
                                    other_generation: {
                                        present: false,
                                        kind: null,
                                        power_mw: null,
                                        in_licence: null,
                                        in_market_unit: null,
                                    },
                                    field_sources: {
                                        ...plant.capacity.rows[0]!
                                            .field_sources,
                                        inverter_capacity_mw: "assumed",
                                    },
                                },
                            ],
                        },
                    },
                },
            ]),
        }),
    );
    await page.route("**/regions/11/location-change-requests/", (route) =>
        route.fulfill({
            json: paged([
                {
                    id: 5,
                    latitude: 36.9,
                    longitude: 30.7,
                    status: "approved",
                    reason: "",
                    decision_reason: "",
                    reviewed_at: "2026-03-03T10:00:00Z",
                    created_at: "2026-03-02T10:00:00Z",
                },
            ]),
        }),
    );

    await page.goto("/app/w/1/plants/11/settings/?view=configuration");
    await expect(
        page.getByRole("heading", { name: "Technical details" }),
    ).toHaveClass(/sr-only/);
    await expect(
        page.getByRole("heading", { name: "Location", exact: true }),
    ).toHaveClass(/sr-only/);
    await expect(page.getByText("Location 36.9°, 30.7°")).toBeVisible();
    await expect(
        page.getByText("Location change approved on", { exact: false }),
    ).toHaveCount(0);
    await page.getByRole("button", { name: "Change", exact: true }).click();
    await expect(
        page.getByText(
            "Forecasts continue here while the request waits; once the move is approved, the plant returns to review at the new location.",
        ),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Send for approval", exact: true }),
    ).toBeVisible();

    await expect(
        page.getByRole("heading", { name: "Forecast period" }),
    ).toBeVisible();
    await expect(
        page.getByRole("radio", { name: "Single-axis tracker" }),
    ).toBeVisible();
    await expect(
        page.getByRole("radio", { name: "On the ground, fixed" }),
    ).toBeVisible();
    await expect(page.getByText("Storage on site")).toHaveCount(0);
    await expect(page.getByText("Other generation on site")).toHaveCount(0);
    await expect(
        page.getByText("If an assumed value is wrong, write to us:", {
            exact: false,
        }),
    ).toBeVisible();
});

for (const language of ["en", "tr"] as const)
    test(`the three settings tabs stand in one row on a phone (${language})`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await mockApi(page);
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionAnswer(firstAccount, null), language },
            }),
        );
        for (const view of ["reminders", "sales"]) {
            await page.goto(`/app/w/1/plants/11/settings/?view=${view}`);
            const tabs = page.locator(".subnav button");
            await expect(tabs).toHaveCount(3);
            const boxes = await tabs.evaluateAll((all) =>
                all.map((tab) => {
                    const { top, height } = tab.getBoundingClientRect();
                    return [top, height];
                }),
            );
            expect(new Set(boxes.map(([top]) => top)).size).toBe(1);
            for (const [, height] of boxes) expect(height).toBeLessThan(50);
        }
    });

test("Licence and sales shows only product-read fields and a plain empty state", async ({
    page,
}) => {
    await mockApi(page);
    await page.goto("/app/w/1/plants/11/settings/?view=sales");
    await expect(
        page.getByRole("heading", { name: "Licence and sales" }),
    ).toHaveClass(/sr-only/);
    await expect(page.getByText("Not declared yet.")).toBeVisible();
    await expect(page.getByText("Forecasts do not wait for this.")).toHaveCount(
        0,
    );

    await page.getByRole("button", { name: "Add licence and sales" }).click();
    await page.getByRole("radio", { name: "Licensed", exact: true }).check();
    await expect(
        page.getByLabel("Licensed electrical power (MWe)"),
    ).toHaveCount(0);
    await expect(page.getByLabel("Connection power (MW)")).toHaveCount(0);
    await expect(page.getByLabel("Sales or support scheme")).toHaveCount(0);
    await expect(page.getByLabel("Grid connection level")).toBeVisible();

    await page.getByRole("radio", { name: "Unlicensed", exact: true }).check();
    await expect(page.getByLabel("Call letter reference")).toHaveCount(0);
    await expect(page.getByText("Grid connection level")).toHaveCount(0);
    await expect(
        page.getByRole("group", {
            name: "Does its own site use the energy first?",
        }),
    ).toBeVisible();
});

test("Pending and rejected plant screens use short notices and omit complete-record panel", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    status: "pending",
                    plant: {
                        ...plant,
                        current_configuration: null,
                        parameters: {
                            ...plant.parameters,
                            forecast_reasons: [
                                {
                                    code: "in_review",
                                    actor: "platform_admin",
                                    first_day: null,
                                    missing_field: null,
                                    remedy: null,
                                    after_approval: false,
                                    mount_kind: null,
                                    other_description: null,
                                    storage_present: null,
                                    other_generation_present: null,
                                    progress: null,
                                },
                                {
                                    code: "no_production_data",
                                    actor: "workspace_admin",
                                    first_day: null,
                                    missing_field: null,
                                    remedy: "market_code",
                                    after_approval: false,
                                    mount_kind: null,
                                    other_description: null,
                                    storage_present: null,
                                    other_generation_present: null,
                                    progress: null,
                                },
                            ],
                        },
                        capacity: {
                            ...plant.capacity,
                            rows: [
                                {
                                    ...plant.capacity.rows[0]!,
                                    export_limit_mw: null,
                                },
                            ],
                        },
                    },
                },
            ]),
        }),
    );

    await page.goto("/app/w/1/plants/11/forecast/");
    await expect(
        page.getByText("No production data yet. Add the EIC code."),
    ).toBeVisible();
    await expect(
        page.getByRole("heading", { name: "Complete the record" }),
    ).toHaveCount(0);
});

test("Rejected plant combines reason and instruction into one line", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    status: "rejected",
                    review_reason: "Coordinates point to a road.",
                    plant: {
                        ...plant,
                        current_configuration: null,
                    },
                },
            ]),
        }),
    );

    await page.goto("/app/w/1/plants/11/forecast/");
    await expect(
        page.getByText(
            "Pyracast did not approve this plant: Coordinates point to a road. Correct it and send it for approval again.",
            { exact: true },
        ),
    ).toBeVisible();
    await expect(
        page.getByRole("heading", { name: "Submitted record" }),
    ).toBeVisible();

    const notice = page.locator(".notice.warning", {
        hasText: "Pyracast did not approve this plant",
    });
    await expect(notice.getByRole("button")).toHaveText([
        "Correct the details",
        "Send for approval again",
    ]);
    await notice.getByRole("button", { name: "Correct the details" }).click();
    await expect(page).toHaveURL(
        "/app/w/1/plants/11/settings/?view=configuration",
    );
    await expect(notice.getByRole("button")).toHaveText([
        "Send for approval again",
    ]);
});

for (const language of ["en", "tr"] as const)
    for (const width of [390, 1440])
        test(`dual-axis settings persist after reload (${language}, ${width})`, async ({
            page,
        }) => {
            const tr = language === "tr";
            await page.setViewportSize({ width, height: 844 });
            await mockApi(page);
            await page.route("**/api/session/", (route) =>
                route.fulfill({
                    json: { ...sessionAnswer(firstAccount, null), language },
                }),
            );
            let saved = plant;
            await page.route("**/api/tenants/1/sites/", (route) =>
                route.fulfill({ json: paged([{ ...region, plant: saved }]) }),
            );
            await page.route("**/plants/21/", async (route) => {
                const body = route.request().postDataJSON();
                expect(body.mounting_type).toBe("dual_axis");
                saved = {
                    ...plant,
                    parameters_revision: 2,
                    parameters: {
                        ...plant.parameters,
                        mounting_type: body.mounting_type,
                    },
                };
                await route.fulfill({ json: saved });
            });
            await page.goto("/app/w/1/plants/11/settings/?view=configuration");
            const dual = page.getByRole("radio", {
                name: tr ? "Çift eksenli takipçi" : "Dual-axis tracker",
            });
            await dual.check();
            await page
                .getByRole("button", {
                    name: tr
                        ? "Teknik bilgileri kaydet"
                        : "Save technical details",
                })
                .click();
            await expect.poll(() => saved.parameters_revision).toBe(2);
            await page.reload();
            await expect(dual).toBeChecked();
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBeLessThanOrEqual(width);
        });

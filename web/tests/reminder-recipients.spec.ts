import type { Request } from "@playwright/test";
import { expect, test, type Page } from "./support/test";
import {
    accountWith,
    mockApi,
    openReminders,
    paged,
    reminderApi,
    sessionIdentity,
    tenantRow,
    user,
} from "./support/workspace";
import { errorBody } from "./support/errors";

test("shared reminder recipients and email language survive administrator transfer", async ({
    page,
}, testInfo) => {
    let role = "admin";
    const { account } = await reminderApi(page, {
        enabled: true,
        viewer: () => role === "viewer",
    });
    await page.setViewportSize({ width: 320, height: 900 });
    let saves = 0;
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "en" },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([{ id: 1, name: "Sunfield Energy", role }]),
        }),
    );
    await page.route("**/reminders/", (route) => {
        if (route.request().method() === "PUT") saves++;
        return route.fallback();
    });
    await openReminders(page);
    await page.getByLabel("Email language", { exact: true }).selectOption("tr");
    const outgoing = page.waitForRequest(
        (request) =>
            request.method() === "PUT" && request.url().endsWith("/reminders/"),
    );
    await page.getByRole("button", { name: "Save" }).click();
    expect((await outgoing).postDataJSON()).toMatchObject({
        enabled: true,
        recipients: [user.email],
        times: ["08:00"],
        language: "tr",
    });
    await expect(
        page.getByLabel("Email language", { exact: true }),
    ).toHaveValue("tr");
    account.current = accountWith({ id: 2, email: "next-admin@example.test" });
    await openReminders(page);
    await expect(
        page.getByLabel("Email address 1", { exact: true }),
    ).toHaveValue(user.email);
    await expect(
        page.getByLabel("Email language", { exact: true }),
    ).toHaveValue("tr");
    await expect(page.getByLabel("Send time 1", { exact: true })).toHaveValue(
        "08:00",
    );
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        ),
    ).toBe(true);
    await page.screenshot({
        path: testInfo.outputPath("shared-reminders-320.png"),
        fullPage: true,
    });
    role = "viewer";
    await openReminders(page);
    await expect(
        page
            .getByRole("region", { name: "Forecast email", exact: true })
            .getByText("1 recipient", { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByLabel("Email address 1", { exact: true }),
    ).toHaveCount(0);
    await expect(
        page
            .getByRole("region", { name: "Forecast email", exact: true })
            .getByText("Türkçe", { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByLabel("Email language", { exact: true }),
    ).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Save" })).toHaveCount(0);
    expect(saves).toBe(1);
});

test("the saved count follows the saved workspace members and typed addresses, once per mailbox, at 320px", async ({
    page,
}, testInfo) => {
    await page.setViewportSize({ width: 320, height: 900 });
    await reminderApi(page, {
        recipients: ["MEMBER@example.test"],
        enabled: true,
        members: ["member@example.test", "second@example.test"],
    });
    await openReminders(page);
    const toggle = page.getByLabel("All members", {
        exact: true,
    });
    const count = page.locator("p.recipient-count");
    await expect(count).toHaveText("1 recipient (at most 5)");
    await toggle.check();
    await expect(count).toHaveText("1 recipient (at most 5)");
    await page.getByText("Members (2)", { exact: true }).click();
    await expect(
        page.getByRole("listitem").filter({ hasText: "second@example.test" }),
    ).toBeVisible();
    await page
        .getByRole("button", { name: "Add address", exact: true })
        .click();
    await page
        .getByLabel("Email address 2", { exact: true })
        .fill("extra@example.test");
    const outgoing = page.waitForRequest(
        (request) =>
            request.method() === "PUT" && request.url().endsWith("/reminders/"),
    );
    await page.getByRole("button", { name: "Save" }).click();
    expect((await outgoing).postDataJSON()).toMatchObject({
        include_workspace_members: true,
        recipients: ["MEMBER@example.test", "extra@example.test"],
    });
    await expect(count).toHaveText("3 recipients (at most 5)");
    await expect(toggle).toBeChecked();
    await toggle.uncheck();
    await expect(count).toHaveText("3 recipients (at most 5)");
    await page.getByRole("button", { name: "Save" }).click();
    await expect(count).toHaveText("2 recipients (at most 5)");
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        ),
    ).toBe(true);
    await page.screenshot({
        path: testInfo.outputPath("workspace-recipients-320.png"),
        fullPage: true,
    });
});

test("automatic-only recipients persist without capturing the saving administrator", async ({
    page,
}) => {
    await reminderApi(page, {
        recipients: [],
        enabled: true,
        members: ["member@example.test"],
        includeMembers: true,
        hidden: false,
        deliveries: [
            {
                recipients: ["member@example.test"],
                recipient_roles: [
                    { address: "member@example.test", role: "to" },
                ],
                recipient_count: 1,
            },
        ],
    });
    await openReminders(page);
    const address = page.getByLabel("Email address 1", { exact: true });
    await expect(address).toHaveValue("");
    const outgoing = page.waitForRequest(
        (request) =>
            request.method() === "PUT" && request.url().endsWith("/reminders/"),
    );
    await page.getByRole("button", { name: "Save" }).click();
    await page
        .getByRole("dialog")
        .getByRole("button", { name: "Save and show addresses" })
        .click();
    expect((await outgoing).postDataJSON()).toMatchObject({
        include_workspace_members: true,
        recipients: [],
    });
    await expect(address).toHaveValue("");
    await expect(
        page.getByText("1 recipient (at most 5)", { exact: true }),
    ).toBeVisible();
    await page
        .locator("summary", { hasText: "Forecast email history" })
        .click();
    await page.locator("ul li details summary").first().click();
    const deliveryList = page.locator("ul li details");
    await expect(
        deliveryList.getByText("member@example.test", { exact: true }),
    ).toBeVisible();
    await expect(deliveryList.getByText("To", { exact: true })).toBeVisible();
    await expect(
        deliveryList.getByText(user.email, { exact: true }),
    ).toHaveCount(0);
});

test("viewers read the recipient count but no address", async ({ page }) => {
    await page.setViewportSize({ width: 320, height: 900 });
    const personal = "member@example.test";
    const sharedMailbox = "operations@example.test";
    await reminderApi(page, {
        recipients: [personal],
        enabled: true,
        members: [personal],
        includeMembers: true,
        viewer: () => true,
        deliveries: [
            {
                status: "sent",
                recipients: [sharedMailbox],
                recipient_roles: [{ address: sharedMailbox, role: "bcc" }],
                recipient_count: 1,
            },
        ],
    });
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Sunfield Energy", role: "viewer" }),
            ]),
        }),
    );
    await openReminders(page);
    await expect(
        page
            .getByRole("region", { name: "Forecast email", exact: true })
            .getByText("1 recipient", { exact: true }),
    ).toBeVisible();
    await expect(page.getByText(personal)).toHaveCount(0);
    await page
        .locator("summary", { hasText: "Forecast email history" })
        .click();
    await page.locator("ul li details summary").first().click();
    await expect(
        page.locator("ul li details").getByText("1 recipient", { exact: true }),
    ).toBeVisible();
    await expect(page.getByText(personal)).toHaveCount(0);
    await expect(page.getByText(sharedMailbox)).toHaveCount(0);
    await expect(
        page.getByLabel("Email address 1", { exact: true }),
    ).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Add address", exact: true }),
    ).toHaveCount(0);
    await expect(
        page.getByText("Other addresses", { exact: true }),
    ).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Save", exact: true }),
    ).toHaveCount(0);
});

test("an oversized automatic group preserves every member and can be turned off", async ({
    page,
}) => {
    const members = Array.from(
        { length: 6 },
        (_, index) => `member${index}@example.test`,
    );
    await reminderApi(page, {
        recipients: ["extra@example.test"],
        enabled: true,
        members,
        includeMembers: true,
    });
    await openReminders(page);
    await expect(
        page.getByText("7 recipients (at most 5)", { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText("Sending is paused", { exact: false }),
    ).toBeVisible();
    await page.getByText("Members (6)", { exact: true }).click();
    for (const member of members) {
        await expect(
            page.getByRole("listitem").filter({ hasText: member }),
        ).toBeVisible();
    }
    await page.getByLabel("All members", { exact: true }).uncheck();
    const outgoing = page.waitForRequest(
        (request) =>
            request.method() === "PUT" && request.url().endsWith("/reminders/"),
    );
    await page.getByRole("button", { name: "Save" }).click();
    expect((await outgoing).postDataJSON()).toMatchObject({
        include_workspace_members: false,
        recipients: ["extra@example.test"],
    });
});

for (const state of ["over_recipient_limit", "waiting_for_approval"] as const)
    test(`a saved list above the limit says sending is paused for its size only in that state: ${state}`, async ({
        page,
    }) => {
        await reminderApi(page, {
            recipients: Array.from(
                { length: 6 },
                (_, index) => `person${index}@example.test`,
            ),
            enabled: true,
            state,
        });
        await openReminders(page);
        await expect(
            page.getByText("6 recipients (at most 5)", { exact: true }),
        ).toBeVisible();
        await expect(
            page.getByText(
                "Sending is paused: more than 5 recipients. Remove addresses or turn off All members.",
                { exact: true },
            ),
        ).toHaveCount(state === "over_recipient_limit" ? 1 : 0);
    });

test("turning on a new oversized automatic group shows the limit and the server refuses the save", async ({
    page,
}) => {
    const members = Array.from(
        { length: 6 },
        (_, index) => `member${index}@example.test`,
    );
    await reminderApi(page, { recipients: [], enabled: true, members });
    let saves = 0;
    await page.route("**/reminders/", (route) => {
        if (route.request().method() === "PUT") saves++;
        return route.fallback();
    });
    await openReminders(page);
    await page.getByLabel("All members", { exact: true }).check();
    await page.getByRole("button", { name: "Save" }).click();
    await expect(page.locator(".notice[role=alert]")).toContainText(
        "Choose at most 5 recipients.",
    );
    await expect(
        page.getByText("Sending is paused", { exact: false }),
    ).toHaveCount(0);
    expect(saves).toBe(1);
    await expect(page.getByLabel("All members", { exact: true })).toBeChecked();
});

test("Turkish automatic recipient labels preserve readable characters", async ({
    page,
}) => {
    const { account } = await reminderApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "tr" },
        }),
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await expect(page.getByLabel("Tahmin tarihi")).toBeVisible();
    await page.getByRole("button", { name: "Ayarlar", exact: true }).click();
    await page
        .getByRole("button", { name: "Tahmin e-postası", exact: true })
        .click();
    await expect(page.getByLabel("Tüm üyeler", { exact: true })).toBeVisible();
    await expect(
        page.getByText("Diğer adresler", { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText("Gönderim saatleri", { exact: true }),
    ).toBeVisible();
});

for (const [field, add, remove] of [
    ["Email address", "Add address", "Remove email address"],
    ["Send time", "Add time", "Remove send time"],
]) {
    test(`${field} add and remove keep keyboard focus in the edited fields`, async ({
        page,
    }) => {
        await reminderApi(page);
        await openReminders(page);
        await expect(
            page.getByRole("button", { name: "Forecast email", exact: true }),
        ).toBeFocused();
        const addButton = page.getByRole("button", { name: add, exact: true });
        await addButton.focus();
        await page.keyboard.press("Enter");
        await expect(
            page.getByLabel(`${field} 2`, { exact: true }),
        ).toBeFocused();
        await addButton.focus();
        await page.keyboard.press("Enter");
        await expect(
            page.getByLabel(`${field} 3`, { exact: true }),
        ).toBeFocused();
        await page
            .getByRole("button", { name: `${remove} 2`, exact: true })
            .focus();
        await page.keyboard.press("Enter");
        await expect(
            page.getByLabel(`${field} 2`, { exact: true }),
        ).toBeFocused();
        await page
            .getByRole("button", { name: `${remove} 2`, exact: true })
            .focus();
        await page.keyboard.press("Enter");
        await expect(
            page.getByLabel(`${field} 1`, { exact: true }),
        ).toBeFocused();
        await expect(
            page.getByRole("button", { name: `${remove} 1`, exact: true }),
        ).toHaveCount(0);
    });
}

for (const [kind, label] of [
    ["saved_complete", "Newer forecast data was not available."],
    ["saved_partial", "Data is missing for some hours."],
    ["unavailable", "No forecast data."],
] as const) {
    test(`delivered ${kind} is distinguished from the send outcome`, async ({
        page,
    }) => {
        await reminderApi(page, {
            recipients: [],
            enabled: true,
            deliveries: [{ forecast_status: kind }],
        });
        await openReminders(page);
        await page
            .locator("summary", { hasText: "Forecast email history" })
            .click();
        await expect(
            page.locator("li summary").getByText("Sent", { exact: true }),
        ).toBeVisible();
        await expect(page.getByText(label, { exact: true })).toBeVisible();
    });
}

test("an email not known to have been sent asks to check with a recipient without exposing internal codes", async ({
    page,
}) => {
    await reminderApi(page, {
        recipients: [],
        enabled: true,
        deliveries: [
            {
                status: "uncertain",
                last_error: "mail_outcome_uncertain",
                sent_at: null,
            },
        ],
    });
    await openReminders(page);
    await page
        .locator("summary", { hasText: "Forecast email history" })
        .click();
    await expect(
        page.getByText("Not known whether sent", { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText("Ask a recipient whether it arrived.", { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText("mail_outcome_uncertain", { exact: true }),
    ).toHaveCount(0);
});

for (const [code, status, detail] of [
    ["mail_rate_limited", "retry", "Too many emails were sent at once."],
    ["mail_preparation_failed", "retry", "Pyracast could not send the email."],
    [
        "mail_authorization_revoked",
        "failed",
        "Pyracast could not send the email. Write to Pyracast: info@pyracast.app",
    ],
    [
        "mail_sender_forbidden",
        "failed",
        "Pyracast could not send the email. Write to Pyracast: info@pyracast.app",
    ],
    ["mail_rejected", "failed", "The email was rejected."],
] as const) {
    test(`${code} names the reason without exposing internal codes`, async ({
        page,
    }) => {
        await reminderApi(page, {
            recipients: [],
            enabled: true,
            deliveries: [{ status, last_error: code, sent_at: null }],
        });
        await openReminders(page);
        await page
            .locator("summary", { hasText: "Forecast email history" })
            .click();
        await expect(page.getByText(detail, { exact: true })).toBeVisible();
        await expect(page.getByText(code, { exact: true })).toHaveCount(0);
    });
}

test("five recipients can be added, removed, saved and reloaded at 320px", async ({
    page,
}) => {
    await page.setViewportSize({ width: 320, height: 900 });
    await reminderApi(page);
    await openReminders(page);
    for (let index = 1; index <= 5; index++) {
        if (index > 1)
            await page.getByRole("button", { name: "Add address" }).click();
        await page
            .getByLabel(`Email address ${index}`, { exact: true })
            .fill(`person${index}@example.test`);
    }
    await expect(
        page.getByRole("button", { name: "Add address" }),
    ).toBeEnabled();
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        ),
    ).toBe(true);
    await page
        .getByRole("button", { name: "Remove email address 2", exact: true })
        .click();
    await expect(
        page.getByLabel("Email address 2", { exact: true }),
    ).toHaveValue("person3@example.test");
    const outgoing = page.waitForRequest(
        (request) =>
            request.method() === "PUT" && request.url().endsWith("/reminders/"),
    );
    await page.getByRole("button", { name: "Save" }).click();
    expect((await outgoing).postDataJSON().recipients).toEqual([
        "person1@example.test",
        "person3@example.test",
        "person4@example.test",
        "person5@example.test",
    ]);
    await openReminders(page);
    await expect(
        page.getByLabel("Email address 4", { exact: true }),
    ).toHaveValue("person5@example.test");
    await page
        .locator("summary", { hasText: "Forecast email history" })
        .click();
    await page.locator("ul li details summary").first().click();
    await expect(
        page.locator("ul li details").getByText(user.email, { exact: true }),
    ).toBeVisible();
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        ),
    ).toBe(true);
});

test("dynamic recipient limit and server error retain entered values", async ({
    page,
}) => {
    await reminderApi(page, { recipients: [], limit: 2 });
    await openReminders(page);
    await page
        .getByLabel("Email address 1", { exact: true })
        .fill("first@example.test");
    await page.getByRole("button", { name: "Add address" }).click();
    await page
        .getByLabel("Email address 2", { exact: true })
        .fill("second@example.test");
    await expect(
        page.getByRole("button", { name: "Add address" }),
    ).toBeEnabled();
    await page.route("**/reminders/", (route) =>
        route.fulfill({
            status: 400,
            json: errorBody(
                "invalid_request",
                "Check the highlighted values and try again.",
                {
                    fields: {
                        recipients:
                            "The recipient limit changed. Use at most 1 email address.",
                    },
                },
            ),
        }),
    );
    await page.getByRole("button", { name: "Save" }).click();
    await expect(page.locator(".notice[role=alert]")).toContainText(
        "recipient limit changed",
    );
    await expect(
        page.getByLabel("Email address 1", { exact: true }),
    ).toHaveValue("first@example.test");
    await expect(
        page.getByLabel("Email address 2", { exact: true }),
    ).toHaveValue("second@example.test");
});

test("saved recipient remains explicit when saving unchanged settings", async ({
    page,
}) => {
    await reminderApi(page);
    await openReminders(page);
    await expect(
        page.getByLabel("Email address 1", { exact: true }),
    ).toHaveValue(user.email);
    await expect(
        page.getByRole("button", {
            name: "Remove email address 1",
            exact: true,
        }),
    ).toHaveCount(0);
    const outgoing = page.waitForRequest(
        (request) =>
            request.method() === "PUT" && request.url().endsWith("/reminders/"),
    );
    await page.getByRole("button", { name: "Save" }).click();
    expect((await outgoing).postDataJSON()).toMatchObject({
        recipients: [user.email],
        language: "en",
    });
});

test("duplicate recipient addresses are refused by the server and kept on screen", async ({
    page,
}) => {
    await reminderApi(page);
    await openReminders(page);
    await page
        .getByLabel("Email address 1", { exact: true })
        .fill("First@example.test");
    await page.getByRole("button", { name: "Add address" }).click();
    await page
        .getByLabel("Email address 2", { exact: true })
        .fill("first@example.test");
    const outgoing = page.waitForRequest(
        (request) =>
            request.method() === "PUT" && request.url().endsWith("/reminders/"),
    );
    await page.getByRole("button", { name: "Save" }).click();
    expect((await outgoing).postDataJSON().recipients).toEqual([
        "First@example.test",
        "first@example.test",
    ]);
    await expect(page.locator(".notice[role=alert]")).toContainText(
        "Use each address once.",
    );
    await expect(
        page.getByLabel("Email address 2", { exact: true }),
    ).toHaveValue("first@example.test");
});

const CHANGED =
    "Could not be saved. The forecast email settings or the workspace members changed meanwhile.";

async function changeElsewhere(page: Page, recipients: string[]) {
    await expect(
        page.getByLabel("Email address 1", { exact: true }),
    ).toHaveValue(user.email);
    const answer = await page.evaluate(async (recipients) => {
        const url = "/api/tenants/1/regions/1/reminders/";
        const { member_set } = await (await fetch(url)).json();
        return (
            await fetch(url, {
                method: "PUT",
                headers: { "content-type": "application/json" },
                body: JSON.stringify({
                    enabled: false,
                    include_workspace_members: false,
                    language: "en",
                    recipients,
                    times: ["08:00"],
                    expected_revision: 0,
                    expected_member_set: member_set,
                    hide_recipients: true,
                }),
            })
        ).status;
    }, recipients);
    expect(answer).toBe(200);
}

const isRead = (request: Request) =>
    request.method() === "GET" && request.url().endsWith("/reminders/");

test("a save refused after another change shows the stored list, and a save from it is accepted", async ({
    page,
}) => {
    await reminderApi(page);
    await openReminders(page);
    await changeElsewhere(page, ["current@example.test"]);
    const address = page.getByLabel("Email address 1", { exact: true });
    await address.fill("mine@example.test");
    const read = page.waitForRequest(isRead);
    await page.getByRole("button", { name: "Save" }).click();
    const conflict = page.getByText(CHANGED, { exact: true });
    await expect(conflict).toBeFocused();
    await (await read).response();
    await expect(address).toHaveValue("current@example.test");
    await address.fill("mine@example.test");
    const outgoing = page.waitForRequest(
        (request) =>
            request.method() === "PUT" && request.url().endsWith("/reminders/"),
    );
    await page.getByRole("button", { name: "Save" }).click();
    expect((await outgoing).postDataJSON()).toMatchObject({
        recipients: ["mine@example.test"],
        expected_revision: 1,
    });
    await expect(conflict).toHaveCount(0);
    await expect(page.getByText("Saved.", { exact: true })).toBeFocused();
    await expect(address).toHaveValue("mine@example.test");
});

test("a read that fails after a refused save leaves the reader's one Try again and reports no page error", async ({
    page,
}) => {
    const errors: Error[] = [];
    page.on("pageerror", (error) => errors.push(error));
    const { failNext } = await reminderApi(page);
    await openReminders(page);
    await changeElsewhere(page, ["current@example.test"]);
    failNext("GET");
    const read = page.waitForRequest(isRead);
    await page.getByRole("button", { name: "Save" }).click();
    expect((await (await read).response())!.status()).toBe(503);
    await expect(page.getByText(CHANGED, { exact: true })).toBeVisible();
    const panel = page.getByRole("region", { name: "Forecast email" });
    await expect(panel.getByRole("alert")).toHaveText(
        "The service is unavailable.Try again",
    );
    const retry = panel.getByRole("button", { name: "Try again", exact: true });
    await expect(retry).toHaveCount(1);
    await retry.click();
    await expect(page.locator("p.recipient-count")).toHaveText(
        "1 recipient (at most 5)",
    );
    await expect(retry).toHaveCount(0);
    expect(errors).toEqual([]);
});

test("after a save the reader's loading line stands in for the fields until the read that follows arrives", async ({
    page,
}) => {
    const { answerLater } = await reminderApi(page);
    await openReminders(page);
    const address = page.getByLabel("Email address 1", { exact: true });
    await address.fill("custom@example.test");
    const following = answerLater("GET");
    try {
        await page.getByRole("button", { name: "Save" }).click();
        const held = await following.request;
        await expect(page.getByText("Saved.", { exact: true })).toBeFocused();
        await expect(
            page
                .getByRole("region", { name: "Forecast email" })
                .getByRole("status"),
        ).toHaveText("Loading forecast email settings…");
        await expect(address).toHaveCount(0);
        await expect(
            page.getByRole("button", { name: /Save|Saving…/ }),
        ).toHaveCount(0);
        const answered = page.waitForResponse(
            (response) => response.request() === held,
        );
        following.release();
        await answered;
    } finally {
        following.release();
    }
    await expect(address).toBeEnabled();
    await expect(address).toHaveValue("custom@example.test");
});

for (const width of [320, 390]) {
    test(`stored and custom recipients match the visible fields at ${width}px`, async ({
        page,
    }) => {
        await page.setViewportSize({ width, height: 900 });
        await reminderApi(page);
        await openReminders(page);
        const first = page.getByLabel("Email address 1", { exact: true });
        await expect(first).toHaveValue(user.email);
        await page.getByRole("button", { name: "Add address" }).focus();
        await page.keyboard.press("Enter");
        await page
            .getByLabel("Email address 2", { exact: true })
            .fill("custom@example.test");
        const both = page.waitForRequest(
            (request) =>
                request.method() === "PUT" &&
                request.url().endsWith("/reminders/"),
        );
        await page.getByRole("button", { name: "Save" }).click();
        expect((await both).postDataJSON().recipients).toEqual([
            user.email,
            "custom@example.test",
        ]);
        await expect(first).toHaveValue(user.email);
        await first.fill("");
        const custom = page.waitForRequest(
            (request) =>
                request.method() === "PUT" &&
                request.url().endsWith("/reminders/"),
        );
        await page.getByRole("button", { name: "Save" }).click();
        expect((await custom).postDataJSON().recipients).toEqual([
            "custom@example.test",
        ]);
        await expect(first).toHaveValue("custom@example.test");
        await expect(page.locator('input[name="recipients"]')).toHaveCount(1);
        await expect(
            page.getByRole("button", {
                name: "Remove email address 1",
                exact: true,
            }),
        ).toHaveCount(0);
        await page
            .getByRole("button", { name: "Add time", exact: true })
            .focus();
        await page.keyboard.press("Enter");
        const time = page.getByLabel("Send time 2", { exact: true });
        await time.fill("07:30");
        await expect(time).toHaveValue("07:30");
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= window.innerWidth,
            ),
        ).toBe(true);
        await page
            .getByRole("button", {
                name: "Remove send time 1",
                exact: true,
            })
            .click();
        await expect(
            page.getByLabel("Send time 1", { exact: true }),
        ).toHaveValue("07:30");
        await expect(
            page.getByRole("button", {
                name: "Remove send time 1",
                exact: true,
            }),
        ).toHaveCount(0);
        const schedule = page.waitForRequest(
            (request) =>
                request.method() === "PUT" &&
                request.url().endsWith("/reminders/"),
        );
        await page.getByRole("button", { name: "Save" }).click();
        expect((await schedule).postDataJSON()).toMatchObject({
            recipients: ["custom@example.test"],
            times: ["07:30"],
        });
    });
}

test("a paused schedule may be saved without recipients", async ({ page }) => {
    await reminderApi(page);
    await openReminders(page);
    const explicit = page.waitForRequest(
        (request) =>
            request.method() === "PUT" && request.url().endsWith("/reminders/"),
    );
    await page.getByRole("button", { name: "Save" }).click();
    expect((await explicit).postDataJSON().recipients).toEqual([user.email]);
    await expect(
        page.getByLabel("Email address 1", { exact: true }),
    ).toHaveValue(user.email);
    await page.getByLabel("Email address 1", { exact: true }).fill("");
    await page.getByLabel("Send time 1", { exact: true }).fill("");
    const cleared = page.waitForRequest(
        (request) =>
            request.method() === "PUT" && request.url().endsWith("/reminders/"),
    );
    await page.getByRole("button", { name: "Save" }).click();
    expect((await cleared).postDataJSON()).toEqual({
        enabled: false,
        include_workspace_members: false,
        recipients: [],
        times: [],
        language: "en",
        expected_revision: 0,
        expected_member_set: expect.stringMatching(/^[0-9a-f]{64}$/),
        hide_recipients: true,
    });
    await expect(
        page.getByLabel("Email address 1", { exact: true }),
    ).toHaveValue("");
});

test("enabled forecast email requires at least one send time", async ({
    page,
}) => {
    await reminderApi(page);
    await openReminders(page);
    const first = page.getByLabel("Send time 1", { exact: true });
    const enabled = page.getByLabel("Send forecast email for this plant");
    const save = page.getByRole("button", { name: "Save" });
    const saves: Request[] = [];
    const isSave = (request: Request) =>
        request.method() === "PUT" && request.url().endsWith("/reminders/");
    page.on("request", (request) => {
        if (isSave(request)) saves.push(request);
    });
    await enabled.check();
    await first.fill("");
    await save.click();
    await expect(page.locator(".notice[role=alert]")).toContainText(
        "Add at least one send time to turn on the forecast email.",
    );
    expect(saves.map((request) => request.postDataJSON())).toEqual([
        expect.objectContaining({ enabled: true, times: [] }),
    ]);

    await enabled.uncheck();
    const outgoing = page.waitForRequest(isSave);
    await save.click();
    expect((await outgoing).postDataJSON()).toMatchObject({
        enabled: false,
        times: [],
    });
    await expect(first).toHaveValue("");
});

test("send time controls show and stop at the current daily limit", async ({
    page,
}) => {
    await reminderApi(page, {
        recipients: [],
        times: Array.from({ length: 9 }, (_, index) => `0${index}:00`),
    });
    await openReminders(page);
    await expect(
        page.getByText("At most 10 a day.", { exact: true }),
    ).toHaveCount(0);
    await page.getByRole("button", { name: "Add time", exact: true }).click();
    await expect(
        page.getByRole("button", { name: "Add time", exact: true }),
    ).toHaveCount(0);
    await expect(
        page.getByText("At most 10 a day.", { exact: true }),
    ).toBeVisible();
    await page
        .getByRole("button", { name: "Remove send time 10", exact: true })
        .click();
    await expect(
        page.getByRole("button", { name: "Add time", exact: true }),
    ).toBeEnabled();
    await expect(
        page.getByText("At most 10 a day.", { exact: true }),
    ).toHaveCount(0);
});

test("a reduced limit preserves all saved addresses until repaired", async ({
    page,
}) => {
    await reminderApi(page, {
        recipients: [
            "one@example.test",
            "two@example.test",
            "three@example.test",
        ],
        limit: 2,
        enabled: true,
    });
    await openReminders(page);
    await expect(
        page.getByText("Sending is paused", { exact: false }),
    ).toBeVisible();
    await expect(
        page.getByLabel("Email address 3", { exact: true }),
    ).toHaveValue("three@example.test");
    await page.getByRole("button", { name: "Save" }).click();
    await expect(page.locator(".notice[role=alert]")).toContainText(
        "Choose at most 2 recipients.",
    );
    await page
        .getByRole("button", { name: "Remove email address 2", exact: true })
        .click();
    await page.getByRole("button", { name: "Save" }).click();
    await expect(
        page.getByText("Sending is paused", { exact: false }),
    ).toHaveCount(0);
    await openReminders(page);
    await expect(
        page.getByLabel("Email address 2", { exact: true }),
    ).toHaveValue("three@example.test");
});

test("reminder access errors do not reveal recipient controls", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/reminders/", (route) =>
        route.fulfill({
            status: 403,
            json: errorBody(
                "membership_required",
                "You do not have permission to access this plant.",
            ),
        }),
    );
    await openReminders(page);
    await expect(page.locator(".notice[role=alert]")).toContainText(
        "permission",
    );
    await expect(page.getByRole("button", { name: "Save" })).toHaveCount(0);
});

test("shared plant capacity rejection retains entered addresses", async ({
    page,
}) => {
    await reminderApi(page, { recipients: ["mine@example.test"] });
    await openReminders(page);
    await expect(page.locator('input[name="recipients"]')).toHaveCount(1);
    await expect(
        page.getByLabel("Email address 1", { exact: true }),
    ).toHaveValue("mine@example.test");
    await page.getByRole("button", { name: "Add address" }).click();
    await page
        .getByLabel("Email address 2", { exact: true })
        .fill("second@example.test");
    await page.route("**/reminders/", (route) =>
        route.fulfill({
            status: 400,
            json: errorBody(
                "invalid_request",
                "Check the highlighted values and try again.",
                {
                    fields: {
                        recipients:
                            "This plant has no room for another address. Remove an address or ask an administrator to raise the limit.",
                    },
                },
            ),
        }),
    );
    await page.getByRole("button", { name: "Save" }).click();
    await expect(page.locator(".notice[role=alert]")).toContainText(
        "Remove an address",
    );
    await expect(
        page.getByLabel("Email address 2", { exact: true }),
    ).toHaveValue("second@example.test");
});

test("an oversized list can be reduced in stages while sending remains paused", async ({
    page,
}) => {
    await reminderApi(page, {
        recipients: Array.from(
            { length: 7 },
            (_, index) => `person${index}@example.test`,
        ),
        enabled: true,
    });
    await openReminders(page);
    await page
        .getByRole("button", { name: "Remove email address 7", exact: true })
        .click();
    const outgoing = page.waitForRequest(
        (request) =>
            request.method() === "PUT" && request.url().endsWith("/reminders/"),
    );
    await page.getByRole("button", { name: "Save" }).click();
    expect((await outgoing).postDataJSON().recipients).toHaveLength(6);
    await openReminders(page);
    await expect(
        page.getByLabel("Email address 6", { exact: true }),
    ).toHaveValue("person5@example.test");
    await expect(
        page.getByText("Sending is paused", { exact: false }),
    ).toBeVisible();
});

test("an enabled oversized recipient list can be paused without removing addresses", async ({
    page,
}) => {
    const recipients = Array.from(
        { length: 6 },
        (_, index) => `person${index}@example.test`,
    );
    await reminderApi(page, { recipients, enabled: true });
    await openReminders(page);
    await page.getByLabel("Send forecast email for this plant").uncheck();
    const outgoing = page.waitForRequest(
        (request) =>
            request.method() === "PUT" && request.url().endsWith("/reminders/"),
        { timeout: 3000 },
    );
    await page.getByRole("button", { name: "Save" }).click();
    expect((await outgoing).postDataJSON()).toMatchObject({
        enabled: false,
        recipients,
    });
    await openReminders(page);
    await expect(
        page.getByLabel("Send forecast email for this plant"),
    ).not.toBeChecked();
    await expect(page.locator('input[name="recipients"]')).toHaveCount(6);
});

import type { Locator, Request } from "@playwright/test";
import { expect, test, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import { errorBody } from "./support/errors";
import { readsApplied, trackReads } from "./support/session";
import english from "../messages/en/workspace.json";
import turkish from "../messages/tr/workspace.json";
import {
    accountWith,
    adminUser,
    mockApi,
    openReminders,
    paged,
    plain,
    region,
    reminderApi,
    sessionIdentity,
    tenantRow,
    user,
} from "./support/workspace";

const ADMIN = user.email;
const MEMBER = "member@example.test";
const OUTSIDE = "outside@example.test";
const THIRD = "third@example.test";
const JOINER = "joiner@example.test";
const DELIVERED = "delivered@example.test";
const TEAM = [ADMIN, MEMBER];
const TITLE = "Show these addresses to every recipient?";
const SENTENCE =
    "Every recipient of the forecast email will see the To and Cc addresses below.";
const CHANGED =
    "Could not be saved. The forecast email settings or the workspace members changed meanwhile.";
const REFUSED = "Could not be saved.";
const UNKNOWN = "It is not known whether it was saved.";
const KEPT = (text: string) => `${text} Your edits are kept.`;
const LOST =
    "Could not be saved. You are no longer the workspace administrator.";
const SAVED_LINE = "Saved.";
const LOADING = "Loading forecast email settings…";
const UNAVAILABLE = "The service is unavailable.";
const NO_ADDRESS_SHOWN = "No address will appear in To or Cc.";
const DIGEST = /^[0-9a-f]{64}$/;
const OTHER_DIGEST = "0".repeat(64);
const HIDDEN_TODAY =
    "All recipients are hidden. You can put the workspace administrator in To and members in Cc.";
const ONCE_SAVED = "You can choose a role once this address is saved.";
const DEPARTURE =
    "All recipients were hidden again because a member left or an account was deleted. The other choices are kept.";
const OUTSIDE_MARK = "Not a member address";
const DROPPED = (role: string, address: string) =>
    `Your choice ${role} for ${address} was removed because the saved recipients or the workspace members changed.`;
const group = (page: Page, address: string) =>
    page.getByRole("group", {
        name: `How ${address} receives the email`,
        exact: true,
    });
const radio = (page: Page, address: string, label: string) =>
    group(page, address).getByRole("radio", { name: label, exact: true });
const line = (page: Page | Locator, text: string) =>
    page.getByText(text, { exact: true });
const panel = (page: Page) =>
    page.getByRole("region", { name: "Forecast email", exact: true });
async function expectEmailOff(page: Page) {
    const email = panel(page);
    await expect(line(email, "Off")).toBeVisible();
    await expect(email.locator("input, select, button")).toHaveCount(0);
    await expect(line(email, "Recipients")).toHaveCount(0);
}

const activeTab = (page: Page) =>
    page
        .getByRole("navigation", { name: "Plant settings", exact: true })
        .getByRole("button", { name: "Forecast email", exact: true });

async function expectVisibleFocusOnTab(page: Page) {
    const tab = activeTab(page);
    await expect(tab).toBeFocused();
    await expect(tab).toBeVisible();
    const box = await tab.boundingBox();
    expect(box).not.toBeNull();
    expect(box!.width).toBeGreaterThan(20);
    expect(box!.height).toBeGreaterThan(20);
}
const heading = (page: Page) =>
    page.getByRole("heading", { name: "Who sees what", exact: true });
const savedView = (page: Page) => heading(page).locator("xpath=..");
const listed = (scope: Locator) => scope.locator("dl").locator("dt, dd");
const address = (page: Page, index: number) =>
    page.getByLabel(`Email address ${index}`, { exact: true });
const time = (page: Page, index: number) =>
    page.getByLabel(`Send time ${index}`, { exact: true });
const saveButton = (page: Page) =>
    page.getByRole("button", { name: "Save", exact: true });
const dialog = (page: Page) =>
    page.getByRole("dialog", { name: TITLE, exact: true });
const confirmButton = (page: Page) =>
    dialog(page).getByRole("button", {
        name: "Save and show addresses",
        exact: true,
    });
const cancelButton = (page: Page) =>
    dialog(page).getByRole("button", { name: "Back to editing", exact: true });
const retryButton = (page: Page) =>
    panel(page).getByRole("button", { name: "Try again", exact: true });
const typedFields = (page: Page) => page.locator('input[name="recipients"]');
const hideBox = (page: Page) =>
    page.getByLabel("Hide recipients from each other", { exact: true });
const useDefaults = (page: Page) =>
    page.getByRole("button", {
        name: "Use the defaults for everyone",
        exact: true,
    });

const isWrite = (method: string, url: string) =>
    method === "PUT" && url.endsWith("/reminders/");
const isPreview = (method: string, url: string) =>
    method === "POST" && url.endsWith("/reminders/preview/");
const isRead = (method: string, url: string) =>
    method === "GET" && url.endsWith("/reminders/");
const isTenants = (method: string, url: string) =>
    method === "GET" && url.endsWith("/api/tenants/");
const reminders = `/api/tenants/1/regions/${region.id}/reminders/`;
const isPanelRead = (request: Request) =>
    request.method() === "GET" && new URL(request.url()).pathname === reminders;

function sent(page: Page, matches: (method: string, url: string) => boolean) {
    const bodies: Record<string, unknown>[] = [];
    page.on("request", (request) => {
        if (matches(request.method(), request.url()))
            bodies.push(request.postDataJSON());
    });
    return bodies;
}

function order(page: Page) {
    const requests: Request[] = [];
    page.on("request", (request) => requests.push(request));
    return (
        before: Request,
        matches: (method: string, url: string) => boolean,
    ) =>
        requests
            .slice(requests.indexOf(before) + 1)
            .filter((request) => matches(request.method(), request.url()));
}

const nextRequest = (
    page: Page,
    matches: (method: string, url: string) => boolean,
) => page.waitForRequest((request) => matches(request.method(), request.url()));

const answerTo = (page: Page, request: Request) =>
    page.waitForResponse((response) => response.request() === request);

async function readAnsweredOnRelease(page: Page) {
    let release!: () => void;
    let capture!: (request: Request) => void;
    const released = new Promise<void>((resolve) => (release = resolve));
    const request = new Promise<Request>((resolve) => (capture = resolve));
    let armed = true;
    await page.route("**/reminders/", async (route) => {
        if (armed && isRead(route.request().method(), route.request().url())) {
            armed = false;
            capture(route.request());
            await released;
        }
        await route.fallback();
    });
    return { request, release };
}

async function review(page: Page) {
    const request = nextRequest(page, isPreview);
    await saveButton(page).click();
    const previewed = await request;
    const answer = await (await previewed.response())!.json();
    await expect(dialog(page)).toBeVisible();
    return { previewed: previewed.postDataJSON(), answer };
}

async function saveVisible(page: Page) {
    const { previewed, answer } = await review(page);
    const request = nextRequest(page, isWrite);
    await confirmButton(page).click();
    const body = (await request).postDataJSON();
    await expect(line(page, SAVED_LINE)).toBeFocused();
    await expect(saveButton(page)).toBeEnabled();
    return { previewed, answer, body };
}

async function refetch(page: Page) {
    const read = nextRequest(page, isRead);
    await page.clock.fastForward("00:10");
    await page.evaluate(() =>
        window.dispatchEvent(new Event("visibilitychange")),
    );
    return (await read).response();
}

async function tenantsAgain(page: Page) {
    await readsApplied(page, "/api/tenants/");
    const tenants = nextRequest(page, isTenants);
    await page.clock.fastForward("00:10");
    await page.evaluate(() =>
        window.dispatchEvent(new Event("visibilitychange")),
    );
    await (await tenants).response();
    await readsApplied(page, "/api/tenants/");
}

function watchText(needles: string[]) {
    const seen: string[] = [];
    const values = (node: Node) =>
        node instanceof Element || node instanceof Document
            ? [
                  ...(node instanceof HTMLInputElement ? [node] : []),
                  ...node.querySelectorAll("input"),
              ].map((input) => input.value)
            : [];
    const look = (records: MutationRecord[] = []) => {
        const shown = [document.body?.textContent ?? "", ...values(document)];
        for (const record of records) {
            for (const node of [...record.addedNodes, ...record.removedNodes])
                shown.push(node.textContent ?? "", ...values(node));
            if (record.oldValue !== null) shown.push(record.oldValue);
        }
        const text = shown.join("\n");
        for (const needle of needles)
            if (text.includes(needle) && !seen.includes(needle))
                seen.push(needle);
    };
    new MutationObserver(look).observe(document, {
        subtree: true,
        childList: true,
        characterData: true,
        characterDataOldValue: true,
        attributes: true,
    });
    look();
    (window as unknown as { seen: string[] }).seen = seen;
}

const seenOn = (page: Page) => () =>
    page.evaluate(() => (window as unknown as { seen: string[] }).seen);

async function watchFor(page: Page, needles: string[]) {
    await page.evaluate(watchText, needles);
    return seenOn(page);
}

async function watchFromStart(page: Page, needles: string[]) {
    await page.addInitScript(watchText, needles);
    return seenOn(page);
}

const pageLanguages = new WeakMap<Page, (language: "en" | "tr") => void>();

async function speaking(page: Page) {
    let current: "en" | "tr" = "en";
    pageLanguages.set(page, (language) => {
        current = language;
    });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: {
                user: { ...user, language_preference: current },
                csrf_token: "signed-token",
                language: current,
            },
        }),
    );
    await page.route("**/api/session/language/", (route) => {
        const { language } = route.request().postDataJSON() as {
            language: "en" | "tr";
        };
        current = language;
        return route.fulfill({
            json: {
                user: { ...user, language_preference: language },
                csrf_token: "signed-token",
                language,
            },
        });
    });
}

async function switchLanguageInPlace(page: Page, language: "en" | "tr") {
    pageLanguages.get(page)?.(language);
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
}

async function speak(page: Page, language: "en" | "tr") {
    await switchLanguageInPlace(page, language);
    await expect(
        page.getByRole("heading", {
            name: language === "en" ? "Forecast email" : "Tahmin e-postası",
            exact: true,
        }),
    ).toBeVisible();
}

// A write without a member token carries the one of a fresh read, as the form does after opening.
function caller(page: Page) {
    const url = "/api/tenants/1/regions/1/reminders/";
    return (method: string, body?: object, path = "") =>
        page.evaluate(
            async ({ url, path, method, body }) => {
                const bound =
                    body && !("expected_member_set" in body)
                        ? {
                              ...body,
                              expected_member_set:
                                  (await (await fetch(url)).json())
                                      .member_set ?? undefined,
                          }
                        : body;
                const response = await fetch(url + path, {
                    method,
                    headers: { "content-type": "application/json" },
                    body: bound && JSON.stringify(bound),
                });
                return { status: response.status, json: await response.json() };
            },
            { url, path, method, body },
        );
}

async function saveElsewhere(page: Page, body: object) {
    const call = caller(page);
    const read = (await call("GET")).json;
    const current = {
        expected_member_set: read.member_set ?? undefined,
        ...body,
        expected_revision: read.revision,
    };
    const preview = await call("POST", current, "preview/");
    expect(preview.status).toBe(200);
    const stored = await call("PUT", {
        ...current,
        disclosure: preview.json.disclosure,
    });
    expect(stored.status).toBe(200);
    return stored.json;
}

async function asRole(page: Page, role: () => "admin" | "viewer") {
    await trackReads(page, "/api/tenants/");
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Sunfield Energy", role: role() }),
            ]),
        }),
    );
}

const fits = (page: Page) =>
    page.evaluate(
        () => document.documentElement.scrollWidth <= window.innerWidth,
    );

const SAVED = {
    enabled: false,
    include_workspace_members: true,
    language: "en",
    recipients: [OUTSIDE],
    times: ["08:00"],
    expected_revision: 0,
    hide_recipients: false,
};

const SENT_TO_TEAM = {
    recipients: [ADMIN, MEMBER, OUTSIDE],
    recipient_roles: [
        { address: ADMIN, role: "to" as const },
        { address: MEMBER, role: "cc" as const },
        { address: OUTSIDE, role: "bcc" as const },
    ],
    recipient_count: 3,
};

const sharedMailbox = "operations@example.test";
const personalAddress = "personal@example.test";
const reminderSettings = `/app/w/1/plants/${region.id}/settings/?view=reminders`;

for (const [language, copy, changed, saved, twoHiddenRecipients] of [
    ["en", english.Reminders, CHANGED, SAVED_LINE, "Bcc: 2 recipients"],
    [
        "tr",
        turkish.Reminders,
        "Kaydedilemedi. Bu arada tahmin e-postası ayarları veya çalışma alanı üyeleri değişti.",
        "Kaydedildi.",
        "Gizli: 2 alıcı",
    ],
] as const)
    for (const width of [320, 1280])
        for (const hidden of [true, false])
            test(`the ${language} ${hidden ? "hidden" : "visible"} editor explains and restores a shared mailbox after a stale draft at ${width}px`, async ({
                page,
            }) => {
                await page.setViewportSize({ width, height: 900 });
                const { account, persons } = await reminderApi(page, {
                    enabled: true,
                    hidden,
                    includeMembers: !hidden,
                    members: [ADMIN, sharedMailbox],
                    recipients: [sharedMailbox, OUTSIDE],
                    deliveries: [
                        {
                            status: "sent",
                            recipients: [sharedMailbox],
                            recipient_roles: [
                                { address: sharedMailbox, role: "bcc" },
                            ],
                            recipient_count: 1,
                        },
                    ],
                });
                await page.route("**/api/session/", (route) =>
                    route.fulfill({
                        json: { ...sessionIdentity(account.current), language },
                    }),
                );
                await page.goto(reminderSettings);
                const editor = page.getByRole("region", {
                    name: copy.emailReminders,
                    exact: true,
                });
                const otherAddresses = editor.getByRole("group", {
                    name: copy.otherAddresses,
                    exact: true,
                });
                const row = (index: number) =>
                    editor.getByRole("textbox", {
                        name: copy.emailAddress.replace(
                            "{index, number}",
                            String(index),
                        ),
                        exact: true,
                    });
                const save = editor.getByRole("button", {
                    name: copy.saveReminders,
                    exact: true,
                });
                const reviewDialog = page.getByRole("dialog", {
                    name: copy.reviewTitle,
                    exact: true,
                });
                const confirm = reviewDialog.getByRole("button", {
                    name: copy.confirmSave,
                    exact: true,
                });
                const draftTime = editor.getByLabel(
                    copy.deliveryTime.replace("{index, number}", "1"),
                    { exact: true },
                );

                await expect(row(1)).toHaveValue(sharedMailbox);
                const addressFields = otherAddresses.getByRole("textbox");
                await expect(addressFields).toHaveCount(2);
                await expect(addressFields.nth(0)).toHaveAccessibleDescription(
                    "",
                );
                await expect(addressFields.nth(1)).toHaveAccessibleDescription(
                    "",
                );
                expect(await fits(page)).toBe(true);
                await draftTime.fill("07:30");
                if (!hidden) {
                    await save.click();
                    await expect(reviewDialog).toHaveAccessibleDescription(
                        copy.reviewSentence,
                    );
                    await expect(listed(reviewDialog)).toHaveText([
                        copy.roles.to,
                        ADMIN,
                        copy.roles.cc,
                        sharedMailbox,
                    ]);
                }

                persons[1]!.primary = personalAddress;
                await saveElsewhere(page, {
                    enabled: true,
                    include_workspace_members: !hidden,
                    language: "en",
                    recipients: [personalAddress, OUTSIDE],
                    times: ["08:00"],
                    hide_recipients: hidden,
                });

                const staleWrite = nextRequest(page, isWrite);
                await (hidden ? save : confirm).click();
                const stale = await staleWrite;
                expect((await stale.response())?.status()).toBe(409);
                expect(stale.postDataJSON()).toMatchObject({
                    recipients: [sharedMailbox, OUTSIDE],
                    times: ["07:30"],
                    expected_revision: 0,
                });
                await expect(line(editor, changed)).toBeFocused();
                await expect(reviewDialog).toHaveCount(0);
                await expect(row(1)).toHaveValue(personalAddress);
                await expect(draftTime).toHaveValue("08:00");
                await expect(row(2)).toHaveValue(OUTSIDE);
                await page
                    .locator("summary")
                    .filter({ hasText: copy.recentDeliveries })
                    .click();
                const history = page.locator("ul li details");
                await history.locator("summary").first().click();
                await expect(
                    history.getByText(sharedMailbox, { exact: true }),
                ).toBeVisible();
                await expect(
                    history.getByText(copy.roles.bcc, { exact: true }),
                ).toBeVisible();
                await expect(
                    history.getByText(personalAddress, { exact: true }),
                ).toHaveCount(0);

                await editor
                    .getByRole("button", { name: copy.addAddress, exact: true })
                    .click();
                await row(3).fill(sharedMailbox);
                await expect(row(3)).toHaveAccessibleDescription(
                    hidden ? "" : copy.roleOnceSaved,
                );
                if (hidden)
                    await editor
                        .getByRole("button", {
                            name: copy.removeEmailAddress.replace(
                                "{index, number}",
                                "1",
                            ),
                            exact: true,
                        })
                        .click();
                const recovered = hidden
                    ? [OUTSIDE, sharedMailbox]
                    : [personalAddress, OUTSIDE, sharedMailbox];
                const write = nextRequest(page, isWrite);
                const [reviewed] = await Promise.all([
                    hidden ? undefined : nextRequest(page, isPreview),
                    save.click(),
                ]);
                if (reviewed) {
                    expect(reviewed.postDataJSON()).toMatchObject({
                        recipients: recovered,
                        expected_revision: 1,
                    });
                    const answer = await (await reviewed.response())!.json();
                    expect(answer.addresses.added).toEqual([
                        expect.objectContaining({
                            address: personalAddress,
                            placement: "cc",
                        }),
                        expect.objectContaining({
                            address: OUTSIDE,
                            placement: "bcc",
                        }),
                        expect.objectContaining({
                            address: sharedMailbox,
                            placement: "bcc",
                        }),
                    ]);
                    await expect(listed(reviewDialog)).toHaveText([
                        copy.roles.to,
                        ADMIN,
                        copy.roles.cc,
                        personalAddress,
                    ]);
                    await expect(
                        line(reviewDialog, twoHiddenRecipients),
                    ).toBeVisible();
                    await confirm.click();
                }
                const commit = await write;
                expect(commit.postDataJSON()).toMatchObject({
                    recipients: recovered,
                    times: ["08:00"],
                    expected_revision: 1,
                });
                expect((await commit.response())?.status()).toBe(200);
                await expect(line(editor, saved)).toBeFocused();
                await expect(row(recovered.length)).toHaveValue(sharedMailbox);
                await page.reload();
                for (const [index, mailbox] of recovered.entries())
                    await expect(row(index + 1)).toHaveValue(mailbox);
                await expect(row(recovered.length + 1)).toHaveCount(0);
                if (!hidden) {
                    const summary = editor
                        .getByRole("heading", {
                            name: copy.whoSeesWhat,
                            exact: true,
                        })
                        .locator("xpath=..");
                    await expect(listed(summary)).toHaveText([
                        copy.roles.to,
                        ADMIN,
                        copy.roles.cc,
                        personalAddress,
                    ]);
                }
            });

test("a support visit with editing off sees the administrator's address group and sent mailboxes", async ({
    page,
}) => {
    const { account } = await reminderApi(page, {
        hidden: false,
        enabled: true,
        recipients: [personalAddress],
        typed: { [personalAddress]: "bcc" },
        deliveries: [
            {
                status: "sent",
                recipients: [sharedMailbox],
                recipient_roles: [{ address: sharedMailbox, role: "bcc" }],
                recipient_count: 1,
            },
        ],
    });
    account.current = accountWith(adminUser);
    const endsAt = await page.evaluate(() =>
        new Date(Date.now() + 30 * 60_000).toISOString(),
    );
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: {
                ...sessionIdentity(account.current),
                language: "en",
                support: {
                    visit_id: 7,
                    tenant_id: 1,
                    workspace: "Sunfield Energy",
                    ends_at: endsAt,
                    editing: false,
                },
            },
        }),
    );
    await page.route("**/api/tenants/", (route) => {
        expect(route.request().headers()["x-support-visit"]).toBe("7");
        return route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Sunfield Energy", role: "admin" }),
            ]),
        });
    });
    await page.goto(reminderSettings);
    await expect(
        page.getByRole("region", { name: "Support visit" }),
    ).toBeVisible();
    const addresses = panel(page).getByRole("group", {
        name: english.Reminders.otherAddresses,
        exact: true,
    });
    await expect(addresses.getByRole("textbox")).toHaveValue(personalAddress);
    await expect(radio(page, personalAddress, "Bcc")).toBeChecked();
    await page
        .locator("summary", { hasText: "Forecast email history" })
        .click();
    const deliveryRow = page.locator("ul li details").first();
    await deliveryRow.locator("summary").click();
    await expect(
        deliveryRow.getByText(sharedMailbox, { exact: true }),
    ).toBeVisible();
    await expect(deliveryRow.getByText("Bcc", { exact: true })).toBeVisible();
    await expect(saveButton(page)).toBeVisible();
});

test("address data stays hidden after administration moves, through two language switches with held reads, until an administrator read arrives", async ({
    page,
}) => {
    let role: "admin" | "viewer" = "admin";
    let answersViewer = false;
    const { answerLater } = await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        includeMembers: true,
        hidden: false,
        viewer: (method) => answersViewer && method === "GET",
        deliveries: [SENT_TO_TEAM],
    });
    await asRole(page, () => role);
    await trackReads(page, reminders);
    await speaking(page);
    await openReminders(page);
    await expect(typedFields(page)).toHaveValue(OUTSIDE);
    await page
        .locator("summary", { hasText: "Forecast email history" })
        .click();
    await page.locator("ul li details summary").first().click();
    await expect(page.getByText(`${MEMBER} Cc`)).toBeVisible();
    const turkish = answerLater("GET");
    const english = answerLater("GET");
    try {
        role = "viewer";
        await speak(page, "tr");
        await turkish.committed;
        answersViewer = true;
        await expect(typedFields(page)).toHaveCount(0);
        const seen = await watchFor(page, [MEMBER, OUTSIDE]);
        await expect(page.getByRole("radio")).toHaveCount(0);
        await expect(page.getByRole("button", { name: "Kaydet" })).toHaveCount(
            0,
        );
        await speak(page, "en");
        await english.committed;
        expect(await seen()).toEqual([]);
        await expect(saveButton(page)).toHaveCount(0);
        const late = answerTo(page, await turkish.request);
        turkish.release();
        await late;
        await readsApplied(page, "/api/tenants/");
        const tenants = nextRequest(page, isTenants);
        await page.clock.fastForward("00:10");
        await page.evaluate(() =>
            window.dispatchEvent(new Event("visibilitychange")),
        );
        await (await tenants).response();
        await expectEmailOff(page);
        await expect(typedFields(page)).toHaveCount(0);
        expect(await seen()).toEqual([]);
        const fresh = answerTo(page, await english.request);
        english.release();
        await fresh;
        await expectEmailOff(page);
        expect(await seen()).toEqual([]);
        await expect(saveButton(page)).toHaveCount(0);
    } finally {
        turkish.release();
        english.release();
    }
    role = "admin";
    answersViewer = false;
    await readsApplied(page, "/api/tenants/");
    await readsApplied(page, reminders);
    const tenants = nextRequest(page, isTenants);
    await refetch(page);
    await (await tenants).response();
    await expect(typedFields(page)).toHaveValue(OUTSIDE);
    await expect(saveButton(page)).toBeEnabled();
});

test("losing administration while the review is open closes it, sends nothing and discards the draft", async ({
    page,
}) => {
    let role: "admin" | "viewer" = "admin";
    await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        includeMembers: true,
        hidden: false,
        viewer: (method) => role === "viewer" && method === "GET",
    });
    await asRole(page, () => role);
    await trackReads(page, reminders);
    const writes = sent(page, isWrite);
    await openReminders(page);
    await radio(page, OUTSIDE, "Cc").check();
    await time(page, 1).fill("09:00");
    await review(page);
    await readsApplied(page, "/api/tenants/");
    const tenants = nextRequest(page, isTenants);
    const replacement = page.waitForRequest(isPanelRead);
    role = "viewer";
    await page.clock.runFor(120_001);
    await (await tenants).response();
    await readsApplied(page, "/api/tenants/");
    await expect(dialog(page)).toHaveCount(0);
    await expect(typedFields(page)).toHaveCount(0);
    await expectEmailOff(page);
    expect(writes).toEqual([]);
    await replacement;
    await readsApplied(page, reminders);
    role = "admin";
    await refetch(page);
    await expect(radio(page, OUTSIDE, "Default")).toBeChecked();
    await expect(time(page, 1)).toHaveValue("08:00");
    expect(writes).toEqual([]);
});

test("a save the server refuses because administration moved, after the review, shows nothing of the addresses again and says that nothing was saved", async ({
    page,
}) => {
    let transferred = false;
    const { answerLater } = await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        includeMembers: true,
        hidden: false,
        viewer: () => transferred,
        deliveries: [SENT_TO_TEAM],
    });
    await asRole(page, () => (transferred ? "viewer" : "admin"));
    const after = order(page);
    await openReminders(page);
    await page
        .locator("summary", { hasText: "Forecast email history" })
        .click();
    await page.locator("ul li details summary").first().click();
    await expect(page.getByText(`${MEMBER} Cc`)).toBeVisible();
    await time(page, 1).fill("09:00");
    await review(page);
    transferred = true;
    const following = answerLater("GET");
    try {
        const put = nextRequest(page, isWrite);
        const tenantsRead = nextRequest(page, isTenants);
        await confirmButton(page).click();
        const write = await put;
        const refusal = (await write.response())!;
        expect([refusal.status(), (await refusal.json()).code]).toEqual([
            403,
            "workspace_admin_required",
        ]);
        await expect(line(page, LOST)).toBeFocused();
        const seen = await watchFor(page, [MEMBER, OUTSIDE]);
        expect(await seen()).toEqual([]);
        await expect(dialog(page)).toHaveCount(0);
        await expect(page.getByRole("radio")).toHaveCount(0);
        await expect(saveButton(page)).toHaveCount(0);
        await expect(typedFields(page)).toHaveCount(0);
        const held = await following.request;
        const answered = answerTo(page, held);
        following.release();
        await answered;
        await expectEmailOff(page);
        const tenants = await tenantsRead;
        expect(after(write, isTenants)).toContain(tenants);
        await tenants.response();
        expect(after(write, isRead)[0]).toBe(held);
        await expect(saveButton(page)).toHaveCount(0);
        expect(await seen()).toEqual([]);
    } finally {
        following.release();
    }
    transferred = false;
    await refetch(page);
    await expect(time(page, 1)).toHaveValue("08:00");
});

for (const visible of [true, false])
    test(`a ${visible ? "review" : "hidden save"} the server refuses because administration moved before Save ends the editing the same way`, async ({
        page,
    }) => {
        let transferred = false;
        const { answerLater } = await reminderApi(page, {
            recipients: [OUTSIDE],
            members: TEAM,
            includeMembers: true,
            hidden: !visible,
            viewer: () => transferred,
            deliveries: [SENT_TO_TEAM],
        });
        await asRole(page, () => (transferred ? "viewer" : "admin"));
        const after = order(page);
        await openReminders(page);
        await time(page, 1).fill("09:00");
        transferred = true;
        const following = answerLater("GET");
        try {
            const refused = nextRequest(page, visible ? isPreview : isWrite);
            const tenantsRead = nextRequest(page, isTenants);
            await saveButton(page).click();
            const request = await refused;
            const refusal = (await request.response())!;
            expect([refusal.status(), (await refusal.json()).code]).toEqual([
                403,
                "workspace_admin_required",
            ]);
            await expect(line(page, LOST)).toBeFocused();
            const seen = await watchFor(page, [MEMBER, OUTSIDE]);
            expect(await seen()).toEqual([]);
            await expect(dialog(page)).toHaveCount(0);
            await expect(saveButton(page)).toHaveCount(0);
            const held = await following.request;
            const answered = answerTo(page, held);
            following.release();
            await answered;
            await expectEmailOff(page);
            expect(after(request, isRead)[0]).toBe(held);
            const tenants = await tenantsRead;
            expect(after(request, isTenants)).toContain(tenants);
            await tenants.response();
            expect(await seen()).toEqual([]);
            expect(after(request, isWrite)).toEqual([]);
        } finally {
            following.release();
        }
    });

test("an administrator answer read before administration moved never returns after the read that follows the loss fails", async ({
    page,
}) => {
    let role: "admin" | "viewer" = "admin";
    const { answerLater, failNext } = await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        includeMembers: true,
        hidden: false,
    });
    await asRole(page, () => role);
    await openReminders(page);
    await expect(typedFields(page)).toHaveValue(OUTSIDE);
    role = "viewer";
    failNext("GET");
    failNext("GET");
    await page.clock.fastForward("00:10");
    await page.evaluate(() =>
        window.dispatchEvent(new Event("visibilitychange")),
    );
    await expect(panel(page).getByRole("alert")).toHaveText(
        `${UNAVAILABLE}Try again`,
    );
    await expect(retryButton(page)).toHaveCount(1);
    await expect(typedFields(page)).toHaveCount(0);
    await saveElsewhere(page, { ...SAVED, recipients: [THIRD] });
    role = "admin";
    const seen = await watchFor(page, [OUTSIDE]);
    const following = answerLater("GET");
    try {
        const tenants = nextRequest(page, isTenants);
        await page.clock.fastForward("00:10");
        await page.evaluate(() =>
            window.dispatchEvent(new Event("visibilitychange")),
        );
        await (await tenants).response();
        const held = await following.request;
        await expect(typedFields(page)).toHaveCount(0);
        expect(await seen()).toEqual([]);
        const answered = answerTo(page, held);
        following.release();
        await answered;
        await expect(typedFields(page)).toHaveValue(THIRD);
        expect(await seen()).toEqual([]);
    } finally {
        following.release();
    }
});

test("returning to the reminders while the read after a save is held shows the loading line and then the saved configuration", async ({
    page,
}) => {
    const { answerLater } = await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        includeMembers: true,
        hidden: true,
    });
    await openReminders(page);
    await expect(line(page, HIDDEN_TODAY)).toBeVisible();
    await hideBox(page).uncheck();
    await review(page);
    const following = answerLater("GET");
    try {
        await confirmButton(page).click();
        await following.committed;
        await page
            .getByRole("button", { name: "Technical details", exact: true })
            .click();
        await page
            .getByRole("button", { name: "Forecast email", exact: true })
            .click();
        await expect(panel(page).getByRole("status")).toHaveText(LOADING);
        await expect(saveButton(page)).toHaveCount(0);
        await expect(typedFields(page)).toHaveCount(0);
        await expect(hideBox(page)).toHaveCount(0);
        await expect(line(page, HIDDEN_TODAY)).toHaveCount(0);
        const answered = answerTo(page, await following.request);
        following.release();
        await answered;
    } finally {
        following.release();
    }
    await expect(hideBox(page)).not.toBeChecked();
    await expect(listed(savedView(page))).toHaveText([
        "To",
        ADMIN,
        "Cc",
        MEMBER,
    ]);
    await expect(line(page, HIDDEN_TODAY)).toHaveCount(0);
});

test("leaving the reminders while a hidden save is held asks first, and after Stay its answer shows the saved placement", async ({
    page,
}) => {
    const SUMMARY =
        "Unless you choose otherwise, the workspace administrator is in To, other members are in Cc (in To while nobody else is), and other addresses are in Bcc.";
    const { answerLater } = await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        includeMembers: true,
        hidden: false,
    });
    await openReminders(page);
    await expect(line(page, SUMMARY)).toBeVisible();
    await hideBox(page).check();
    const write = answerLater("PUT");
    try {
        await saveButton(page).click();
        await write.committed;
        const asked = new Promise<string>((resolve) =>
            page.once("dialog", (dialog) => {
                resolve(dialog.type());
                void dialog.dismiss();
            }),
        );
        await page
            .getByRole("button", { name: "Technical details", exact: true })
            .click();
        expect(await asked).toBe("beforeunload");
        await expect(hideBox(page)).toBeChecked();
        const held = await write.request;
        const answered = answerTo(page, held);
        write.release();
        await answered;
        await expect(line(page, HIDDEN_TODAY)).toBeVisible();
        await expect(line(page, SUMMARY)).toHaveCount(0);
        await expect(hideBox(page)).toBeChecked();
    } finally {
        write.release();
    }
});

test("a save whose following read fails leaves one Try again, the reader's, and it opens the saved read for editing", async ({
    page,
}) => {
    const { failNext } = await reminderApi(page);
    await openReminders(page);
    await page.getByRole("button", { name: "Add time", exact: true }).click();
    await time(page, 2).fill("07:00");
    failNext("GET");
    const put = nextRequest(page, isWrite);
    const read = nextRequest(page, isRead);
    await saveButton(page).click();
    await (await put).response();
    await expect(line(page, SAVED_LINE)).toBeFocused();
    expect((await (await read).response())!.status()).toBe(503);
    await expect(panel(page).getByRole("alert")).toHaveText(
        `${UNAVAILABLE}Try again`,
    );
    await expect(retryButton(page)).toHaveCount(1);
    await expect(saveButton(page)).toHaveCount(0);
    await expect(time(page, 1)).toHaveCount(0);
    const again = nextRequest(page, isRead);
    await retryButton(page).click();
    await (await again).response();
    await expect(time(page, 1)).toHaveValue("07:00");
    await expect(time(page, 2)).toHaveValue("08:00");
    await expect(saveButton(page)).toBeEnabled();
    await expect(panel(page).getByRole("alert")).toHaveCount(0);
    await expect(retryButton(page)).toHaveCount(0);
});

test("a language switch while the read after a save is held and fails leaves no failure once the replacement read succeeds", async ({
    page,
}) => {
    const { answerLater, failNext } = await reminderApi(page);
    await speaking(page);
    await openReminders(page);
    await time(page, 1).fill("07:00");
    const following = answerLater("GET");
    failNext("GET");
    try {
        await saveButton(page).click();
        const held = await following.request;
        const replacement = nextRequest(page, isRead);
        await speak(page, "tr");
        await (await replacement).response();
        await expect(
            page.getByLabel("Gönderim saati 1", { exact: true }),
        ).toHaveValue("07:00");
        const failure = await watchFor(page, [UNAVAILABLE, "Tekrar dene"]);
        const answered = answerTo(page, held);
        following.release();
        expect((await answered).status()).toBe(503);
        await expect(
            page.getByLabel("Gönderim saati 1", { exact: true }),
        ).toHaveValue("07:00");
        await expect(panel(page).getByRole("alert")).toHaveCount(0);
        const later = nextRequest(page, isRead);
        await speak(page, "en");
        await (await later).response();
        expect(await failure()).toEqual([]);
        await expect(time(page, 1)).toHaveValue("07:00");
        await expect(panel(page).getByRole("alert")).toHaveCount(0);
        await expect(retryButton(page)).toHaveCount(0);
    } finally {
        following.release();
    }
});

test("after a conflict Save returns only with the read that follows, the form shows what is stored and the next review carries its revision", async ({
    page,
}) => {
    const { answerLater } = await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        includeMembers: true,
        hidden: false,
    });
    await openReminders(page);
    await time(page, 1).fill("09:00");
    await review(page);
    await saveElsewhere(page, { ...SAVED, times: ["10:00"] });
    const following = answerLater("GET");
    try {
        const put = nextRequest(page, isWrite);
        await confirmButton(page).click();
        const refusal = (await (await put).response())!;
        expect([refusal.status(), (await refusal.json()).code]).toEqual([
            409,
            "reminder_schedule_changed",
        ]);
        await following.committed;
        await expect(line(page, CHANGED)).toBeFocused();
        await expect(saveButton(page)).toHaveCount(0);
        await expect(typedFields(page)).toHaveCount(0);
        const answered = answerTo(page, await following.request);
        following.release();
        await answered;
    } finally {
        following.release();
    }
    await expect(saveButton(page)).toBeEnabled();
    await expect(time(page, 1)).toHaveValue("10:00");
    await time(page, 1).fill("09:00");
    const { previewed } = await review(page);
    expect(previewed).toMatchObject({ expected_revision: 1, times: ["09:00"] });
});

for (const touched of [false, true]) {
    test(`a visible save from another tab shows its Cc in the saved view and nothing says everyone is hidden${touched ? ", with an edited time kept" : ""}`, async ({
        page,
    }) => {
        await reminderApi(page, {
            recipients: [OUTSIDE],
            members: TEAM,
            includeMembers: true,
            hidden: true,
        });
        await openReminders(page);
        await expect(line(page, HIDDEN_TODAY)).toBeVisible();
        if (touched) await time(page, 1).fill("09:00");
        await saveElsewhere(page, {
            ...SAVED,
            address_roles: [{ address: OUTSIDE, role: "cc", memberships: [] }],
        });
        await refetch(page);
        await expect(listed(savedView(page))).toHaveText([
            "To",
            ADMIN,
            "Cc",
            MEMBER,
            `${OUTSIDE}${OUTSIDE_MARK}`,
        ]);
        await expect(hideBox(page)).not.toBeChecked();
        await expect(line(page, HIDDEN_TODAY)).toHaveCount(0);
        await expect(page.getByText(/All recipients are hidden/)).toHaveCount(
            0,
        );
        await expect(radio(page, OUTSIDE, "Cc")).toBeChecked();
        await expect(time(page, 1)).toHaveValue(touched ? "09:00" : "08:00");
    });
}

test("a newer read stays in the saved view through a language switch whose read is held and fails, and the draft stays", async ({
    page,
}) => {
    const { answerLater, failNext } = await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        includeMembers: true,
        hidden: false,
    });
    await speaking(page);
    await openReminders(page);
    await time(page, 1).fill("09:00");
    await saveElsewhere(page, {
        ...SAVED,
        address_roles: [{ address: OUTSIDE, role: "cc", memberships: [] }],
    });
    await refetch(page);
    await expect(listed(savedView(page))).toContainText([
        `${OUTSIDE}${OUTSIDE_MARK}`,
    ]);
    const held = answerLater("GET");
    failNext("GET");
    try {
        await switchLanguageInPlace(page, "tr");
        const request = await held.request;
        const turkish = page
            .getByRole("heading", { name: "Kim neyi görür", exact: true })
            .locator("xpath=..");
        await expect(listed(turkish)).toHaveText([
            "Kime",
            ADMIN,
            "Bilgi",
            MEMBER,
            `${OUTSIDE}Üye adresi değil`,
        ]);
        const failed = answerTo(page, request);
        held.release();
        expect((await failed).status()).toBe(503);
        await expect(
            page.getByRole("alert").filter({ hasText: /./ }),
        ).not.toHaveCount(0);
        await expect(listed(turkish)).toHaveText([
            "Kime",
            ADMIN,
            "Bilgi",
            MEMBER,
            `${OUTSIDE}Üye adresi değil`,
        ]);
        await expect(
            page.getByLabel("Gönderim saati 1", { exact: true }),
        ).toHaveValue("09:00");
    } finally {
        held.release();
    }
});

test("the review freezes the draft, a changed draft is reviewed again and the save sends exactly the reviewed body and digest", async ({
    page,
}) => {
    await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        includeMembers: true,
        hidden: false,
    });
    const previews = sent(page, isPreview);
    await openReminders(page);
    await review(page);
    const enabled = page.getByLabel("Send forecast email for this plant");
    await expect(enabled).toBeDisabled();
    await expect(time(page, 1)).toBeDisabled();
    await expect(radio(page, MEMBER, "Bcc")).toBeDisabled();
    await expect(
        page.getByRole("button", { name: "Saving…", exact: true }),
    ).toBeDisabled();
    await cancelButton(page).click();
    await expect(dialog(page)).toHaveCount(0);
    await expect(saveButton(page)).toBeFocused();
    await expect(line(page, SAVED_LINE)).toHaveCount(0);
    await enabled.check();
    const { previewed, answer, body } = await saveVisible(page);
    expect(previews).toHaveLength(2);
    expect(previews[0]).toMatchObject({ enabled: false });
    expect(previewed).toMatchObject({ enabled: true });
    expect(body).toEqual({ ...previewed, disclosure: answer.disclosure });
    await expect(enabled).toBeChecked();
});

test("a digest that differs at the save closes the review, shows what is stored and the next save reviews the new answer", async ({
    page,
}) => {
    const { persons } = await reminderApi(page, {
        recipients: [OUTSIDE],
        members: [
            ADMIN,
            MEMBER,
            { membership: 3, primary: OUTSIDE, verified: [] },
        ],
        includeMembers: true,
        hidden: false,
    });
    await openReminders(page);
    await time(page, 1).fill("09:00");
    await review(page);
    await expect(listed(dialog(page))).toHaveText(["To", ADMIN, "Cc", MEMBER]);
    persons[2]!.verified = [OUTSIDE];
    const put = nextRequest(page, isWrite);
    const reading = nextRequest(page, isRead);
    const after = order(page);
    await confirmButton(page).click();
    const write = await put;
    const refused = (await write.response())!;
    expect([refused.status(), (await refused.json()).code]).toEqual([
        409,
        "reminder_disclosure_changed",
    ]);
    await expect(dialog(page)).toHaveCount(0);
    await expect(line(page, CHANGED)).toBeFocused();
    const read = await reading;
    expect(after(write, isRead)[0]).toBe(read);
    await read.response();
    await expect(time(page, 1)).toHaveValue("08:00");
    await expect(listed(savedView(page))).toHaveText([
        "To",
        ADMIN,
        "Cc",
        MEMBER,
        OUTSIDE,
    ]);
    await time(page, 1).fill("09:00");
    await review(page);
    await expect(line(page, CHANGED)).toHaveCount(0);
    await expect(listed(dialog(page))).toHaveText([
        "To",
        ADMIN,
        "Cc",
        MEMBER,
        OUTSIDE,
    ]);
    await confirmButton(page).click();
    await expect(line(page, SAVED_LINE)).toBeFocused();
    await expect(saveButton(page)).toBeEnabled();
    await expect(time(page, 1)).toHaveValue("09:00");
});

for (const after of [true, false])
    test(`a save whose answer is ${after ? "lost after the write" : "a server failure before the write"} says the outcome is unknown and keeps the draft with its revision, so ${after ? "the next save is refused and shows what is stored" : "the next save is reviewed"}`, async ({
        page,
    }) => {
        const { answerLater, failNext } = await reminderApi(page, {
            recipients: [OUTSIDE],
            members: TEAM,
            includeMembers: true,
            hidden: false,
        });
        await openReminders(page);
        await radio(page, MEMBER, "To").check();
        await review(page);
        const write = answerLater("PUT");
        if (after) failNext("PUT", "after", "lost");
        else failNext("PUT");
        try {
            await confirmButton(page).click();
            const request = await write.request;
            const reading = nextRequest(page, isRead);
            if (after) {
                const lost = page.waitForEvent(
                    "requestfailed",
                    (failed) => failed === request,
                );
                write.release();
                await lost;
            } else {
                const answered = answerTo(page, request);
                write.release();
                expect((await answered).status()).toBe(503);
            }
            await expect(dialog(page)).toHaveCount(0);
            await expect(line(page, KEPT(UNKNOWN))).toBeFocused();
            await expect(confirmButton(page)).toHaveCount(0);
            await (await reading).response();
        } finally {
            write.release();
        }
        await expect(listed(savedView(page))).toHaveText(
            after ? ["To", ADMIN, MEMBER] : ["To", ADMIN, "Cc", MEMBER],
        );
        await expect(radio(page, MEMBER, "To")).toBeChecked();
        await expect(line(page, KEPT(UNKNOWN))).toBeVisible();
        const preview = nextRequest(page, isPreview);
        await saveButton(page).click();
        expect((await preview).postDataJSON()).toMatchObject({
            expected_revision: 0,
            member_roles: [{ memberships: [2], address: MEMBER, role: "to" }],
        });
        if (after) {
            await expect(line(page, CHANGED)).toBeFocused();
            await expect(dialog(page)).toHaveCount(0);
            await expect(radio(page, MEMBER, "To")).toBeChecked();
            return;
        }
        await confirmButton(page).click();
        await expect(line(page, SAVED_LINE)).toBeFocused();
    });

test("a hidden result is saved with one PUT, without a preview or a review, and the reader's loading line stands in until the read that follows", async ({
    page,
}) => {
    const { answerLater } = await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        includeMembers: true,
        hidden: false,
    });
    const previews = sent(page, isPreview);
    const writes = sent(page, isWrite);
    await openReminders(page);
    await hideBox(page).check();
    await expect(page.getByRole("radio")).toHaveCount(0);
    const following = answerLater("GET");
    let body: Record<string, unknown>;
    try {
        const request = nextRequest(page, isWrite);
        await saveButton(page).click();
        body = (await request).postDataJSON();
        await following.committed;
        await expect(line(page, SAVED_LINE)).toBeFocused();
        await expect(panel(page).getByRole("status")).toHaveText(LOADING);
        await expect(saveButton(page)).toHaveCount(0);
        await expect(heading(page)).toHaveCount(0);
        const answered = answerTo(page, await following.request);
        following.release();
        await answered;
    } finally {
        following.release();
    }
    await expect(saveButton(page)).toBeEnabled();
    await expect(line(page, SAVED_LINE)).toBeFocused();
    expect(body).toMatchObject({ hide_recipients: true });
    expect(body).not.toHaveProperty("disclosure");
    expect(previews).toEqual([]);
    expect(writes).toHaveLength(1);
    await expect(dialog(page)).toHaveCount(0);
    await expect(line(page, HIDDEN_TODAY)).toBeVisible();
});

test("a confirmed visible save moves focus to the outcome line after the dialog has closed", async ({
    page,
}) => {
    await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        includeMembers: true,
        hidden: false,
    });
    await openReminders(page);
    await review(page);
    await confirmButton(page).click();
    await expect(line(page, SAVED_LINE)).toBeFocused();
    await expect(dialog(page)).toHaveCount(0);
    expect(
        await page.evaluate(() => ({
            inDialog: !!document.activeElement?.closest("dialog"),
            open: document.querySelectorAll("dialog[open]").length,
        })),
    ).toEqual({ inDialog: false, open: 0 });
});

test("a new typed address offers its role only once it is saved", async ({
    page,
}) => {
    await reminderApi(page, {
        recipients: [OUTSIDE],
        members: [ADMIN],
        hidden: false,
    });
    await openReminders(page);
    await page
        .getByRole("button", { name: "Add address", exact: true })
        .click();
    await address(page, 2).fill("new@example.test");
    await expect(group(page, "new@example.test")).toHaveCount(0);
    await expect(line(page, ONCE_SAVED)).toBeVisible();
    await expect(address(page, 2)).toHaveAccessibleDescription(ONCE_SAVED);
    const { body } = await saveVisible(page);
    expect(body.recipients).toEqual([OUTSIDE, "new@example.test"]);
    expect(body).not.toHaveProperty("address_roles");
    await expect(radio(page, "new@example.test", "Default")).toBeChecked();
    await expect(line(page, ONCE_SAVED)).toHaveCount(0);
    await expect(address(page, 2)).toHaveAccessibleDescription("");
});

test("a choice for a member who leaves is removed with a line naming the choice and the address, the rest of the draft stays and its save is refused because the members changed", async ({
    page,
}) => {
    const { persons } = await reminderApi(page, {
        recipients: [],
        members: [ADMIN, MEMBER, THIRD],
        includeMembers: true,
        hidden: false,
    });
    await openReminders(page);
    await radio(page, MEMBER, "Bcc").check();
    await radio(page, THIRD, "To").check();
    await time(page, 1).fill("09:00");
    persons[1]!.active = false;
    await refetch(page);
    await expect(line(page, DROPPED("Bcc", MEMBER))).toBeVisible();
    await expect(radio(page, THIRD, "To")).toBeChecked();
    await expect(time(page, 1)).toHaveValue("09:00");
    const refused = nextRequest(page, isPreview);
    await saveButton(page).click();
    const body = (await refused).postDataJSON();
    expect(body.member_roles).toEqual([
        { memberships: [3], address: THIRD, role: "to" },
    ]);
    expect(body.times).toEqual(["09:00"]);
    await expect(line(page, CHANGED)).toBeFocused();
    await expect(line(page, DROPPED("Bcc", MEMBER))).toHaveCount(0);
    await expect(time(page, 1)).toHaveValue("08:00");
});

test("a choice on a typed address whose row went elsewhere is dropped and named, never moved to the member who now holds the address", async ({
    page,
}) => {
    const { persons } = await reminderApi(page, {
        recipients: [OUTSIDE],
        members: [
            ADMIN,
            MEMBER,
            { membership: 3, primary: OUTSIDE, verified: [] },
        ],
        includeMembers: true,
        hidden: false,
    });
    await openReminders(page);
    await radio(page, OUTSIDE, "Cc").check();
    await saveElsewhere(page, { ...SAVED, recipients: [] });
    persons[2]!.verified = [OUTSIDE];
    await refetch(page);
    await expect(line(page, DROPPED("Cc", OUTSIDE))).toBeVisible();
    await expect(typedFields(page)).toHaveValue("");
    await expect(group(page, OUTSIDE)).toHaveCount(1);
    await expect(radio(page, OUTSIDE, "Default")).toBeChecked();
    await expect(radio(page, OUTSIDE, "Cc")).not.toBeChecked();
    const { body } = await saveVisible(page);
    expect(body).not.toHaveProperty("address_roles");
    expect(body).not.toHaveProperty("member_roles");
});

for (const how of ["Use the defaults for everyone", "Cc, then Default"])
    test(`a Default chosen on a typed row whose stored To rests is sent as a clear in both lists (${how})`, async ({
        page,
    }) => {
        await reminderApi(page, {
            recipients: [MEMBER],
            members: [ADMIN, { membership: 2, primary: MEMBER }],
            typed: { [MEMBER]: { role: "to", members: [] } },
            includeMembers: true,
            hidden: false,
        });
        await openReminders(page);
        await expect(radio(page, MEMBER, "Default")).toBeChecked();
        await expect(
            page.getByRole("listitem").filter({ hasText: MEMBER }),
        ).toContainText("Set under Other addresses");
        if (how === "Cc, then Default") {
            await radio(page, MEMBER, "Cc").check();
            await radio(page, MEMBER, "Default").check();
        } else await useDefaults(page).click();
        const { body } = await saveVisible(page);
        expect(body.address_roles).toEqual([
            { address: MEMBER, role: null, memberships: [2] },
        ]);
        expect(body.member_roles).toEqual(
            how === "Cc, then Default"
                ? [{ memberships: [2], address: MEMBER, role: null }]
                : [
                      { memberships: [1], address: ADMIN, role: null },
                      { memberships: [2], address: MEMBER, role: null },
                  ],
        );
    });

test("an active member keeps their own role control beside a typed row of their address that adds no recipient", async ({
    page,
}) => {
    const SHARED = "shared@example.test";
    const { persons } = await reminderApi(page, {
        recipients: [SHARED],
        members: [
            ADMIN,
            { membership: 2, primary: SHARED, active: false },
            { membership: 3, primary: "later@example.test" },
        ],
        includeMembers: true,
        hidden: false,
    });
    await openReminders(page);
    await expect(group(page, "later@example.test")).toBeVisible();
    persons[2]!.primary = SHARED;
    persons[2]!.verified = [SHARED];
    await refetch(page);
    const memberRow = page.getByRole("listitem").filter({ hasText: SHARED });
    await expect(memberRow.getByRole("radio")).toHaveCount(4);
    await expect(memberRow).not.toContainText("Set under Other addresses");
    await expect(line(page, `${SHARED} adds no recipient.`)).toBeVisible();
    await expect(group(page, SHARED)).toHaveCount(1);
    await radio(page, SHARED, "Cc").check();
    const { body } = await saveVisible(page);
    expect(body.member_roles).toEqual([
        { memberships: [3], address: SHARED, role: "cc" },
    ]);
    expect(body).not.toHaveProperty("address_roles");
});

for (const [difference, spelled] of [
    ["a leading space", " kim@example.test"],
    ["a non-ASCII letter whose lower case is ASCII", "Kim@example.test"],
] as const)
    test(`two members whose addresses differ only by ${difference} each choose their own role`, async ({
        page,
    }) => {
        const PLAIN = "kim@example.test";
        await reminderApi(page, {
            recipients: [],
            members: [
                ADMIN,
                { membership: 2, primary: spelled },
                { membership: 3, primary: PLAIN },
            ],
            includeMembers: true,
            hidden: false,
        });
        await openReminders(page);
        const rows = page
            .getByRole("listitem")
            .filter({ hasText: /im@example\.test/ });
        await expect(rows).toHaveCount(2);
        await rows
            .nth(0)
            .getByRole("radio", { name: "Bcc", exact: true })
            .check();
        await rows
            .nth(1)
            .getByRole("radio", { name: "Cc", exact: true })
            .check();
        await expect(
            rows.nth(0).getByRole("radio", { name: "Bcc", exact: true }),
        ).toBeChecked();
        const previewed = nextRequest(page, isPreview);
        await saveButton(page).click();
        expect((await previewed).postDataJSON().member_roles).toEqual([
            { memberships: [2], address: spelled, role: "bcc" },
            { memberships: [3], address: PLAIN, role: "cc" },
        ]);
    });

for (const cause of ["a member departs", "the address becomes typed"])
    test(`when ${cause}, focus on a removed member control moves to the visible Forecast email tab`, async ({
        page,
    }) => {
        const { depart } = await reminderApi(page, {
            recipients: [],
            members: [ADMIN, MEMBER, THIRD],
            includeMembers: true,
            hidden: false,
        });
        await openReminders(page);
        await time(page, 1).fill("09:00");
        const departure = cause === "a member departs";
        await radio(page, departure ? THIRD : MEMBER, "Default").focus();
        if (departure) depart(3);
        else await saveElsewhere(page, { ...SAVED, recipients: [MEMBER] });
        await refetch(page);
        if (departure) {
            await expect(group(page, THIRD)).toHaveCount(0);
            await expect(hideBox(page)).not.toBeChecked();
            await expect(radio(page, MEMBER, "Default")).toBeChecked();
            await expect(radio(page, ADMIN, "Default")).toBeChecked();
            await expect(line(page, DEPARTURE)).toHaveCount(0);
        } else
            await expect(
                page.getByRole("listitem").filter({ hasText: MEMBER }),
            ).toContainText("Set under Other addresses");
        await expectVisibleFocusOnTab(page);
        await expect(time(page, 1)).toHaveValue("09:00");
    });

for (const reviewing of [false, true])
    test(`a save answered after administration was lost and regained leaves the later draft${reviewing ? " and its closed review's draft, with focus on the active Forecast email tab" : ", the outcome line and focus"} alone and reads again`, async ({
        page,
    }) => {
        let revoked = false;
        const { answerLater } = await reminderApi(page, {
            recipients: [OUTSIDE],
            members: TEAM,
            includeMembers: true,
            hidden: false,
            viewer: (method) => revoked && method === "GET",
        });
        await asRole(page, () => "admin");
        await trackReads(page, reminders);
        await openReminders(page);
        const token = (await caller(page)("GET")).json.member_set;
        const enabled = page.getByLabel("Send forecast email for this plant");
        const outside = page.getByRole("button", {
            name: "Account",
            exact: true,
        });
        await time(page, 1).fill("09:00");
        await review(page);
        const write = answerLater("PUT");
        try {
            await confirmButton(page).click();
            await write.committed;
            revoked = true;
            let reads = 0;
            // refetch waits for a read it starts, so the read that read's answer starts is the second.
            const replacement = page.waitForRequest(
                (request) => isPanelRead(request) && ++reads === 2,
            );
            await refetch(page);
            await expectEmailOff(page);
            await expect(typedFields(page)).toHaveCount(0);
            await saveElsewhere(page, {
                ...SAVED,
                times: ["10:00"],
                expected_member_set: token,
            });
            await replacement;
            await readsApplied(page, reminders);
            revoked = false;
            await refetch(page);
            await expect(time(page, 1)).toHaveValue("10:00");
            await enabled.check();
            if (reviewing) await review(page);
            else await outside.focus();
            const held = await write.request;
            const answered = answerTo(page, held);
            const reading = nextRequest(page, isRead);
            write.release();
            await answered;
            await (await reading).response();
        } finally {
            write.release();
        }
        await expect(saveButton(page)).toBeEnabled();
        await expect(enabled).toBeChecked();
        await expect(time(page, 1)).toHaveValue("10:00");
        await expect(line(page, SAVED_LINE)).toHaveCount(0);
        await expect(dialog(page)).toHaveCount(0);
        if (reviewing) await expectVisibleFocusOnTab(page);
        else await expect(outside).toBeFocused();
    });

async function reviewThenDrop(
    page: Page,
    viewer?: (method: string) => boolean,
) {
    const api = await reminderApi(page, {
        recipients: [],
        members: [ADMIN, MEMBER, THIRD],
        includeMembers: true,
        hidden: false,
        viewer,
    });
    return {
        ...api,
        start: async () => {
            await openReminders(page);
            await radio(page, MEMBER, "Bcc").check();
            await time(page, 1).fill("09:00");
            await review(page);
            api.persons[1]!.active = false;
            await refetch(page);
            await expect(line(page, DROPPED("Bcc", MEMBER))).toBeVisible();
        },
    };
}

test("a confirmed save answered 409 after a read dropped a reviewed choice closes the review before the read that follows is delivered, and keeps the remaining draft", async ({
    page,
}) => {
    const { start } = await reviewThenDrop(page);
    await start();
    await page.clock.pauseAt(await page.evaluate(() => Date.now() + 1000));
    const put = nextRequest(page, isWrite);
    const reading = nextRequest(page, isRead);
    await confirmButton(page).click();
    expect((await (await put).response())!.status()).toBe(409);
    await (await reading).response();
    await expect(dialog(page)).toHaveCount(0);
    await page.clock.resume();
    await expect(saveButton(page)).toBeEnabled();
    await expect(time(page, 1)).toHaveValue("09:00");
    await expect(line(page, DROPPED("Bcc", MEMBER))).toBeVisible();
});

test("a save refused because administration moved, after a read dropped a reviewed choice, drops the remaining edits once a read carries no addresses", async ({
    page,
}) => {
    let role: "admin" | "viewer" = "admin";
    let revoked = false;
    const { start, failNext } = await reviewThenDrop(
        page,
        (method) => revoked && method === "GET",
    );
    await asRole(page, () => role);
    await start();
    failNext("PUT", "before", {
        status: 403,
        code: "workspace_admin_required",
    });
    revoked = true;
    role = "viewer";
    await confirmButton(page).click();
    await expectEmailOff(page);
    revoked = false;
    role = "admin";
    await tenantsAgain(page);
    await expect(saveButton(page)).toBeEnabled();
    await expect(time(page, 1)).toHaveValue("08:00");
});

async function atOutcomeFocus(page: Page, needles: string[]) {
    await page.evaluate((needles) => {
        const seen: unknown[] = [];
        document.addEventListener("focusin", (event) => {
            const target = event.target as Element;
            const section = target.closest("section");
            if (target.tagName !== "P" || !target.closest("[aria-live]"))
                return;
            const shown = [
                document.body.textContent ?? "",
                ...[...document.querySelectorAll("input")].map(
                    (input) => input.value,
                ),
            ].join("\n");
            seen.push({
                addresses: needles.filter((needle) => shown.includes(needle)),
                saves: section?.querySelectorAll("button[type=submit]").length,
                dialogs: document.querySelectorAll("dialog").length,
                radios: section?.querySelectorAll("input[type=radio]").length,
            });
        });
        (window as unknown as { atFocus: unknown[] }).atFocus = seen;
    }, needles);
    return () =>
        page.evaluate(
            () => (window as unknown as { atFocus: unknown[] }).atFocus,
        );
}

for (const ending of ["refused", "saved", "changed", "unknown"] as const)
    test(`when a confirmed save ends ${ending}, the outcome line takes focus in a view without the old answer, its form or its review`, async ({
        page,
    }) => {
        const { failNext } = await reminderApi(page, {
            recipients: [OUTSIDE],
            members: TEAM,
            includeMembers: true,
            hidden: false,
            deliveries: [SENT_TO_TEAM],
        });
        await openReminders(page);
        await page
            .locator("summary", { hasText: "Forecast email history" })
            .click();
        await page.locator("ul li details summary").first().click();
        await expect(page.getByText(`${MEMBER} Cc`)).toBeVisible();
        await time(page, 1).fill("09:00");
        await review(page);
        if (ending === "refused")
            failNext("PUT", "before", {
                status: 403,
                code: "workspace_admin_required",
            });
        if (ending === "changed")
            await saveElsewhere(page, { ...SAVED, times: ["10:00"] });
        if (ending === "unknown") failNext("PUT");
        const focused = await atOutcomeFocus(page, [MEMBER, OUTSIDE]);
        await confirmButton(page).click();
        await expect(
            line(
                page,
                {
                    refused: LOST,
                    saved: SAVED_LINE,
                    changed: CHANGED,
                    unknown: KEPT(UNKNOWN),
                }[ending],
            ),
        ).toBeFocused();
        expect(await focused()).toEqual([
            { addresses: [], saves: 0, dialogs: 0, radios: 0 },
        ]);
    });

test("an administrator answer cached before administration moved is discarded when a viewer opens the reminders again and never returns", async ({
    page,
}) => {
    let role: "admin" | "viewer" = "admin";
    let unavailable = false;
    const { answerLater } = await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        includeMembers: true,
        hidden: false,
    });
    await page.route("**/reminders/", (route) =>
        unavailable && route.request().method() === "GET"
            ? route.fulfill({
                  status: 503,
                  json: errorBody("server_error", UNAVAILABLE),
              })
            : route.fallback(),
    );
    await asRole(page, () => role);
    await openReminders(page);
    await expect(typedFields(page)).toHaveValue(OUTSIDE);
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    await expect(typedFields(page)).toHaveCount(0);
    role = "viewer";
    await tenantsAgain(page);
    await saveElsewhere(page, { ...SAVED, recipients: [THIRD] });
    unavailable = true;
    const seen = await watchFor(page, [OUTSIDE]);
    await page
        .getByRole("button", { name: "Forecast email", exact: true })
        .click();
    await expect(panel(page).getByRole("alert")).toContainText(UNAVAILABLE);
    unavailable = false;
    role = "admin";
    const following = answerLater("GET");
    try {
        await tenantsAgain(page);
        const held = await following.request;
        await expect(typedFields(page)).toHaveCount(0);
        expect(await seen()).toEqual([]);
        const answered = answerTo(page, held);
        following.release();
        await answered;
        await expect(typedFields(page)).toHaveValue(THIRD);
        expect(await seen()).toEqual([]);
    } finally {
        following.release();
    }
});

for (const cached of [true, false])
    test(`a viewer whose reminders read still carries addresses discards it once and reads no more, ${cached ? "over an administrator answer cached before administration moved" : "when the first read of the panel carries them"}`, async ({
        page,
    }) => {
        let role: "admin" | "viewer" = cached ? "admin" : "viewer";
        const addresses = [OUTSIDE, THIRD, MEMBER, JOINER, DELIVERED];
        const { persons } = await reminderApi(page, {
            enabled: true,
            recipients: [OUTSIDE],
            deliveries: [
                {
                    recipients: [DELIVERED],
                    recipient_roles: [{ address: DELIVERED, role: "bcc" }],
                    recipient_count: 1,
                },
            ],
            members: [
                ADMIN,
                { membership: 2, primary: MEMBER, active: !cached },
                { membership: 3, primary: JOINER, active: false },
            ],
            includeMembers: true,
            hidden: false,
        });
        await asRole(page, () => role);
        await speaking(page);
        const after = order(page);
        const reads: Request[] = [];
        page.on("request", (request) => {
            if (isRead(request.method(), request.url())) reads.push(request);
        });
        let opened = 0;
        let seen: () => Promise<string[]>;
        if (cached) {
            await openReminders(page);
            await expect(typedFields(page)).toHaveValue(OUTSIDE);
            const located = nextRequest(
                page,
                (method, url) =>
                    method === "GET" &&
                    url.endsWith("/location-change-requests/"),
            );
            await page
                .getByRole("button", { name: "Technical details", exact: true })
                .click();
            await located;
            seen = await watchFor(page, [
                ...addresses,
                "4 recipients",
                "4 alıcı",
            ]);
            role = "viewer";
            await tenantsAgain(page);
            await expect(
                page.getByRole("button", { name: "Members", exact: true }),
            ).toHaveCount(0);
            await saveElsewhere(page, {
                ...SAVED,
                enabled: true,
                recipients: [OUTSIDE, THIRD],
            });
            opened = reads.length;
            const stale = await readAnsweredOnRelease(page);
            try {
                await page
                    .getByRole("button", {
                        name: "Forecast email",
                        exact: true,
                    })
                    .click();
                const held = await stale.request;
                await expect.poll(() => reads.length - opened).toBe(2);
                await reads.at(-1)!.response();
                await expect(line(panel(page), "3 recipients")).toBeVisible();
                persons[1]!.active = true;
                const late = answerTo(page, held);
                stale.release();
                await late;
            } finally {
                stale.release();
            }
        } else {
            seen = await watchFromStart(page, addresses);
            await openReminders(page);
            await expect.poll(() => reads.length).toBe(2);
            await reads.at(-1)!.response();
        }
        await expect(line(panel(page), "3 recipients")).toBeVisible();
        persons[2]!.active = true;
        const switched = nextRequest(
            page,
            (method, url) => method === "GET" && url.endsWith("/api/session/"),
        );
        const read = nextRequest(page, isRead);
        await speak(page, "tr");
        const post = await switched;
        await (await read).response();
        await expect(
            line(
                page.getByRole("region", {
                    name: "Tahmin e-postası",
                    exact: true,
                }),
                cached ? "5 alıcı" : "4 alıcı",
            ),
        ).toBeVisible();
        expect(after(post, isRead)).toEqual([await read]);
        expect(reads.length - opened).toBe(3);
        expect(await seen()).toEqual([]);
    });

for (const cause of [
    "a count-only read",
    "a refused read",
    "a tenant read saying viewer",
] as const)
    test(`the address in a dropped-choice line is never shown once ${cause} has removed the editor`, async ({
        page,
    }) => {
        let role: "admin" | "viewer" = "admin";
        let counting = false;
        const { persons, failNext } = await reminderApi(page, {
            recipients: [],
            members: [ADMIN, MEMBER, THIRD],
            includeMembers: true,
            hidden: false,
            viewer: (method) => counting && method === "GET",
        });
        await asRole(page, () => role);
        await openReminders(page);
        await radio(page, THIRD, "Bcc").check();
        persons[2]!.active = false;
        await refetch(page);
        await expect(line(page, DROPPED("Bcc", THIRD))).toBeVisible();
        await page.evaluate((needle) => {
            const alone: string[] = [];
            new MutationObserver(() => {
                if (
                    !document.querySelector('input[name="recipients"]') &&
                    (document.body.textContent ?? "").includes(needle)
                )
                    alone.push(needle);
            }).observe(document.body, {
                subtree: true,
                childList: true,
                characterData: true,
            });
            (window as unknown as { alone: string[] }).alone = alone;
        }, THIRD);
        if (cause === "a count-only read") counting = true;
        if (cause === "a refused read")
            failNext("GET", "before", {
                status: 403,
                code: "workspace_admin_required",
            });
        if (cause === "a tenant read saying viewer") role = "viewer";
        await tenantsAgain(page);
        await expect(line(page, DROPPED("Bcc", THIRD))).toHaveCount(0);
        expect(
            await page.evaluate(
                () => (window as unknown as { alone: string[] }).alone,
            ),
        ).toEqual([]);
    });

test("a member's choice whose address another save gives to a typed row is dropped and named, and the typed row's stored role applies", async ({
    page,
}) => {
    await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        includeMembers: true,
        hidden: false,
    });
    await openReminders(page);
    await radio(page, MEMBER, "Bcc").check();
    await saveElsewhere(page, {
        ...SAVED,
        recipients: [OUTSIDE, MEMBER],
        address_roles: [{ address: MEMBER, role: "cc", memberships: [2] }],
    });
    await refetch(page);
    await expect(line(page, DROPPED("Bcc", MEMBER))).toBeVisible();
    const memberRow = page.getByRole("listitem").filter({ hasText: MEMBER });
    await expect(memberRow).toContainText("Set under Other addresses");
    await expect(memberRow.getByRole("radio")).toHaveCount(0);
    await expect(radio(page, MEMBER, "Cc")).toBeChecked();
    const { body } = await saveVisible(page);
    expect(body).not.toHaveProperty("member_roles");
    expect(body).not.toHaveProperty("address_roles");
    await expect(listed(savedView(page))).toHaveText([
        "To",
        ADMIN,
        "Cc",
        MEMBER,
    ]);
});

test("a member beside a typed row of their address removed in the form has no role control, and their dropped choice does not come back", async ({
    page,
}) => {
    await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        includeMembers: true,
        hidden: false,
    });
    await openReminders(page);
    await radio(page, MEMBER, "Bcc").check();
    await saveElsewhere(page, {
        ...SAVED,
        recipients: [OUTSIDE, MEMBER],
        address_roles: [{ address: MEMBER, role: "cc", memberships: [2] }],
    });
    await refetch(page);
    await expect(address(page, 2)).toHaveValue(MEMBER);
    await page
        .getByRole("button", { name: "Remove email address 2", exact: true })
        .click();
    const memberRow = page.getByRole("listitem").filter({ hasText: MEMBER });
    await expect(memberRow.getByRole("radio")).toHaveCount(0);
    await expect(memberRow).toHaveText(`${MEMBER}Member`);
    await expect(group(page, MEMBER)).toHaveCount(0);
    await expect(line(page, DROPPED("Bcc", MEMBER))).toBeVisible();
    const { body } = await saveVisible(page);
    expect(body.recipients).toEqual([OUTSIDE]);
    expect(body).not.toHaveProperty("member_roles");
});

test("a typed choice whose row is removed and typed again applies again without a notice", async ({
    page,
}) => {
    await reminderApi(page, {
        recipients: [OUTSIDE, THIRD],
        members: TEAM,
        includeMembers: true,
        hidden: false,
    });
    await openReminders(page);
    await radio(page, OUTSIDE, "Cc").check();
    await page
        .getByRole("button", { name: "Remove email address 1", exact: true })
        .click();
    await expect(group(page, OUTSIDE)).toHaveCount(0);
    await page
        .getByRole("button", { name: "Add address", exact: true })
        .click();
    await address(page, 2).fill(OUTSIDE);
    await expect(radio(page, OUTSIDE, "Cc")).toBeChecked();
    await expect(page.getByText(/was removed:/)).toHaveCount(0);
    const { body } = await saveVisible(page);
    expect(body.recipients).toEqual([THIRD, OUTSIDE]);
    expect(body.address_roles).toEqual([
        { address: OUTSIDE, role: "cc", memberships: [] },
    ]);
});

for (const variant of ["save", "preview", "refusal"] as const)
    test(`a ${variant === "preview" ? "review" : "save"} answered ${variant === "refusal" ? "403" : "409"} without a body ${variant === "refusal" ? "clears the draft and reads the tenants" : "keeps the draft with its revision, so the next save meets the change made meanwhile"}, with a line that names no cause`, async ({
        page,
    }) => {
        const { failNext } = await reminderApi(page, {
            recipients: [OUTSIDE],
            members: TEAM,
            includeMembers: true,
            hidden: false,
        });
        const after = order(page);
        await openReminders(page);
        await time(page, 1).fill("09:00");
        if (variant !== "preview") await review(page);
        await saveElsewhere(page, { ...SAVED, times: ["10:00"] });
        failNext(variant === "preview" ? "POST" : "PUT", "before", {
            status: variant === "refusal" ? 403 : 409,
        });
        const answered = nextRequest(
            page,
            variant === "preview" ? isPreview : isWrite,
        );
        const reading = nextRequest(page, isRead);
        const [tenants] = await Promise.all([
            variant === "refusal" ? nextRequest(page, isTenants) : undefined,
            (variant === "preview"
                ? saveButton(page)
                : confirmButton(page)
            ).click(),
        ]);
        const request = await answered;
        expect((await request.response())!.status()).toBe(
            variant === "refusal" ? 403 : 409,
        );
        await expect(dialog(page)).toHaveCount(0);
        await expect(
            line(page, variant === "refusal" ? REFUSED : KEPT(REFUSED)),
        ).toBeFocused();
        const read = await reading;
        expect(after(request, isRead)[0]).toBe(read);
        await read.response();
        await expect(saveButton(page)).toBeEnabled();
        if (tenants) {
            expect(after(request, isTenants)).toContain(tenants);
            await tenants.response();
            await expect(time(page, 1)).toHaveValue("10:00");
            return;
        }
        await expect(time(page, 1)).toHaveValue("09:00");
        const preview = nextRequest(page, isPreview);
        await saveButton(page).click();
        expect((await preview).postDataJSON()).toMatchObject({
            expected_revision: 0,
            times: ["09:00"],
        });
        await expect(line(page, CHANGED)).toBeFocused();
        await expect(dialog(page)).toHaveCount(0);
        await expect(time(page, 1)).toHaveValue("10:00");
    });

for (const code of ["csrf_failed", "workspace_admin_required"] as const)
    test(`a save refused 403 ${code} while still administrator clears the draft, reads again and keeps a line that stays true beside the editor until a new edit starts another draft`, async ({
        page,
    }) => {
        const { failNext } = await reminderApi(page, {
            recipients: [OUTSIDE],
            members: TEAM,
            includeMembers: true,
            hidden: true,
        });
        const after = order(page);
        await openReminders(page);
        await time(page, 1).fill("09:00");
        failNext("PUT", "before", { status: 403, code });
        const put = nextRequest(page, isWrite);
        const reading = nextRequest(page, isRead);
        const tenantsRead = nextRequest(page, isTenants);
        await saveButton(page).click();
        const write = await put;
        const refusal = (await write.response())!;
        expect(refusal.status()).toBe(403);
        expect(await refusal.json()).toEqual({
            code,
            message:
                code === "csrf_failed"
                    ? "This form is out of date. Copy what you typed, reload the page and try again."
                    : "Only the workspace administrator can do this.",
        });
        const shown = code === "csrf_failed" ? REFUSED : LOST;
        await expect(line(page, shown)).toBeFocused();
        const read = await reading;
        expect(after(write, isRead)[0]).toBe(read);
        const tenants = await tenantsRead;
        expect(after(write, isTenants)).toContain(tenants);
        await read.response();
        await tenants.response();
        await expect(saveButton(page)).toBeEnabled();
        await expect(time(page, 1)).toHaveValue("08:00");
        await expect(line(page, shown)).toBeVisible();
        await page
            .getByLabel("Email language", { exact: true })
            .selectOption("tr");
        await expect(page.getByText(shown)).toHaveCount(0);
        await expect(page.getByText("Your edits are kept")).toHaveCount(0);
    });

test("a save whose outcome is unknown and whose following read carries no addresses no longer says that the edits are kept", async ({
    page,
}) => {
    let revoked = false;
    const { failNext } = await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        includeMembers: true,
        hidden: false,
        viewer: (method) => revoked && method === "GET",
    });
    await openReminders(page);
    await radio(page, MEMBER, "To").check();
    await review(page);
    failNext("PUT", "after", "lost");
    revoked = true;
    const reading = nextRequest(page, isRead);
    await confirmButton(page).click();
    await (await reading).response();
    await expectEmailOff(page);
    await expect(line(page, UNKNOWN)).toBeFocused();
    await expect(line(page, KEPT(UNKNOWN))).toHaveCount(0);
});

test("a draft is saved against the read it was started on, so a save over a later change elsewhere is refused and the form shows what is stored", async ({
    page,
}) => {
    const { answerLater } = await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        includeMembers: true,
        hidden: true,
    });
    const HIDDEN = { ...SAVED, hide_recipients: true };
    const writes = sent(page, isWrite);
    await openReminders(page);
    const include = page.getByLabel("All members", {
        exact: true,
    });
    await include.uncheck();
    await include.check();
    await saveElsewhere(page, { ...HIDDEN, include_workspace_members: false });
    await refetch(page);
    await expect(
        line(savedView(page), "1 recipient (at most 5)"),
    ).toBeVisible();
    await expect(include).toBeChecked();
    const following = answerLater("GET");
    try {
        const put = nextRequest(page, isWrite);
        await saveButton(page).click();
        const refusal = (await (await put).response())!;
        expect([refusal.status(), (await refusal.json()).code]).toEqual([
            409,
            "reminder_schedule_changed",
        ]);
        expect(writes.at(-1)).toMatchObject({
            include_workspace_members: true,
            expected_revision: 0,
        });
        await expect(line(page, CHANGED)).toBeFocused();
        const answered = answerTo(page, await following.request);
        following.release();
        await answered;
    } finally {
        following.release();
    }
    await expect(include).not.toBeChecked();
    await include.check();
    await saveElsewhere(page, {
        ...HIDDEN,
        include_workspace_members: false,
        times: ["10:00"],
    });
    await refetch(page);
    await expect(time(page, 1)).toHaveValue("10:00");
    const put = nextRequest(page, isWrite);
    await saveButton(page).click();
    const again = await put;
    expect(again.postDataJSON()).toMatchObject({
        include_workspace_members: true,
        expected_revision: 1,
    });
    const refusal = (await again.response())!;
    expect([refusal.status(), (await refusal.json()).code]).toEqual([
        409,
        "reminder_schedule_changed",
    ]);
    await expect(line(page, CHANGED)).toBeFocused();
    await expect(include).not.toBeChecked();
});

test("an explicit Default kept over a newer stored choice is refused with the revision conflict", async ({
    page,
}) => {
    await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        includeMembers: true,
        hidden: false,
    });
    await openReminders(page);
    await radio(page, MEMBER, "Cc").check();
    await radio(page, MEMBER, "Default").check();
    await saveElsewhere(page, {
        ...SAVED,
        member_roles: [{ memberships: [2], address: MEMBER, role: "to" }],
    });
    await refetch(page);
    await expect(listed(savedView(page))).toHaveText(["To", ADMIN, MEMBER]);
    await expect(radio(page, MEMBER, "Default")).toBeChecked();
    const preview = nextRequest(page, isPreview);
    await saveButton(page).click();
    const request = await preview;
    expect(request.postDataJSON()).toMatchObject({
        expected_revision: 0,
        member_roles: [{ memberships: [2], address: MEMBER, role: null }],
    });
    const refusal = (await request.response())!;
    expect([refusal.status(), (await refusal.json()).code]).toEqual([
        409,
        "reminder_schedule_changed",
    ]);
    await expect(line(page, CHANGED)).toBeFocused();
    await expect(dialog(page)).toHaveCount(0);
});

test("a newer administrator read with another placement during a held save, then a failed read and Try again, ends on the stored placement", async ({
    page,
}) => {
    const { persons, answerLater, failNext } = await reminderApi(page, {
        recipients: [OUTSIDE],
        members: [
            ADMIN,
            MEMBER,
            { membership: 3, primary: OUTSIDE, verified: [] },
        ],
        includeMembers: true,
        hidden: false,
    });
    const STORED = ["To", ADMIN, "Cc", MEMBER, OUTSIDE];
    await openReminders(page);
    await review(page);
    const write = answerLater("PUT");
    try {
        await confirmButton(page).click();
        await write.committed;
        persons[2]!.verified = [OUTSIDE];
        await refetch(page);
        await expect(listed(savedView(page))).toHaveText(STORED);
        failNext("GET");
        const held = await write.request;
        const answered = answerTo(page, held);
        const reading = nextRequest(page, isRead);
        write.release();
        await answered;
        expect((await (await reading).response())!.status()).toBe(503);
        await expect(line(page, SAVED_LINE)).toBeFocused();
        await expect(panel(page).getByRole("alert")).toHaveText(
            `${UNAVAILABLE}Try again`,
        );
        await expect(retryButton(page)).toHaveCount(1);
        await expect(heading(page)).toHaveCount(0);
    } finally {
        write.release();
    }
    await retryButton(page).click();
    await expect(listed(savedView(page))).toHaveText(STORED);
    await expect(line(page, SAVED_LINE)).toBeVisible();
    await expect(retryButton(page)).toHaveCount(0);
});

test("focus on Forecast email history goes to the visible Forecast email tab when a loss discards the read", async ({
    page,
}) => {
    let revoked = false;
    await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        includeMembers: true,
        hidden: false,
        viewer: (method) => revoked && method === "GET",
    });
    await openReminders(page);
    const summary = page.locator("summary", {
        hasText: "Forecast email history",
    });
    await summary.focus();
    await expect(summary).toBeFocused();
    revoked = true;
    await refetch(page);
    await expectEmailOff(page);
    await expectVisibleFocusOnTab(page);
});

test("the review takes focus, states its rule, marks an address outside the workspace, confines the keyboard to its own controls, returns focus to Save on Escape and fits a narrow screen", async ({
    page,
}) => {
    const LONG =
        "a.very.long.recipient.address.outside.the.workspace@subdomain.example.test";
    await reminderApi(page, {
        recipients: [LONG],
        members: TEAM,
        includeMembers: true,
        hidden: false,
        typed: { [LONG]: "cc" },
    });
    await page.setViewportSize({ width: 320, height: 900 });
    await openReminders(page);
    await review(page);
    await expect(
        dialog(page).getByRole("heading", { name: TITLE }),
    ).toBeFocused();
    await expect(dialog(page)).toHaveAccessibleDescription(SENTENCE);
    await expect(listed(dialog(page))).toContainText([
        `${LONG}${OUTSIDE_MARK}`,
    ]);
    expect(await fits(page)).toBe(true);
    const box = await dialog(page).boundingBox();
    expect(box!.x).toBeGreaterThanOrEqual(0);
    expect(box!.x + box!.width).toBeLessThanOrEqual(320);
    const visited: string[] = [];
    for (let step = 0; step < 6; step++) {
        await page.keyboard.press("Tab");
        visited.push(
            await dialog(page).evaluate((element) => {
                const active = document.activeElement;
                if (!active || active === document.body) return "browser";
                return element.contains(active)
                    ? (active.textContent ?? "")
                    : `outside: ${active.outerHTML.slice(0, 60)}`;
            }),
        );
    }
    expect(visited).toEqual([
        "Save and show addresses",
        "Back to editing",
        "browser",
        "Save and show addresses",
        "Back to editing",
        "browser",
    ]);
    await page.setViewportSize({ width: 390, height: 900 });
    expect(await accessibilityViolations(page)).toEqual([]);
    await page.keyboard.press("Escape");
    await expect(dialog(page)).toHaveCount(0);
    await expect(saveButton(page)).toBeFocused();
});

test("a visible review in which every recipient is hidden says that no address will appear in To or Cc", async ({
    page,
}) => {
    await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        includeMembers: true,
        hidden: false,
    });
    await openReminders(page);
    for (const item of [ADMIN, MEMBER, OUTSIDE])
        await radio(page, item, "Bcc").check();
    await review(page);
    await expect(listed(dialog(page))).toHaveCount(0);
    await expect(line(dialog(page), NO_ADDRESS_SHOWN)).toBeVisible();
    await expect(line(dialog(page), "Bcc: 3 recipients")).toBeVisible();
    await cancelButton(page).click();
    await radio(page, ADMIN, "To").check();
    await review(page);
    await expect(line(dialog(page), NO_ADDRESS_SHOWN)).toHaveCount(0);
});

test("the review, the outside mark, a dropped choice, a review without To or Cc and every outcome read in Turkish", async ({
    page,
}) => {
    const { account, persons, failNext } = await reminderApi(page, {
        recipients: [OUTSIDE],
        members: [ADMIN, MEMBER, THIRD],
        includeMembers: true,
        hidden: false,
        typed: { [OUTSIDE]: "cc" },
    });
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
    const turkishRadio = (item: string, label: string) =>
        page
            .getByRole("group", {
                name: `${item} e-postayı nasıl alır`,
                exact: true,
            })
            .getByRole("radio", { name: label, exact: true });
    const saved = page
        .getByRole("heading", { name: "Kim neyi görür", exact: true })
        .locator("xpath=..");
    await expect(listed(saved)).toHaveText([
        "Kime",
        ADMIN,
        "Bilgi",
        MEMBER,
        THIRD,
        `${OUTSIDE}Üye adresi değil`,
    ]);
    await turkishRadio(THIRD, "Gizli").check();
    persons[2]!.active = false;
    await refetch(page);
    await expect(
        line(
            page,
            `${THIRD} için Gizli seçiminiz kaldırıldı, çünkü kayıtlı alıcılar veya çalışma alanı üyeleri değişti.`,
        ),
    ).toBeVisible();
    for (const item of [ADMIN, MEMBER, OUTSIDE])
        await turkishRadio(item, "Gizli").check();
    const save = page.getByRole("button", {
        name: "Kaydet",
        exact: true,
    });
    const turkishDialog = page.getByRole("dialog", {
        name: "Bu adresler her alıcıya gösterilsin mi?",
        exact: true,
    });
    await save.click();
    await expect(turkishDialog).toHaveAccessibleDescription(
        "Tahmin e-postasının her alıcısı aşağıdaki Kime ve Bilgi adreslerini görecek.",
    );
    await expect(
        line(
            turkishDialog,
            "Kime veya Bilgi satırında hiçbir adres görünmeyecek.",
        ),
    ).toBeVisible();
    await expect(line(turkishDialog, "Gizli: 3 alıcı")).toBeVisible();
    await turkishDialog
        .getByRole("button", { name: "Düzenlemeye dön", exact: true })
        .click();
    await turkishRadio(ADMIN, "Varsayılan").check();
    await save.click();
    await expect(listed(turkishDialog)).toHaveText(["Kime", ADMIN]);
    await saveElsewhere(page, { ...SAVED, times: ["10:00"] });
    await turkishDialog
        .getByRole("button", { name: "Kaydet ve adresleri göster" })
        .click();
    await expect(
        line(
            page,
            "Kaydedilemedi. Bu arada tahmin e-postası ayarları veya çalışma alanı üyeleri değişti.",
        ),
    ).toBeFocused();
    await expect(save).toBeEnabled();
    const confirmTurkish = async (outcome: string) => {
        await save.click();
        await turkishDialog
            .getByRole("button", { name: "Kaydet ve adresleri göster" })
            .click();
        await expect(line(page, outcome)).toBeFocused();
        await expect(save).toBeEnabled();
    };
    const refusedTurkish = "Kaydedilemedi.";
    failNext("PUT", "before", { status: 403, code: "csrf_failed" });
    await confirmTurkish(refusedTurkish);
    await turkishRadio(ADMIN, "Bilgi").check();
    await expect(page.getByText(refusedTurkish)).toHaveCount(0);
    failNext("PUT");
    await confirmTurkish(
        "Kaydedilip kaydedilmediği bilinmiyor. Düzenlemeleriniz duruyor.",
    );
    failNext("PUT", "before", {
        status: 403,
        code: "workspace_admin_required",
    });
    await confirmTurkish(
        "Kaydedilemedi. Artık çalışma alanı yöneticisi değilsiniz.",
    );
});

test("Use the defaults for everyone sends Default for every control shown, including a choice equal to the stored role", async ({
    page,
}) => {
    await reminderApi(page, {
        recipients: [OUTSIDE],
        members: [ADMIN, { membership: 2, primary: MEMBER, choice: "bcc" }],
        includeMembers: true,
        hidden: false,
    });
    await openReminders(page);
    await radio(page, ADMIN, "Cc").check();
    await radio(page, ADMIN, "Default").check();
    await radio(page, OUTSIDE, "To").check();
    await useDefaults(page).click();
    await expect(useDefaults(page)).toBeFocused();
    for (const item of [ADMIN, MEMBER, OUTSIDE])
        await expect(radio(page, item, "Default")).toBeChecked();
    const { body } = await saveVisible(page);
    expect(body.address_roles).toEqual([
        { address: OUTSIDE, role: null, memberships: [] },
    ]);
    expect(body.member_roles).toEqual([
        { memberships: [1], address: ADMIN, role: null },
        { memberships: [2], address: MEMBER, role: null },
    ]);
});

test("the mock answers each address field of the preview and the save with the status, code and field the server gives", async ({
    page,
}) => {
    const ACCEPTED = ["o.p_s+x-y@sub.example-1.com", "ops@xn--bcher-kva.de"];
    await reminderApi(page, {
        recipients: [OUTSIDE],
        members: [
            ADMIN,
            { membership: 2, primary: ACCEPTED[0]! },
            { membership: 3, primary: ACCEPTED[1]! },
        ],
        hidden: true,
    });
    await page.goto("/app/");
    const call = caller(page);
    const local65 = `${"o".repeat(65)}@example.com`;
    const long255 = `${"o".repeat(64)}@${"d".repeat(63)}.${"d".repeat(63)}.${"d".repeat(58)}.com`;
    expect(long255).toHaveLength(255);
    const childRefused = [
        ".ops@example.com",
        "ops.@example.com",
        "o..ps@example.com",
        "ops@-example.com",
        "ops@example.123",
        long255,
    ];
    const plainRefused = [
        "o!ps@example.com",
        '"ops"@example.com',
        "ops@bücher.de",
        local65,
    ];
    for (const item of ACCEPTED)
        expect([item, plain(item)]).toEqual([item, true]);
    for (const item of [...childRefused, ...plainRefused])
        expect([item, plain(item)]).toEqual([item, false]);
    const hidden = { ...SAVED, hide_recipients: true };
    const fields = {
        recipients: (item: string) => ({ recipients: [item] }),
        address_roles: (item: string, accepted: boolean) => ({
            recipients: [accepted ? item : OUTSIDE],
            address_roles: [
                {
                    address: item,
                    role: "cc",
                    memberships: accepted ? [ACCEPTED.indexOf(item) + 2] : [],
                },
            ],
        }),
        member_roles: (item: string, accepted: boolean) => ({
            member_roles: [
                {
                    memberships: [accepted ? ACCEPTED.indexOf(item) + 2 : 2],
                    address: item,
                    role: "cc",
                },
            ],
        }),
    };
    for (const path of ["preview/", ""]) {
        const method = path ? "POST" : "PUT";
        for (const [field, body] of Object.entries(fields)) {
            for (const item of ACCEPTED) {
                const revision = (await call("GET")).json.revision;
                const answer = await call(
                    method,
                    {
                        ...hidden,
                        ...body(item, true),
                        expected_revision: revision,
                    },
                    path,
                );
                expect([method, field, item, answer.status]).toEqual([
                    method,
                    field,
                    item,
                    200,
                ]);
            }
            const revision = (await call("GET")).json.revision;
            for (const item of [...childRefused, ...plainRefused]) {
                const answer = await call(
                    method,
                    {
                        ...hidden,
                        ...body(item, false),
                        expected_revision: revision,
                    },
                    path,
                );
                const expected =
                    field !== "recipients"
                        ? `${field}.0.address`
                        : childRefused.includes(item)
                          ? "recipients.0"
                          : "recipients";
                expect([
                    method,
                    item,
                    answer.status,
                    answer.json.code,
                    Object.keys(answer.json.fields ?? {}),
                ]).toEqual([method, item, 400, "invalid_request", [expected]]);
            }
        }
        const revision = (await call("GET")).json.revision;
        const twice = await call(
            method,
            {
                ...hidden,
                recipients: ["ops@example.com", "OPS@Example.COM"],
                expected_revision: revision,
            },
            path,
        );
        expect([twice.status, twice.json.code]).toEqual([
            400,
            "duplicate_recipients",
        ]);
        expect(Object.keys(twice.json.fields)).toEqual(["recipients"]);
        const times = await call(
            method,
            {
                ...hidden,
                times: Array.from(
                    { length: 11 },
                    (_, hour) => `${String(hour).padStart(2, "0")}:00`,
                ),
                expected_revision: revision,
            },
            path,
        );
        expect([times.status, times.json.code]).toEqual([
            400,
            "invalid_request",
        ]);
        expect(Object.keys(times.json.fields)).toEqual(["times"]);
    }
});

test("the mock refuses a preview and a save by a member who is not the administrator before it reads the body", async ({
    page,
}) => {
    await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        hidden: true,
        viewer: (method) => method !== "GET",
    });
    await page.goto("/app/");
    const call = caller(page);
    const before = (await call("GET")).json;
    for (const path of ["preview/", ""])
        for (const body of [
            { ...SAVED, hide_recipients: true },
            { ...SAVED, recipients: [".ops@example.com"] },
        ]) {
            const answer = await call(path ? "POST" : "PUT", body, path);
            expect([answer.status, answer.json]).toEqual([
                403,
                {
                    code: "workspace_admin_required",
                    message: "Only the workspace administrator can do this.",
                },
            ]);
        }
    expect((await call("GET")).json).toEqual(before);
});

test("a plant without a schedule opens unticked with Default for every row and the language of the request", async ({
    page,
}) => {
    await page.setExtraHTTPHeaders({ "Accept-Language": "tr" });
    await reminderApi(page, { unsaved: true, members: TEAM });
    await openReminders(page);
    await expect(hideBox(page)).not.toBeChecked();
    await expect(
        page.getByLabel("All members", { exact: true }),
    ).not.toBeChecked();
    await expect(address(page, 1)).toHaveValue("");
    await expect(
        page.getByLabel("Email language", { exact: true }),
    ).toHaveValue("tr");
    await page.getByLabel("All members", { exact: true }).check();
    for (const item of TEAM)
        await expect(radio(page, item, "Default")).toBeChecked();
    await expect(
        page.getByRole("listitem").filter({ hasText: ADMIN }),
    ).toContainText("Workspace administrator");
    await expect(
        line(savedView(page), "Nobody receives this email yet."),
    ).toBeVisible();
    await page
        .locator("summary", { hasText: "Forecast email history" })
        .click();
    await expect(
        page.getByText("No forecast emails yet.", { exact: true }),
    ).toBeVisible();
    await expect(page.getByText("Planned emails appear here.")).toHaveCount(0);
});

test("a member whose address is typed is chosen once on the typed row and its choice is sent in both lists", async ({
    page,
}) => {
    await reminderApi(page, {
        recipients: [MEMBER],
        members: [ADMIN, { membership: 2, primary: MEMBER, choice: "bcc" }],
        includeMembers: true,
        hidden: false,
    });
    await openReminders(page);
    const memberRow = page.getByRole("listitem").filter({ hasText: MEMBER });
    await expect(memberRow).toContainText("Set under Other addresses");
    await expect(memberRow.getByRole("radio")).toHaveCount(0);
    await expect(group(page, MEMBER)).toHaveCount(1);
    await expect(radio(page, MEMBER, "Bcc")).toBeChecked();
    await radio(page, MEMBER, "Cc").check();
    const { body } = await saveVisible(page);
    expect(body).toMatchObject({
        address_roles: [{ address: MEMBER, role: "cc", memberships: [2] }],
        member_roles: [{ memberships: [2], address: MEMBER, role: "cc" }],
    });
    await expect(radio(page, MEMBER, "Cc")).toBeChecked();
    await expect(listed(savedView(page))).toHaveText([
        "To",
        ADMIN,
        "Cc",
        MEMBER,
    ]);
    await radio(page, MEMBER, "Default").check();
    const cleared = await saveVisible(page);
    expect(cleared.body).toMatchObject({
        address_roles: [{ address: MEMBER, role: null, memberships: [2] }],
        member_roles: [{ memberships: [2], address: MEMBER, role: null }],
    });
});

test("a saved Cc with nobody in To shows the warning in the saved view and the review", async ({
    page,
}) => {
    await reminderApi(page, {
        recipients: [],
        members: TEAM,
        includeMembers: true,
        hidden: false,
    });
    await openReminders(page);
    await radio(page, ADMIN, "Cc").check();
    await radio(page, MEMBER, "Cc").check();
    await review(page);
    await expect(listed(dialog(page))).toHaveText(["Cc", ADMIN, MEMBER]);
    await expect(
        line(dialog(page), "Nobody is in To: the email's To line is empty."),
    ).toBeVisible();
    await confirmButton(page).click();
    await expect(saveButton(page)).toBeEnabled();
    await expect(
        line(savedView(page), "Nobody is in To: the email's To line is empty."),
    ).toBeVisible();
    await expect(radio(page, ADMIN, "Cc")).toBeChecked();
});

test("a hidden schedule shows the ordinary summary and keeps the stored choices", async ({
    page,
}) => {
    const { depart } = await reminderApi(page, {
        recipients: [],
        members: [
            ADMIN,
            { membership: 2, primary: MEMBER, choice: "bcc" },
            THIRD,
        ],
        includeMembers: true,
        hidden: false,
    });
    await openReminders(page);
    depart(3);
    await refetch(page);
    await expect(group(page, THIRD)).toHaveCount(0);
    await expect(hideBox(page)).not.toBeChecked();
    await hideBox(page).check();
    await saveButton(page).click();
    await expect(line(page, SAVED_LINE)).toBeFocused();
    await expect(line(savedView(page), HIDDEN_TODAY)).toBeVisible();
    await expect(line(savedView(page), DEPARTURE)).toHaveCount(0);
    await expect(hideBox(page)).toBeChecked();
    await expect(page.getByRole("radio")).toHaveCount(0);
    await hideBox(page).uncheck();
    await expect(radio(page, MEMBER, "Bcc")).toBeChecked();
    await expect(line(savedView(page), HIDDEN_TODAY)).toBeVisible();
    const { body } = await saveVisible(page);
    expect(body).toMatchObject({ hide_recipients: false });
    expect(body).not.toHaveProperty("member_roles");
    await expect(listed(savedView(page))).toHaveText(["To", ADMIN]);
});

test("the forecast email translations describe the saved visibility choice", () => {
    expect(english.Reminders).not.toHaveProperty("hiddenByDeparture");
    expect(turkish.Reminders).not.toHaveProperty("hiddenByDeparture");
});

for (const [hidden, reviewing] of [
    [false, false],
    [false, true],
    [true, false],
] as const)
    test(`a ${hidden ? "hidden" : "visible"} save refused because another tab removed a member${reviewing ? " during the review" : ""} replaces the draft with the stored list`, async ({
        page,
        context,
    }) => {
        const supplier = "supplier@example.test";
        const obsolete = "obsolete@example.test";
        const { depart } = await reminderApi(page, {
            recipients: [MEMBER, supplier, obsolete],
            members: TEAM,
            includeMembers: true,
            hidden,
        });
        const membersPage = await context.newPage();
        await mockApi(membersPage);
        await membersPage.route(
            "**/api/tenants/1/members/2/",
            async (route) => {
                expect(route.request().method()).toBe("DELETE");
                depart(2);
                await route.fulfill({ status: 204 });
            },
        );
        await membersPage.goto("/app/");
        await openReminders(page);
        await address(page, 2).fill("orders@example.test");
        if (reviewing) await review(page);
        const removed = await membersPage.evaluate(
            async () =>
                (await fetch("/api/tenants/1/members/2/", { method: "DELETE" }))
                    .status,
        );
        expect(removed).toBe(204);

        await (reviewing ? confirmButton(page) : saveButton(page)).click();
        await expect(line(page, CHANGED)).toBeFocused();
        await expect(typedFields(page)).toHaveCount(2);
        await expect(address(page, 1)).toHaveValue(supplier);
        await expect(address(page, 2)).toHaveValue(obsolete);
        let body: Record<string, unknown>;
        if (hidden) {
            const write = nextRequest(page, isWrite);
            await saveButton(page).click();
            body = (await write).postDataJSON();
            await expect(line(page, SAVED_LINE)).toBeFocused();
        } else {
            ({ body } = await saveVisible(page));
        }

        expect(body.recipients).toEqual([supplier, obsolete]);
        expect(body.hide_recipients).toBe(hidden);
        expect((await caller(page)("GET")).json.addresses.recipients).toEqual([
            supplier,
            obsolete,
        ]);
    });

for (const hidden of [false, true])
    for (const early of [true, false])
        test(`a ${hidden ? "hidden" : "visible"} retry after an unacknowledged save is refused, shows the stored list and saves it when the member leaves ${early ? "before" : "after"} the read that follows`, async ({
            page,
        }) => {
            const alice = "alice@example.test";
            const { answerLater, depart, failNext } = await reminderApi(page, {
                recipients: [OUTSIDE],
                members: [ADMIN, alice],
                includeMembers: true,
                hidden,
            });
            await openReminders(page);
            await address(page, 1).fill(alice);
            if (!hidden) await review(page);
            const write = answerLater("PUT");
            failNext("PUT", "after", "lost");
            try {
                await (hidden ? saveButton(page) : confirmButton(page)).click();
                const request = await write.request;
                if (early) depart(2);
                const refresh = nextRequest(page, isRead);
                const lost = page.waitForEvent(
                    "requestfailed",
                    (failed) => failed === request,
                );
                write.release();
                await lost;
                const response = await (await refresh).response();
                expect((await response!.json()).addresses.recipients).toEqual(
                    early ? [] : [alice],
                );
                await expect(line(page, KEPT(UNKNOWN))).toBeFocused();
                await expect(address(page, 1)).toHaveValue(alice);
            } finally {
                write.release();
            }

            if (!early) depart(2);
            const retry = nextRequest(page, hidden ? isWrite : isPreview);
            await saveButton(page).click();
            expect((await retry).postDataJSON()).toMatchObject({
                recipients: [alice],
                expected_revision: 0,
            });
            await expect(line(page, CHANGED)).toBeFocused();
            await expect(typedFields(page)).toHaveCount(1);
            await expect(address(page, 1)).toHaveValue("");
            expect(
                (await caller(page)("GET")).json.addresses.recipients,
            ).toEqual([]);
            await expect(saveButton(page)).toBeEnabled();
            let body: Record<string, unknown>;
            if (hidden) {
                const write = nextRequest(page, isWrite);
                await saveButton(page).click();
                body = (await write).postDataJSON();
                await expect(line(page, SAVED_LINE)).toBeFocused();
            } else {
                ({ body } = await saveVisible(page));
            }
            expect(body.recipients).toEqual([]);
            await expect(typedFields(page)).toHaveCount(1);
            await expect(address(page, 1)).toHaveValue("");
        });

for (const hidden of [true, false])
    for (const joins of [false, true])
        test(`a ${hidden ? "hidden" : "visible"} draft opened before a member ${joins ? "joined" : "left"} is refused, shows the stored list and saves after the reload`, async ({
            page,
        }) => {
            const alice = "alice@example.test";
            const { depart, persons } = await reminderApi(page, {
                recipients: [OUTSIDE],
                members: [ADMIN, alice],
                includeMembers: false,
                hidden,
            });
            const opened = page.waitForResponse(
                (response) => isPanelRead(response.request()) && response.ok(),
            );
            await openReminders(page);
            const token = (await (await opened).json()).member_set;
            expect(token).toMatch(DIGEST);
            await page
                .getByRole("button", { name: "Add address", exact: true })
                .click();
            await address(page, 2).fill(alice);
            if (joins) persons.push({ membership: 3, primary: JOINER });
            else depart(2);

            const refused = nextRequest(page, hidden ? isWrite : isPreview);
            await saveButton(page).click();
            expect((await refused).postDataJSON()).toMatchObject({
                recipients: [OUTSIDE, alice],
                expected_member_set: token,
            });
            await expect(line(page, CHANGED)).toBeFocused();
            await expect(typedFields(page)).toHaveCount(1);
            await expect(address(page, 1)).toHaveValue(OUTSIDE);
            expect(
                (await caller(page)("GET")).json.addresses.recipients,
            ).toEqual([OUTSIDE]);

            let body: Record<string, unknown>;
            if (hidden) {
                const write = nextRequest(page, isWrite);
                await saveButton(page).click();
                body = (await write).postDataJSON();
                await expect(line(page, SAVED_LINE)).toBeFocused();
            } else {
                ({ body } = await saveVisible(page));
            }
            expect(body.recipients).toEqual([OUTSIDE]);
            expect(body.expected_member_set).toMatch(DIGEST);
            expect(body.expected_member_set).not.toBe(token);
        });

test("the forecast email history shows its columns, the data time of a stale late email without an age or late mark and the roles recorded for sent and uncertain emails to the administrator", async ({
    page,
}) => {
    const whole = {
        recipients: TEAM,
        recipient_roles: [
            { address: ADMIN, role: "to" as const },
            { address: MEMBER, role: "cc" as const },
        ],
        recipient_count: 2,
    };
    await reminderApi(page, {
        recipients: [],
        members: TEAM,
        includeMembers: true,
        hidden: false,
        deliveries: [
            {
                status: "sent",
                ...whole,
                forecast_status: "saved_complete",
                forecast_complete: true,
                stale: true,
                late: true,
                collected_at: "2026-01-01T06:30:00Z",
                source_age_seconds: 5400,
            },
            {
                status: "uncertain",
                sent_at: null,
                last_error: "mail_outcome_uncertain",
                ...whole,
            },
            { status: "failed", sent_at: null, ...whole },
            {
                status: "sent",
                recipients: TEAM,
                recipient_roles: null,
                recipient_count: 2,
            },
        ],
    });
    await openReminders(page);
    await page
        .locator("summary", { hasText: "Forecast email history" })
        .click();
    const history = page.locator("details ul");
    const rows = history.locator("> li");
    await expect(rows).toHaveCount(4);
    for (let i = 0; i < 4; i++) {
        await rows.nth(i).locator("details > summary").click();
    }
    const recipients = rows.locator("details > div");
    await expect(recipients).toHaveText([
        `${ADMIN} To${MEMBER} Cc`,
        `${ADMIN} To${MEMBER} Cc`,
        `${ADMIN}${MEMBER}`,
        `${ADMIN}${MEMBER}`,
    ]);
    const late = rows.first();
    await expect(
        late.getByText("Newer forecast data was not available.", {
            exact: true,
        }),
    ).toBeVisible();
    await expect(history).not.toContainText("Late delivery");
    await expect(history).not.toContainText("1h 30m");
});

for (const hidden of [true, false]) {
    test(`a viewer reads the count but no address or role when hidden is ${hidden}`, async ({
        page,
    }) => {
        await reminderApi(page, {
            enabled: true,
            recipients: [],
            members: TEAM,
            includeMembers: true,
            hidden,
            viewer: () => true,
            deliveries: [
                {
                    recipients: TEAM,
                    recipient_roles: [
                        { address: ADMIN, role: "to" },
                        { address: MEMBER, role: "cc" },
                    ],
                    recipient_count: 2,
                },
            ],
        });
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({
                json: paged([
                    tenantRow({
                        id: 1,
                        name: "Sunfield Energy",
                        role: "viewer",
                    }),
                ]),
            }),
        );
        await openReminders(page);
        await expect(line(panel(page), "2 recipients")).toBeVisible();
        await expect(typedFields(page)).toHaveCount(0);
        await expect(page.getByRole("radio")).toHaveCount(0);
        await expect(heading(page)).toHaveCount(0);
        await page
            .locator("summary", { hasText: "Forecast email history" })
            .click();
        await page.locator("ul li details summary").first().click();
        await expect(
            page
                .locator("ul li details")
                .getByText("2 recipients", { exact: true }),
        ).toBeVisible();
        await expect(page.getByText(MEMBER)).toHaveCount(0);
        await expect(page.getByText("Cc", { exact: true })).toHaveCount(0);
    });
}

test("keyboard users reach each role group at its checked radio and change it with the arrows", async ({
    page,
}) => {
    await reminderApi(page, {
        recipients: [OUTSIDE],
        members: [ADMIN, { membership: 2, primary: MEMBER, choice: "cc" }],
        includeMembers: true,
        hidden: false,
    });
    await openReminders(page);
    await page.getByLabel("All members", { exact: true }).focus();
    await page.keyboard.press("Tab");
    await expect(radio(page, ADMIN, "Default")).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(radio(page, MEMBER, "Cc")).toBeFocused();
    await page.keyboard.press("ArrowRight");
    await expect(radio(page, MEMBER, "Bcc")).toBeFocused();
    await expect(radio(page, MEMBER, "Bcc")).toBeChecked();
    await page.keyboard.press("Tab");
    await expect(address(page, 1)).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(radio(page, OUTSIDE, "Default")).toBeFocused();
    await page.keyboard.press("ArrowLeft");
    await expect(radio(page, OUTSIDE, "Bcc")).toBeChecked();
    const { body } = await saveVisible(page);
    expect(body).toMatchObject({
        address_roles: [{ address: OUTSIDE, role: "bcc", memberships: [] }],
        member_roles: [{ memberships: [2], address: MEMBER, role: "bcc" }],
    });
});

test("the section has no horizontal scroll at 320px and no accessibility violation at 390px", async ({
    page,
}) => {
    const LONG = "a.very.long.recipient.address@subdomain.example.test";
    await reminderApi(page, {
        recipients: [OUTSIDE, LONG],
        members: TEAM,
        includeMembers: true,
        hidden: false,
        typed: { [LONG]: "cc" },
    });
    await page.setViewportSize({ width: 320, height: 900 });
    await openReminders(page);
    await expect(listed(savedView(page))).toContainText([
        `${LONG}${OUTSIDE_MARK}`,
    ]);
    expect(await fits(page)).toBe(true);
    const outside = await page
        .getByRole("region", { name: "Forecast email" })
        .locator("input:visible, button:visible, p:visible, dd:visible")
        .evaluateAll((controls) =>
            controls
                .filter((control) => {
                    const box = control.getBoundingClientRect();
                    return box.left < -1 || box.right > innerWidth + 1;
                })
                .map((control) => control.outerHTML.slice(0, 80)),
        );
    expect(outside).toEqual([]);
    const segment = await radio(page, ADMIN, "To")
        .locator("xpath=..")
        .boundingBox();
    expect(segment!.height).toBeGreaterThanOrEqual(44);
    await page.setViewportSize({ width: 390, height: 900 });
    expect(await accessibilityViolations(page)).toEqual([]);
});

test("the mock gives every preview a digest of 64 hexadecimal characters and no other answer one, binds a visible save to it, writes nothing for a preview or a refusal and ignores the digest of a hidden save", async ({
    page,
}) => {
    await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        includeMembers: true,
        hidden: true,
    });
    await page.goto("/app/");
    const call = caller(page);
    const before = (await call("GET")).json;
    const visible = { ...SAVED, hide_recipients: false };
    const preview = await call("POST", visible, "preview/");
    expect(preview.status).toBe(200);
    expect(preview.json.disclosure).toMatch(DIGEST);
    expect(before).not.toHaveProperty("disclosure");
    const hiddenPreview = await call(
        "POST",
        { ...SAVED, hide_recipients: true },
        "preview/",
    );
    expect(hiddenPreview.json.disclosure).toMatch(DIGEST);
    expect(hiddenPreview.json.disclosure).not.toBe(preview.json.disclosure);
    expect((await call("GET")).json).toEqual(before);
    for (const body of [visible, { ...visible, disclosure: OTHER_DIGEST }]) {
        const answer = await call("PUT", body);
        expect([answer.status, answer.json.code]).toEqual([
            409,
            "reminder_disclosure_changed",
        ]);
        expect((await call("GET")).json).toEqual(before);
    }
    const hidden = await call("PUT", {
        ...SAVED,
        hide_recipients: true,
        times: ["09:00"],
        disclosure: OTHER_DIGEST,
    });
    expect(hidden.status).toBe(200);
    expect(hidden.json).not.toHaveProperty("disclosure");
    expect(hidden.json.revision).toBe(1);
    const shown = await call("PUT", {
        ...visible,
        expected_revision: 1,
        disclosure: (
            await call("POST", { ...visible, expected_revision: 1 }, "preview/")
        ).json.disclosure,
    });
    expect(shown.status).toBe(200);
    expect(shown.json.hide_recipients).toBe(false);
});

test("the mock refuses before it changes anything, keeps the revision of an unchanged save and keeps recorded history", async ({
    page,
}) => {
    let viewing = false;
    await reminderApi(page, {
        recipients: [OUTSIDE],
        members: TEAM,
        includeMembers: true,
        hidden: true,
        viewer: () => viewing,
    });
    await page.goto("/app/");
    const call = caller(page);
    const before = (await call("GET")).json;
    const unchanged = { ...SAVED, hide_recipients: true };
    expect((await call("PUT", unchanged)).json.revision).toBe(0);
    for (const [refused, status, code, field] of [
        [
            {
                address_roles: [
                    {
                        address: "else@example.test",
                        role: "to",
                        memberships: [],
                    },
                ],
            },
            400,
            "invalid_request",
            "address_roles",
        ],
        [
            {
                member_roles: [
                    { memberships: [0], address: MEMBER, role: "to" },
                ],
            },
            400,
            "invalid_request",
            "member_roles.0.memberships.0",
        ],
        [
            {
                member_roles: [
                    { memberships: [3], address: MEMBER, role: "bcc" },
                ],
            },
            409,
            "reminder_schedule_changed",
            undefined,
        ],
        [
            { recipients: [OUTSIDE, "OUTSIDE@example.test"] },
            400,
            "duplicate_recipients",
            "recipients",
        ],
    ] as const) {
        const answer = await call("PUT", { ...unchanged, ...refused });
        expect([answer.status, answer.json.code]).toEqual([status, code]);
        expect(Object.keys(answer.json.fields ?? {})).toEqual(
            field ? [field] : [],
        );
    }
    viewing = true;
    const viewer = await call("PUT", {
        ...unchanged,
        include_workspace_members: false,
    });
    expect([viewer.status, viewer.json.code]).toEqual([
        403,
        "workspace_admin_required",
    ]);
    viewing = false;
    expect((await call("GET")).json).toEqual(before);
    const changed = await call("PUT", {
        ...unchanged,
        member_roles: [{ memberships: [2], address: MEMBER, role: "bcc" }],
    });
    expect(changed.json.revision).toBe(1);
    expect(changed.json.addresses.members[1].role).toBe("bcc");
    expect(changed.json.deliveries).toEqual(before.deliveries);
    const preview = await call(
        "POST",
        {
            ...unchanged,
            expected_revision: 1,
            include_workspace_members: false,
        },
        "preview/",
    );
    expect(preview.json.include_workspace_members).toBe(false);
    expect((await call("GET")).json).toEqual(changed.json);
});

test("the mock combines the choices of several members of one address and keeps the ties of a hidden typed row when its member moves", async ({
    page,
}) => {
    const ALICE = "alice@example.test";
    const MOVED = "alice.new@example.test";
    const SHARED = "Shared@example.test";
    const { persons } = await reminderApi(page, {
        recipients: [],
        members: [
            ADMIN,
            { membership: 2, primary: SHARED, choice: "to" },
            { membership: 3, primary: "shared@example.test", choice: "cc" },
            { membership: 4, primary: ALICE },
        ],
        includeMembers: true,
        hidden: false,
        limit: 10,
    });
    await page.goto("/app/");
    const call = caller(page);
    type Answer = {
        addresses: {
            members: {
                address: string;
                memberships: number[];
                role: string | null;
                placement: string;
            }[];
        };
    };
    const placed = (answer: Answer) =>
        answer.addresses.members.map((row) => [
            row.address,
            row.memberships,
            row.role,
            row.placement,
        ]);
    expect(placed((await call("GET")).json)).toEqual([
        [ADMIN, [1], null, "to"],
        [SHARED, [2, 3], "bcc", "bcc"],
        [ALICE, [4], null, "cc"],
    ]);
    const hidden = await call("PUT", {
        ...SAVED,
        hide_recipients: true,
        recipients: [ALICE],
        address_roles: [{ address: ALICE, role: "bcc", memberships: [4] }],
    });
    expect(hidden.status).toBe(200);
    persons[3]!.primary = MOVED;
    persons[3]!.verified = [MOVED];
    const preview = await call(
        "POST",
        {
            ...SAVED,
            recipients: [ALICE],
            expected_revision: hidden.json.revision,
        },
        "preview/",
    );
    expect(placed(preview.json)).toEqual([
        [ADMIN, [1], null, "to"],
        [SHARED, [2, 3], "bcc", "bcc"],
        [MOVED, [4], null, "bcc"],
    ]);
});

for (const schedule of ["hidden", "visible", "unsaved"] as const)
    for (const typed of [false, true]) {
        const name =
            schedule === "unsaved"
                ? `a member's departure without a saved schedule changes only the member list (${typed ? "typed" : "member only"})`
                : `a member's departure keeps a ${schedule} schedule's mode and changes its revision only for deleted addresses (${typed ? "typed" : "member only"})`;
        test(name, async ({ page }) => {
            const alias = "alias@example.test";
            const { depart, persons } = await reminderApi(page, {
                recipients: typed ? [OUTSIDE, MEMBER, alias] : [OUTSIDE],
                members: TEAM,
                hidden: schedule === "hidden",
                unsaved: schedule === "unsaved",
            });
            await page.goto("/app/");
            const call = caller(page);
            persons[1]!.verified = [MEMBER, alias];
            const before = (await call("GET")).json;
            depart(2);
            const after = (await call("GET")).json;

            if (schedule === "unsaved") {
                expect(after.member_set).toMatch(DIGEST);
                expect(after.member_set).not.toBe(before.member_set);
                expect(after).toEqual({
                    ...before,
                    member_set: after.member_set,
                    workspace_member_count: 1,
                    addresses: {
                        ...before.addresses,
                        workspace_recipients: [ADMIN],
                        members: [before.addresses.members[0]],
                    },
                });
                return;
            }
            expect(before.addresses.recipients).toEqual(
                typed ? [OUTSIDE, MEMBER, alias] : [OUTSIDE],
            );
            expect(after.addresses.recipients).toEqual([OUTSIDE]);
            expect(after.revision).toBe(typed ? 1 : 0);
            expect(after.hide_recipients).toBe(schedule === "hidden");
        });
    }

test("the mock refuses each malformed request with the status, code and member the server names", async ({
    page,
}) => {
    await reminderApi(page, {
        recipients: [OUTSIDE, "two@example.test", "three@example.test"],
        members: TEAM,
        hidden: true,
        limit: 1,
    });
    await page.goto("/app/");
    const call = caller(page);
    const hidden = { ...SAVED, hide_recipients: true };
    const withoutRecipients = Object.fromEntries(
        Object.entries(hidden).filter(([name]) => name !== "recipients"),
    );
    for (const [body, status, code, field] of [
        [{ ...hidden, times: ["25:00"] }, 400, "invalid_request", "times.0"],
        [withoutRecipients, 400, "invalid_request", "recipients"],
        [{ ...hidden, language: "de" }, 400, "invalid_request", "language"],
        [{ ...hidden, disclosure: 1 }, 400, "invalid_request", "disclosure"],
        [
            {
                ...hidden,
                enabled: true,
                expected_revision: 5,
                recipients: [OUTSIDE, "a@example.test", "b@example.test"],
            },
            409,
            "reminder_schedule_changed",
            undefined,
        ],
        [
            {
                ...hidden,
                enabled: true,
                recipients: [OUTSIDE, "a@example.test", "b@example.test"],
                member_roles: [
                    { memberships: [3], address: MEMBER, role: "bcc" },
                ],
            },
            409,
            "reminder_schedule_changed",
            undefined,
        ],
    ] as const) {
        const answer = await call("PUT", body);
        expect([answer.status, answer.json.code]).toEqual([status, code]);
        expect(Object.keys(answer.json.fields ?? {})).toEqual(
            field ? [field] : [],
        );
    }
    const repeated = await call("PUT", {
        ...hidden,
        include_workspace_members: false,
        recipients: [OUTSIDE, "two@example.test", "three@example.test"],
        member_roles: [{ memberships: [2, 2], address: MEMBER, role: "bcc" }],
    });
    expect(repeated.status).toBe(200);
    expect(repeated.json.addresses.members[1].role).toBe("bcc");
});

for (const language of ["tr", "en"] as const) {
    test(`recipient role control wraps into two rows of two without clipping at 390 px in ${language}`, async ({
        page,
    }) => {
        const tr = language === "tr";
        await page.setViewportSize({ width: 390, height: 844 });
        await reminderApi(page, {
            hidden: false,
            includeMembers: true,
            recipients: [OUTSIDE],
            members: TEAM,
        });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: {
                    ...sessionIdentity({ user, tag: "tag-a" }),
                    language,
                },
            }),
        );
        await page.goto("/app/w/1/plants/11/settings/?view=reminders");
        const roleGroup = page.getByRole("group", {
            name: tr
                ? `${ADMIN} e-postayı nasıl alır`
                : `How ${ADMIN} receives the email`,
            exact: true,
        });
        await expect(roleGroup).toBeVisible();
        const labels = roleGroup.locator("label");
        await expect(labels).toHaveCount(4);
        const boxes = await labels.evaluateAll((items) =>
            items.map((el) => {
                const rect = el.getBoundingClientRect();
                return {
                    top: Math.round(rect.top),
                    left: Math.round(rect.left),
                    right: Math.round(rect.right),
                    clipped: el.scrollWidth > el.clientWidth,
                };
            }),
        );
        // Two rows of two: items 0 & 1 share top row; items 2 & 3 share second row; none clipped.
        expect(boxes[0]!.top).toBe(boxes[1]!.top);
        expect(boxes[2]!.top).toBe(boxes[3]!.top);
        expect(boxes[2]!.top).toBeGreaterThan(boxes[0]!.top);
        expect(boxes.every((box) => !box.clipped)).toBe(true);
        await page.setViewportSize({ width: 1280, height: 844 });
        const overflowing = await labels.evaluateAll(
            (items) =>
                items.filter((item) => {
                    const segment = item.getBoundingClientRect();
                    const content = document.createRange();
                    content.selectNodeContents(item);
                    const text = content.getBoundingClientRect();
                    return (
                        text.left < segment.left || text.right > segment.right
                    );
                }).length,
        );
        expect(overflowing).toBe(0);
        await page.setViewportSize({ width: 390, height: 844 });
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(390);
        expect(await accessibilityViolations(page)).toEqual([]);
    });
}

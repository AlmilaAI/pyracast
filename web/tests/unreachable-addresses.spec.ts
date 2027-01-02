import type { components } from "../src/lib/schema";
import { errorBody } from "./support/errors";
import { expect, test, type Page } from "./support/test";
import {
    answer,
    mockApi,
    openReminders,
    paged,
    reminderApi,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";

type Card = components["schemas"]["UnreachableCardOutput"];

const LEFT = "left@firm.example";
const ADVISER = "adviser@adviser.example";
const MEMBER: Card = {
    id: 7,
    kind: "member",
    address: LEFT,
    came_back: [LEFT],
    state: "told",
    returned_on: "2026-11-10",
    user_id: 12,
    changed_to: "",
    mailed: true,
    only_reader_of: [],
};
const TYPED: Card = {
    ...MEMBER,
    id: 8,
    kind: "typed",
    address: ADVISER,
    came_back: [ADVISER],
    user_id: null,
};
const DOMAIN: Card = {
    ...TYPED,
    id: 9,
    kind: "domain",
    address: "firm.example",
    came_back: [LEFT, "planner@firm.example"],
    state: "domain",
};

async function workspace(page: Page, cards: Card[], language = "en") {
    const account = await mockApi(page);
    const shown = { cards, decisions: [] as [number, string][] };
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language },
        }),
    );
    await page.route("**/api/tenants/1/members/", (route) =>
        route.fulfill({
            json: answer("WorkspaceMembersOutput", {
                members: [
                    { id: 1, email: "owner@firm.example", role: "admin" },
                    { id: 12, email: LEFT, role: "viewer" },
                ],
                plants_at_recipient_limit: 0,
            }),
        }),
    );
    await page.route("**/api/tenants/1/invitations/", (route) =>
        route.fulfill({
            json: answer("WorkspaceInvitationsOutput", { invitations: [] }),
        }),
    );
    await page.route("**/api/tenants/1/unreachable-addresses/", (route) =>
        route.fulfill({
            json: answer("UnreachableAddressesOutput", {
                addresses: shown.cards,
            }),
        }),
    );
    await page.route("**/api/tenants/1/unreachable-addresses/*/", (route) => {
        const id = Number(
            new URL(route.request().url()).pathname.split("/")[5],
        );
        const { decision } = route.request().postDataJSON() as {
            decision: string;
        };
        shown.decisions.push([id, decision]);
        shown.cards = shown.cards.flatMap((card) =>
            card.id !== id
                ? [card]
                : card.kind === "member" && decision === "unlist"
                  ? [{ ...card, mailed: false }]
                  : [],
        );
        return route.fulfill({ status: 204 });
    });
    return shown;
}

const card = (page: Page, name: string) =>
    page.getByRole("region", { name, exact: true });
const announced = (page: Page) => page.locator("[data-live-region]");

test("the overview leads an administrator to the address no email reaches", async ({
    page,
}) => {
    await workspace(page, [MEMBER]);
    await page.goto("/app/");
    const line = page.getByText(`No email reaches ${LEFT}.`);
    await expect(line).toBeVisible();
    await line.getByRole("link", { name: "Decide under Members" }).click();
    await expect(card(page, `No email reaches ${LEFT}`)).toContainText(
        "On 10 November the receiving server reported that this address does not exist.",
    );
});

test("several addresses share one line on the overview", async ({ page }) => {
    await workspace(page, [MEMBER, TYPED]);
    await page.goto("/app/");
    await expect(page.getByText("No email reaches 2 addresses.")).toBeVisible();
});

test("a member who left is removed through the question of the members list", async ({
    page,
}) => {
    const shown = await workspace(page, [MEMBER]);
    let removed = 0;
    await page.route("**/api/tenants/1/members/12/", (route) => {
        expect(route.request().method()).toBe("DELETE");
        removed++;
        shown.cards = [];
        return route.fulfill({ status: 204 });
    });
    await page.goto("/app/w/1/members/");
    const found = card(page, `No email reaches ${LEFT}`);
    await expect(found).toContainText(
        "This person can still open your workspace.",
    );
    const leave = found.getByRole("button", { name: "Remove from workspace" });
    await leave.click();
    const question = card(page, "Remove from workspace");
    await question.getByRole("button", { name: "Cancel" }).click();
    await expect(question).toHaveCount(0);
    expect(removed).toBe(0);
    await leave.click();
    await question
        .getByRole("button", { name: "Remove from workspace" })
        .click();
    await expect(
        page.getByText(`${LEFT} was removed from this workspace.`),
    ).toBeVisible();
    await expect(found).toHaveCount(0);
    expect(removed).toBe(1);
});

test("a member off the list keeps the card until somebody says that they still work", async ({
    page,
}) => {
    const shown = await workspace(page, [{ ...MEMBER, state: "paused" }]);
    await page.goto("/app/w/1/members/");
    const found = card(page, `No email reaches ${LEFT}`);
    const paused = found.getByText("We have paused sending to this address.");
    await expect(paused).toBeVisible();
    await expect(found).toContainText("Access to the workspace stays.");
    await found
        .getByRole("button", { name: "Only take off the email list" })
        .click();
    await expect(announced(page)).toHaveText(
        `${LEFT} was taken off the forecast list.`,
    );
    await expect(paused).toHaveCount(0);
    await expect(
        found.getByRole("button", { name: "Only take off the email list" }),
    ).toHaveCount(0);
    await found.getByRole("button", { name: "Still works here" }).click();
    await expect(found).toHaveCount(0);
    expect(shown.decisions).toEqual([
        [7, "unlist"],
        [7, "works"],
    ]);
});

test("a typed address leaves the list or is tried again", async ({ page }) => {
    const shown = await workspace(page, [
        TYPED,
        { ...TYPED, id: 10, address: "old@old.example", state: "refused" },
    ]);
    await page.goto("/app/w/1/members/");
    const refused = card(page, "No email reaches old@old.example");
    await expect(refused).toContainText(
        "ask your IT team to allow info@pyracast.app",
    );
    await refused.getByRole("button", { name: "Try again" }).click();
    await expect(announced(page)).toHaveText(
        "We keep sending to old@old.example.",
    );
    await expect(refused).toHaveCount(0);
    const found = card(page, `No email reaches ${ADVISER}`);
    await expect(
        found.getByRole("button", { name: "Remove from workspace" }),
    ).toHaveCount(0);
    await found.getByRole("button", { name: "Take off the list" }).click();
    await expect(found).toHaveCount(0);
    expect(shown.decisions).toEqual([
        [10, "works"],
        [8, "unlist"],
    ]);
});

test("the only recipient of a plant is not taken off its list", async ({
    page,
}) => {
    await workspace(page, [
        { ...TYPED, state: "paused", only_reader_of: ["East array"] },
    ]);
    const message =
        "Add another recipient first: nobody else receives the forecast of East array.";
    await page.route("**/api/tenants/1/unreachable-addresses/8/", (route) =>
        route.fulfill({
            status: 400,
            json: errorBody("recipient_required", message),
        }),
    );
    await page.goto("/app/w/1/members/");
    const found = card(page, `No email reaches ${ADVISER}`);
    await expect(found).toContainText(
        "The forecast of East array reaches nobody at the moment.",
    );
    await expect(found).not.toContainText("We have paused");
    await found.getByRole("button", { name: "Take off the list" }).click();
    await expect(found.getByRole("alert")).toContainText(message);
});

test("a silent domain is a matter for the IT team and nobody is removed", async ({
    page,
}) => {
    // Even where the newest address of the domain is a member's.
    const shown = await workspace(page, [{ ...DOMAIN, user_id: 12 }]);
    await page.goto("/app/w/1/members/");
    const found = card(page, "No email reaches any address of firm.example");
    await expect(found).toContainText("Ask your IT team.");
    await expect(found.getByRole("button")).toHaveCount(1);
    await found.getByRole("button", { name: "It is solved" }).click();
    await expect(found).toHaveCount(0);
    expect(shown.decisions).toEqual([[9, "works"]]);
});

test("the card follows a member to the new address", async ({ page }) => {
    await workspace(page, [{ ...MEMBER, changed_to: "new@firm.example" }]);
    await page.goto("/app/w/1/members/");
    await expect(card(page, `No email reaches ${LEFT}`)).toContainText(
        "This person changed their address to new@firm.example.",
    );
});

test("a viewer neither sees the line nor asks for it", async ({ page }) => {
    await workspace(page, [MEMBER]);
    let asked = 0;
    await page.route("**/api/tenants/1/unreachable-addresses/", (route) => {
        asked++;
        return route.fallback();
    });
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Sunfield Energy", role: "viewer" }),
            ]),
        }),
    );
    await page.goto("/app/");
    await expect(
        page.getByRole("link", { name: /East array|Antalya solar park/ }),
    ).toBeVisible();
    await expect(page.getByText(/No email reaches/)).toHaveCount(0);
    expect(asked).toBe(0);
});

test("the mail settings mark the address and the history names it", async ({
    page,
}) => {
    await reminderApi(page, {
        enabled: true,
        recipients: [ADVISER],
        members: [LEFT],
        includeMembers: true,
        deliveries: [
            {
                recipients: [ADVISER, LEFT],
                recipient_roles: [
                    { address: ADVISER, role: "bcc" },
                    { address: LEFT, role: "bcc" },
                ],
                recipient_count: 2,
                returned: [
                    { address: ADVISER, kind: "full" },
                    { address: LEFT, kind: "gone" },
                ],
            },
        ],
    });
    await page.route("**/api/tenants/1/unreachable-addresses/", (route) =>
        route.fulfill({
            json: answer("UnreachableAddressesOutput", { addresses: [MEMBER] }),
        }),
    );
    await openReminders(page);
    const marks = page.getByRole("link", { name: "No email arrives" });
    await expect(marks).toHaveCount(1);
    await expect(
        page.getByRole("listitem").filter({ has: marks }),
    ).toContainText(LEFT);
    await page.getByText("Forecast email history", { exact: true }).click();
    const sent = page.getByText("did not reach 2 addresses");
    await expect(sent).toBeVisible();
    await sent.click();
    await expect(
        page.getByText(`${ADVISER}: the mailbox is full or slow`),
    ).toBeVisible();
    await expect(page.getByText(`${LEFT}: no such mailbox`)).toBeVisible();
});

for (const [language, width, title] of [
    ["tr", 390, `${LEFT} adresine e-posta ulaşmıyor`],
    ["tr", 1280, `${LEFT} adresine e-posta ulaşmıyor`],
    ["en", 390, `No email reaches ${LEFT}`],
    ["en", 1280, `No email reaches ${LEFT}`],
] as const)
    test(`the cards fit ${width} px in ${language}`, async ({
        page,
    }, testInfo) => {
        await page.setViewportSize({ width, height: 900 });
        await workspace(
            page,
            [{ ...MEMBER, state: "paused" }, TYPED, DOMAIN],
            language,
        );
        for (const [name, path] of [
            ["overview", "/app/"],
            ["members", "/app/w/1/members/"],
        ] as const) {
            await page.goto(path);
            await expect(
                name === "members"
                    ? card(page, title)
                    : page.getByRole("link", {
                          name: /Decide under Members|Üyeler sayfasında karar verin/,
                      }),
            ).toBeVisible();
            if (name === "members" && language === "tr") {
                const found = card(page, title);
                await expect(found).toContainText(
                    "Karşı sunucu 10 Kasım'da bu adresin bulunmadığını bildirdi.",
                );
                const words = await found
                    .getByRole("heading")
                    .locator("span")
                    .evaluate((word) => word.getClientRects().length);
                expect(words).toBe(1);
            }
            expect(
                await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth <=
                        window.innerWidth,
                ),
            ).toBe(true);
            await page.screenshot({
                path: testInfo.outputPath(`${name}-${language}-${width}.png`),
                fullPage: true,
            });
        }
    });

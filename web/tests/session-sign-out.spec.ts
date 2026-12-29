import type { Route } from "@playwright/test";
import { expect, test, type Page } from "./support/test";
import { errorBody } from "./support/errors";
import {
    accountWith,
    adminUser,
    answer,
    firstAccount,
    mockApi,
    type AccountState,
} from "./support/workspace";
import {
    announceResentInvitation,
    changedNotice,
    expiredNotice,
    focusWindow,
    isMarked,
    liveRegion,
    markDocument,
    pendingInvitation,
    resentNotice,
    restoreFromCache,
    secondAccount,
    serveSession,
    sessionAnswer,
} from "./support/session";

function plants(page: Page) {
    return page.getByRole("heading", { name: "Plants", exact: true });
}

function welcome(page: Page) {
    return page.getByRole("heading", { name: "Welcome back" });
}

function signingOut(page: Page) {
    return page.getByRole("heading", { name: "Signing out" });
}

type SignOutServer = { deletes: (string | undefined)[]; failing: boolean };

async function signOutServer(page: Page, account: AccountState) {
    const server: SignOutServer = { deletes: [], failing: true };
    await page.route("**/api/auth/browser/v1/auth/session", (route) => {
        if (route.request().method() !== "DELETE") return route.fallback();
        server.deletes.push(route.request().headers()["x-session-tag"]);
        if (server.failing)
            return route.fulfill({
                status: 503,
                json: errorBody("busy", "Sign-out is unavailable."),
            });
        account.current = null;
        return route.fulfill({
            status: 401,
            json: { status: 401, meta: { is_authenticated: false } },
        });
    });
    return server;
}

test("a sign-out whose request fails stays signing out across history until Retry ends the shown session", async ({
    page,
}) => {
    const account = await mockApi(page);
    await serveSession(page, account);
    const server = await signOutServer(page, account);
    await page.goto("/app/w/1/");
    await expect(plants(page)).toBeVisible();
    await page.getByRole("button", { name: "Account", exact: true }).click();
    await expect(
        page.getByRole("heading", { name: "Account", exact: true }),
    ).toBeVisible();
    await markDocument(page);
    await page.getByRole("button", { name: "Sign out", exact: true }).click();
    await expect(signingOut(page)).toBeVisible();
    await expect(page.getByText("Sign-out is unavailable.")).toBeVisible();
    await page.goBack();
    await expect(page).toHaveURL("/app/w/1/");
    await expect(signingOut(page)).toBeVisible();
    await expect(plants(page)).toHaveCount(0);
    await page.goForward();
    await expect(page).toHaveURL("/app/account/");
    await expect(signingOut(page)).toBeVisible();
    await expect(
        page.getByRole("heading", { name: "Account", exact: true }),
    ).toHaveCount(0);
    server.failing = false;
    await page.getByRole("button", { name: "Try again" }).click();
    await expect(welcome(page)).toBeVisible();
    expect(await isMarked(page)).toBe(false);
    expect(server.deletes).toEqual(["tag-a", "tag-a"]);
});

test("a sign-out answered with a 401 that does not say the browser is signed out stays signing out until Retry", async ({
    page,
}) => {
    const account = await mockApi(page);
    await serveSession(page, account);
    const server = await signOutServer(page, account);
    await page.route("**/api/auth/browser/v1/auth/session", (route) => {
        if (route.request().method() !== "DELETE" || !server.failing)
            return route.fallback();
        server.deletes.push(route.request().headers()["x-session-tag"]);
        return route.fulfill({ status: 401, json: { detail: "Unauthorized" } });
    });
    await page.goto("/app/w/1/");
    await expect(plants(page)).toBeVisible();
    await markDocument(page);
    await page.getByRole("button", { name: "Sign out", exact: true }).click();
    await expect(signingOut(page)).toBeVisible();
    await expect(page.getByRole("button", { name: "Try again" })).toBeVisible();
    expect(await isMarked(page)).toBe(true);
    expect(server.deletes).toEqual(["tag-a"]);
    server.failing = false;
    await page.getByRole("button", { name: "Try again" }).click();
    await expect(welcome(page)).toBeVisible();
    expect(await isMarked(page)).toBe(false);
    expect(server.deletes).toEqual(["tag-a", "tag-a"]);
});

test("a sign-out answered 200 with a signed-out body stays signing out until Retry", async ({
    page,
}) => {
    const account = await mockApi(page);
    await serveSession(page, account);
    const server = await signOutServer(page, account);
    await page.route("**/api/auth/browser/v1/auth/session", (route) => {
        if (route.request().method() !== "DELETE" || !server.failing)
            return route.fallback();
        server.deletes.push(route.request().headers()["x-session-tag"]);
        return route.fulfill({
            status: 200,
            json: { status: 401, meta: { is_authenticated: false } },
        });
    });
    await page.goto("/app/w/1/");
    await expect(plants(page)).toBeVisible();
    await markDocument(page);
    await page.getByRole("button", { name: "Sign out", exact: true }).click();
    await expect(signingOut(page)).toBeVisible();
    await expect(
        page.getByText("Something went wrong. Try again."),
    ).toBeVisible();
    await expect(page.getByRole("button", { name: "Try again" })).toBeVisible();
    expect(await isMarked(page)).toBe(true);
    expect(server.deletes).toEqual(["tag-a"]);
    server.failing = false;
    await page.getByRole("button", { name: "Try again" }).click();
    await expect(welcome(page)).toBeVisible();
    expect(await isMarked(page)).toBe(false);
    expect(server.deletes).toEqual(["tag-a", "tag-a"]);
});

function unopened(page: Page) {
    return page.getByRole("heading", { name: "Pyracast could not be opened" });
}

test("a confirmed sign-out ends the document even when every request after it fails", async ({
    page,
}) => {
    const account = await mockApi(page);
    await serveSession(page, account);
    const server = await signOutServer(page, account);
    server.failing = false;
    const afterSignOut: string[] = [];
    const failAfterSignOut = (route: Route) => {
        if (account.current) return route.fallback();
        const request = route.request();
        afterSignOut.push(
            `${request.method()} ${new URL(request.url()).pathname} ${request.headers()["x-session-tag"] ?? "untagged"}`,
        );
        return route.fulfill({
            status: 503,
            json: errorBody("busy", "The session could not be read."),
        });
    };
    await page.route("**/api/**", failAfterSignOut);
    await page.goto("/app/w/1/");
    await expect(plants(page)).toBeVisible();
    await markDocument(page);
    await page.getByRole("button", { name: "Sign out", exact: true }).click();
    await expect(unopened(page)).toBeVisible();
    await expect(
        page.getByText("The session could not be read."),
    ).toBeVisible();
    expect(await isMarked(page)).toBe(false);
    await expect(plants(page)).toHaveCount(0);
    await expect(signingOut(page)).toHaveCount(0);
    await expect(page.getByText(firstAccount.user.email)).toHaveCount(0);
    expect(server.deletes).toEqual(["tag-a"]);
    expect(afterSignOut.length).toBeGreaterThan(0);
    expect(new Set(afterSignOut)).toEqual(
        new Set([
            "GET /api/session/ untagged",
            "GET /api/auth/browser/v1/config untagged",
        ]),
    );
    await page.unroute("**/api/**", failAfterSignOut);
    await page.getByRole("button", { name: "Try again" }).click();
    await expect(welcome(page)).toBeVisible();
    await expect(page.getByText(expiredNotice)).toHaveCount(0);
    expect(server.deletes).toEqual(["tag-a"]);
});

async function invitedTab(page: Page) {
    const account = await mockApi(page);
    await serveSession(page, account);
    await openWithInvitation(page);
    return account;
}

async function openWithInvitation(page: Page) {
    await page.goto("/app/invitation/#token=invite-secret");
    await expect(
        page.getByRole("heading", { name: "Invitation", exact: true }),
    ).toBeVisible();
    await page.goto("/app/w/1/");
    await expect(plants(page)).toBeVisible();
    expect(await pendingInvitation(page)).toBe("invite-secret");
}

for (const platform of [false, true]) {
    test(`a ${platform ? "platform" : "customer"} account sees its available invitation actions`, async ({
        page,
    }) => {
        const account = await mockApi(page, {
            account: {
                current: platform ? accountWith(adminUser) : firstAccount,
            },
        });
        await serveSession(page, account);
        await page.goto("/app/invitation/#token=invite-secret");
        await expect(
            page.getByText("You are invited to join Sunfield Energy.", {
                exact: true,
            }),
        ).toBeVisible();
        const accept = page.getByRole("button", {
            name: "Accept invitation",
            exact: true,
        });
        await expect(accept).toHaveCount(platform ? 0 : 1);
        await expect(
            page.getByRole("status").filter({
                hasText:
                    /^Platform administrator accounts cannot join a workspace\.$/,
            }),
        ).toHaveCount(platform ? 1 : 0);
        await expect(
            page.getByRole("button", {
                name: "Use another account",
                exact: true,
            }),
        ).toBeVisible();
        const cancel = page.getByRole("button", {
            name: "Cancel",
            exact: true,
        });
        await expect(cancel).toBeVisible();
        if (platform) {
            await page.route("**/admin/", (route) =>
                route.fulfill({
                    contentType: "text/html",
                    body: "<h1>Administration</h1>",
                }),
            );
            expect(await pendingInvitation(page)).toBe("invite-secret");
            await cancel.click();
            await expect(page).toHaveURL("/admin/");
            await expect(
                page.getByRole("heading", { name: "Administration" }),
            ).toBeVisible();
            expect(await pendingInvitation(page)).toBeNull();
        }
    });
}

async function signInLandsOnWorkspaces(page: Page) {
    await page.goto("/app/");
    await page
        .getByLabel("Email", { exact: true })
        .fill(firstAccount.user.email);
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await page.locator("form").getByRole("button", { name: "Sign in" }).click();
    await expect(plants(page)).toBeVisible();
    await expect(page).toHaveURL("/app/w/1/");
}

test("a sign-out here takes the tab's pending invitation with it", async ({
    page,
}) => {
    await invitedTab(page);
    await page.getByRole("button", { name: "Sign out", exact: true }).click();
    await expect(welcome(page)).toBeVisible();
    expect(await pendingInvitation(page)).toBeNull();
    await signInLandsOnWorkspaces(page);
});

test("a sign-out in another window takes this tab's pending invitation with it", async ({
    page,
    context,
}) => {
    const account: AccountState = { current: firstAccount };
    const other = await context.newPage();
    for (const tab of [page, other]) {
        await mockApi(tab, { account });
        await serveSession(tab, account);
    }
    await openWithInvitation(page);
    await other.goto("/app/w/1/");
    await other.getByRole("button", { name: "Sign out", exact: true }).click();
    await expect(welcome(other)).toBeVisible();
    await expect(welcome(page)).toBeVisible();
    expect(await pendingInvitation(page)).toBeNull();
    await signInLandsOnWorkspaces(page);
});

test("an expired session takes the tab's pending invitation with it", async ({
    page,
}) => {
    const account = await invitedTab(page);
    account.current = null;
    await focusWindow(page);
    await expect(page.getByText(expiredNotice)).toBeVisible();
    expect(await pendingInvitation(page)).toBeNull();
    await signInLandsOnWorkspaces(page);
});

test("using another account signs out as a state of the document and ends on the invitation", async ({
    page,
}) => {
    const account = await mockApi(page);
    await serveSession(page, account);
    const server = await signOutServer(page, account);
    await page.goto("/app/invitation/#token=invite-secret");
    await expect(
        page.getByRole("heading", { name: "Invitation", exact: true }),
    ).toBeVisible();
    await markDocument(page);
    await page
        .getByRole("button", { name: "Use another account", exact: true })
        .click();
    await expect(signingOut(page)).toBeVisible();
    await expect(page.getByText("Sign-out is unavailable.")).toBeVisible();
    server.failing = false;
    await page.getByRole("button", { name: "Try again" }).click();
    await expect(
        page.getByRole("region", { name: "Invitation" }),
    ).toContainText("You are invited to join Sunfield Energy.");
    await expect(
        page.locator("form").getByRole("button", { name: "Sign in" }),
    ).toBeVisible();
    await expect(page).toHaveURL("/app/invitation/");
    expect(await isMarked(page)).toBe(false);
    expect(await pendingInvitation(page)).toBe("invite-secret");
    await expect(page.getByText(expiredNotice)).toHaveCount(0);
    expect(server.deletes).toEqual(["tag-a", "tag-a"]);
});

test("leaving a pending sign-in stage keeps the pending invitation", async ({
    page,
}) => {
    await mockApi(page, { anonymous: true });
    await page.addInitScript(() =>
        localStorage.setItem("pyracast.pendingAuth", String(Date.now())),
    );
    await page.route("**/api/auth/browser/v1/auth/session", (route) =>
        route.request().method() === "GET"
            ? route.fulfill({
                  status: 401,
                  json: {
                      status: 401,
                      data: {
                          flows: [{ id: "mfa_authenticate", is_pending: true }],
                      },
                      meta: { is_authenticated: false },
                  },
              })
            : route.fallback(),
    );
    await page.goto("/app/invitation/#token=invite-secret");
    await expect(
        page.getByRole("heading", {
            name: "Two-step verification",
            exact: true,
        }),
    ).toBeVisible();
    await markDocument(page);
    await page
        .getByRole("button", { name: "Use a different account", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "Sign in", exact: true }),
    ).toBeVisible();
    await expect(
        page.getByRole("region", { name: "Invitation" }),
    ).toContainText("You are invited to join Sunfield Energy.");
    expect(await pendingInvitation(page)).toBe("invite-secret");
    expect(await isMarked(page)).toBe(true);
});

test("a sign-in with a pending invitation lands on the invitation", async ({
    page,
}) => {
    await serveSession(page, await mockApi(page, { anonymous: true }));
    await page.goto("/app/invitation/#token=invite-secret");
    await page
        .getByLabel("Email", { exact: true })
        .fill(firstAccount.user.email);
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await page.locator("form").getByRole("button", { name: "Sign in" }).click();
    await expect(
        page.getByRole("button", { name: "Accept invitation", exact: true }),
    ).toBeVisible();
    await expect(page).toHaveURL("/app/invitation/");
});

test("a sign-out whose next document reads the session only at Retry takes the tab's pending invitation with it", async ({
    page,
}) => {
    let readFails = false;
    const account = await mockApi(page);
    await page.route("**/api/session/", (route) =>
        readFails
            ? route.fulfill({
                  status: 503,
                  json: errorBody("busy", "The session could not be read."),
              })
            : route.fulfill({ json: sessionAnswer(account.current, null) }),
    );
    const server = await signOutServer(page, account);
    server.failing = false;
    await openWithInvitation(page);
    readFails = true;
    await page.getByRole("button", { name: "Sign out", exact: true }).click();
    await expect(unopened(page)).toBeVisible();
    await expect(
        page.getByText("The session could not be read."),
    ).toBeVisible();
    readFails = false;
    await page.getByRole("button", { name: "Try again" }).click();
    await expect(welcome(page)).toBeVisible();
    await expect(page.getByText(expiredNotice)).toHaveCount(0);
    expect(await pendingInvitation(page)).toBeNull();
    await signInLandsOnWorkspaces(page);
});

test("a tab restored after another user signed in drops its pending invitation and tells once that the session changed", async ({
    page,
}) => {
    const account = await invitedTab(page);
    await markDocument(page);
    account.current = secondAccount;
    await restoreFromCache(page);
    await expect(page.getByText(changedNotice)).toBeVisible();
    expect(await isMarked(page)).toBe(false);
    expect(await pendingInvitation(page)).toBeNull();
    await page.reload();
    await expect(plants(page)).toBeVisible();
    await expect(page.getByText(changedNotice)).toHaveCount(0);
});

test("the app opened without its trailing slash by another user drops the tab's pending invitation", async ({
    page,
}) => {
    const account = await invitedTab(page);
    account.current = secondAccount;
    await page.goto("/app");
    await expect(plants(page)).toBeVisible();
    await expect(page).toHaveURL("/app/w/1/");
    expect(await pendingInvitation(page)).toBeNull();
});

test("accepting an invitation and using another account exclude each other", async ({
    page,
}) => {
    const account = await mockApi(page);
    await serveSession(page, account);
    const server = await signOutServer(page, account);
    let reach!: () => void;
    const reached = new Promise<void>((resolve) => (reach = resolve));
    let release!: () => void;
    const released = new Promise<void>((resolve) => (release = resolve));
    await page.route("**/api/invitations/accept/", async (route) => {
        reach();
        await released;
        await route.fulfill({
            status: 503,
            json: errorBody("busy", "Accepting is unavailable."),
        });
    });
    await page.goto("/app/invitation/#token=invite-secret");
    await page
        .getByRole("button", { name: "Accept invitation", exact: true })
        .click();
    await reached;
    await expect(
        page.getByRole("button", { name: "Use another account", exact: true }),
    ).toBeDisabled();
    release();
    await expect(page.getByText("Accepting is unavailable.")).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Use another account", exact: true }),
    ).toBeEnabled();
    expect(server.deletes).toEqual([]);
});

test("signing out removes what the screens last announced", async ({
    page,
}) => {
    const account = await mockApi(page);
    await serveSession(page, account);
    await signOutServer(page, account);
    await page.goto("/app/w/1/");
    await announceResentInvitation(page);
    await page.getByRole("button", { name: "Sign out", exact: true }).click();
    await expect(signingOut(page)).toBeVisible();
    await expect(liveRegion(page)).toHaveCount(0);
    await expect(page.getByText(resentNotice)).toHaveCount(0);
});

test("an acceptance answered after signing out began navigates nowhere", async ({
    page,
}) => {
    const account = await mockApi(page);
    await serveSession(page, account);
    const server = await signOutServer(page, account);
    let release!: () => void;
    const released = new Promise<void>((resolve) => (release = resolve));
    let respond!: () => void;
    const answered = new Promise<void>((resolve) => (respond = resolve));
    await page.route("**/api/invitations/accept/", async (route) => {
        await released;
        await route.fulfill({
            json: answer("InvitationAcceptanceOutput", {
                tenant_id: 1,
                role: "viewer",
            }),
        });
        respond();
    });
    await page.goto("/app/invitation/#token=invite-secret");
    await markDocument(page);
    await page
        .getByRole("button", { name: "Accept invitation", exact: true })
        .click();
    await page.evaluate(() =>
        (
            window as unknown as {
                next: { router: { push(href: string): void } };
            }
        ).next.router.push("/app/account/"),
    );
    await page.getByRole("button", { name: "Sign out", exact: true }).click();
    await expect(signingOut(page)).toBeVisible();
    release();
    await answered;
    const retried = page.waitForResponse(
        (response) =>
            response.url().endsWith("/auth/session") &&
            response.request().method() === "DELETE",
    );
    await page.getByRole("button", { name: "Try again" }).click();
    await retried;
    await expect(page.getByText("Sign-out is unavailable.")).toBeVisible();
    expect(new URL(page.url()).pathname).toBe("/app/account/");
    expect(await pendingInvitation(page)).toBe("invite-secret");
    expect(await isMarked(page)).toBe(true);
    expect(server.deletes).toEqual(["tag-a", "tag-a"]);
});

for (const first of ["Accept invitation", "Use another account"] as const) {
    test(`pressing ${first} and the other in one task starts only the first`, async ({
        page,
    }) => {
        const account = await mockApi(page);
        await serveSession(page, account);
        const server = await signOutServer(page, account);
        const accepts: string[] = [];
        await page.route("**/api/invitations/accept/", (route) => {
            accepts.push(route.request().method());
            return route.fulfill({
                status: 503,
                json: errorBody("busy", "Accepting is unavailable."),
            });
        });
        await page.goto("/app/invitation/#token=invite-secret");
        await expect(
            page.getByRole("button", {
                name: "Use another account",
                exact: true,
            }),
        ).toBeEnabled();
        await page.evaluate((first) => {
            const button = (name: string) =>
                [...document.querySelectorAll("button")].find(
                    (element) => element.textContent === name,
                )!;
            const second =
                first === "Accept invitation"
                    ? "Use another account"
                    : "Accept invitation";
            button(first).click();
            button(second).click();
        }, first);
        if (first === "Accept invitation") {
            await expect(
                page.getByText("Accepting is unavailable."),
            ).toBeVisible();
            await expect(signingOut(page)).toHaveCount(0);
            expect(accepts).toEqual(["POST"]);
            expect(server.deletes).toEqual([]);
        } else {
            await expect(
                page.getByText("Sign-out is unavailable."),
            ).toBeVisible();
            expect(accepts).toEqual([]);
            expect(server.deletes).toEqual(["tag-a"]);
        }
    });
}

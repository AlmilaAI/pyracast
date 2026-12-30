import { test, expect, type Page } from "./support/test";
import {
    accountWith,
    answer,
    firstAccount,
    invitationPreview,
    mockApi,
    paged,
    sessionIdentity,
    tenantRow,
    type AccountState,
} from "./support/workspace";
import { errorBody } from "./support/errors";
import type { components } from "../src/lib/schema";
import enWorkspace from "../messages/en/workspace.json";
import trWorkspace from "../messages/tr/workspace.json";

type Invitation = components["schemas"]["InvitationOutput"];

test("an invitee sees the workspace and inviter before signing in and then accepts", async ({
    page,
}) => {
    await mockApi(page, { anonymous: true });
    page.on("request", (request) => {
        expect(request.url()).not.toContain("invite-secret");
    });
    const previewed: string[] = [];
    await page.route("**/api/invitations/preview/", (route) => {
        previewed.push(JSON.stringify(route.request().postDataJSON()));
        return route.fulfill({ json: invitationPreview });
    });
    let accepted = 0;
    await page.route("**/api/invitations/accept/", (route) => {
        expect(route.request().postDataJSON()).toEqual({
            token: "invite-secret",
        });
        expect(route.request().headers()["x-csrftoken"]).toBe("signed-token");
        accepted++;
        return route.fulfill({
            json: answer("InvitationAcceptanceOutput", {
                tenant_id: 1,
                role: "viewer",
            }),
        });
    });
    await page.goto("/app/invitation/#token=invite-secret");
    await expect(page).toHaveURL("/app/invitation/");
    const invitation = page.getByRole("region", { name: "Invitation" });
    await expect(invitation).toContainText(
        "You are invited to join Sunfield Energy.",
    );
    await expect(invitation).not.toContainText("Role:");
    await expect(invitation).toContainText("Invited by: owner@example.test");
    await expect(invitation).toContainText(
        "Sign in or create an account with solar@example.test to accept it.",
    );
    await expect(
        page.getByRole("heading", { name: "Sign in", exact: true }),
    ).toBeVisible();
    await expect(page.getByText("Not now", { exact: true })).toBeVisible();
    await page.getByLabel("Email", { exact: true }).fill("solar@example.test");
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await page.locator("form").getByRole("button", { name: "Sign in" }).click();
    await expect(
        page.getByRole("heading", { name: "Invitation", exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText("You are invited to join Sunfield Energy."),
    ).toBeVisible();
    await expect(
        page.getByText("Signed in as solar@example.test"),
    ).toBeVisible();
    await page.getByRole("button", { name: "Accept invitation" }).click();
    await expect(page).toHaveURL("/app/w/1/");
    expect(accepted).toBe(1);
    expect(new Set(previewed)).toEqual(
        new Set([JSON.stringify({ token: "invite-secret" })]),
    );
    expect(
        await page.evaluate(() =>
            sessionStorage.getItem("pyracast.workspaceInvitation"),
        ),
    ).toBeNull();
});

const authApi = "**/api/auth/browser/v1";
const password = "Test-only-cobalt-79!";

async function signInWithPassword(page: Page) {
    await page.getByLabel("Email", { exact: true }).fill("solar@example.test");
    await page.getByLabel("Password", { exact: true }).fill(password);
    await page
        .locator("form")
        .getByRole("button", { name: "Sign in", exact: true })
        .click();
}

async function signInWithGoogle(page: Page, account: AccountState) {
    await page.route(`${authApi}/auth/provider/redirect`, (route) =>
        route.fulfill({
            status: 302,
            headers: { location: "/app/?social_callback=1" },
        }),
    );
    await page.route(`${authApi}/auth/provider/complete`, (route) => {
        account.current = firstAccount;
        return route.fulfill({
            json: { status: 200, meta: { is_authenticated: true } },
        });
    });
    await page.getByRole("button", { name: "Sign in with Google" }).click();
}

async function signUp(page: Page, account: AccountState) {
    await page.route(`${authApi}/auth/signup`, (route) => {
        expect(route.request().postDataJSON()).toMatchObject({
            invitation_token: "invite-secret",
        });
        return route.fulfill({
            status: 401,
            json: {
                status: 401,
                data: { flows: [{ id: "verify_email", is_pending: true }] },
                meta: { is_authenticated: false },
            },
        });
    });
    await page.route(`${authApi}/auth/email/verify`, (route) => {
        account.current = firstAccount;
        return route.fulfill({
            json: { status: 200, meta: { is_authenticated: true } },
        });
    });
    await page.setViewportSize({ width: 390, height: 844 });
    await page.getByRole("button", { name: "Create account" }).click();
    const form = page.locator("form");
    await expect(form.getByText(/By creating an account/)).toBeVisible();
    await expect(
        form.getByRole("link", { name: "Privacy notice" }),
    ).toBeVisible();
    await page.getByLabel("Email", { exact: true }).fill("solar@example.test");
    await page.getByLabel("Password", { exact: true }).fill(password);
    await page
        .locator("form")
        .getByRole("button", { name: "Create account" })
        .click();
    await page.getByLabel("Email code").fill("123456");
    await page.getByRole("button", { name: "Verify email" }).click();
}

for (const [way, enter] of [
    ["by a signed-in person", undefined],
    ["after a password sign-in", signInWithPassword],
    ["after a Google sign-in", signInWithGoogle],
    ["after a sign-up", signUp],
] as const)
    test(`an invitation accepted ${way} opens the workspace just joined, not the one used before`, async ({
        page,
    }) => {
        const account = await mockApi(page, { anonymous: !!enter });
        await page.addInitScript(() =>
            window.localStorage.setItem("pyracast.workspace", "1"),
        );
        await page.route(`${authApi}/config`, (route) =>
            route.fulfill({
                json: {
                    status: 200,
                    data: { socialaccount: { providers: [{ id: "google" }] } },
                },
            }),
        );
        const rows = [
            tenantRow({ id: 1, name: "Sunfield Energy", role: "admin" }),
        ];
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({ json: paged(rows) }),
        );
        await page.route("**/api/invitations/accept/", (route) => {
            rows.push(
                tenantRow({ id: 2, name: "Second Solar", role: "viewer" }),
            );
            return route.fulfill({
                json: answer("InvitationAcceptanceOutput", {
                    tenant_id: 2,
                    role: "viewer",
                }),
            });
        });
        await page.goto("/app/invitation/#token=invite-secret");
        await enter?.(page, account);
        await page.getByRole("button", { name: "Accept invitation" }).click();
        await expect(
            page.getByRole("heading", { name: "Plants", exact: true }),
        ).toBeVisible();
        await expect(page).toHaveURL("/app/w/2/");
    });

for (const anonymous of [true, false])
    test(`an unusable invitation link is explained ${anonymous ? "before sign-in" : "to a signed-in account"} and can be dismissed`, async ({
        page,
    }) => {
        await mockApi(page, { anonymous });
        let acceptances = 0;
        await page.route("**/api/invitations/preview/", (route) =>
            route.fulfill({
                status: 400,
                json: errorBody(
                    "invitation_unavailable",
                    "This invitation is no longer valid. Ask the workspace administrator for a new one.",
                ),
            }),
        );
        await page.route("**/api/invitations/accept/", (route) => {
            acceptances++;
            return route.fallback();
        });
        await page.goto("/app/invitation/#token=closed-secret");
        await expect(
            page.getByText(
                "This invitation link can no longer be used. Ask the workspace administrator to send it again.",
            ),
        ).toBeVisible();
        await expect(
            page.getByRole("button", { name: "Accept invitation" }),
        ).toHaveCount(0);
        if (anonymous) {
            await page
                .getByRole("button", {
                    name: "Not now",
                    exact: true,
                })
                .click();
            await expect(page).toHaveURL("/app/w/");
        } else {
            await page
                .getByRole("button", { name: "Cancel", exact: true })
                .click();
            await expect(page).toHaveURL("/app/w/1/");
        }
        expect(acceptances).toBe(0);
        expect(
            await page.evaluate(() =>
                sessionStorage.getItem("pyracast.workspaceInvitation"),
            ),
        ).toBeNull();
    });

test("a preview that cannot be loaded still lets the invitee accept", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/api/invitations/preview/", (route) =>
        route.fulfill({
            status: 503,
            headers: { "Retry-After": "1" },
            json: errorBody(
                "busy",
                "This could not be saved right now. Try again in a moment.",
                { retry_after: 1 },
            ),
        }),
    );
    await page.route("**/api/invitations/accept/", (route) =>
        route.fulfill({
            json: answer("InvitationAcceptanceOutput", {
                tenant_id: 1,
                role: "viewer",
            }),
        }),
    );
    await page.goto("/app/invitation/#token=invite-secret");
    await expect(
        page.getByText(
            "This could not be saved right now. Try again in a moment.",
        ),
    ).toBeVisible();
    await page.getByRole("button", { name: "Accept invitation" }).click();
    await expect(page).toHaveURL("/app/w/1/");
});

for (const anonymous of [true, false])
    for (const link of ["/app/invitation/#token=", "/app/invitation/"])
        test(`an invitation page ${link.endsWith("=") ? "with an empty token" : "without a token"} says the link cannot be used ${anonymous ? "before sign-in" : "to a signed-in account"}`, async ({
            page,
        }) => {
            await mockApi(page, { anonymous });
            const previews: unknown[] = [];
            await page.route("**/api/invitations/preview/", (route) => {
                previews.push(route.request().postDataJSON());
                return route.fallback();
            });
            await page.goto(link);
            await expect(
                page.getByText(
                    "This invitation link can no longer be used. Ask the workspace administrator to send it again.",
                ),
            ).toBeVisible();
            await expect(
                page.getByRole("button", { name: "Accept invitation" }),
            ).toHaveCount(0);
            await expect(page).toHaveURL("/app/invitation/");
            expect(previews).toEqual([]);
        });

test("each invitation row button is named by its visible label first in both languages", () => {
    for (const { WorkspaceMembers: labels } of [enWorkspace, trWorkspace]) {
        expect(labels.resendNamed).toBe(`${labels.resend}: {email}`);
        expect(labels.cancelNamed).toBe(`${labels.cancel}: {email}`);
    }
});

for (const first of ["resend", "cancel"] as const)
    test(`while ${first === "resend" ? "an invitation is sent again" : "an invitation is cancelled"} no other invitation action can start`, async ({
        page,
    }) => {
        await mockApi(page);
        const invitation = (id: number): Invitation => ({
            id,
            email: "late@example.test",
            role: "viewer",
            state: "pending",
            created_at: "2026-11-20T09:00:00Z",
            expires_at: "2026-11-27T09:00:00Z",
            delivery_status: "sent",
        });
        let rows = [invitation(3)];
        const writes: string[] = [];
        let release = () => {};
        const held = new Promise<void>((resolve) => {
            release = resolve;
        });
        await page.route("**/api/tenants/1/members/", (route) =>
            route.fulfill({
                json: answer("WorkspaceMembersOutput", {
                    members: [
                        { id: 1, email: "owner@example.test", role: "admin" },
                    ],
                    plants_at_recipient_limit: 0,
                }),
            }),
        );
        await page.route("**/api/tenants/1/invitations/", (route) =>
            route.fulfill({
                json: answer("WorkspaceInvitationsOutput", {
                    invitations: rows,
                }),
            }),
        );
        await page.route(
            "**/api/tenants/1/invitations/3/resend/",
            async (route) => {
                writes.push("resend");
                await held;
                rows = [invitation(4)];
                await route.fulfill({ status: 201, json: rows[0] });
            },
        );
        await page.route("**/api/tenants/1/invitations/3/", async (route) => {
            expect(route.request().method()).toBe("DELETE");
            writes.push("cancel");
            await held;
            rows = [];
            await route.fulfill({ status: 204 });
        });
        await page.goto("/app/");
        await page
            .getByRole("button", { name: "Members", exact: true })
            .click();
        const resend = page.getByRole("button", {
            name: "Send again: late@example.test",
            exact: true,
        });
        const cancel = page.getByRole("button", {
            name: "Withdraw invitation: late@example.test",
            exact: true,
        });
        const [started, other] =
            first === "resend" ? [resend, cancel] : [cancel, resend];
        await started.click();
        await expect.poll(() => writes).toEqual([first]);
        await expect(other).toBeDisabled();
        await other.click({ force: true });
        release();
        const region = page.locator("[data-live-region]");
        if (first === "resend") {
            await expect(region).toHaveText(
                "A new invitation is being sent to late@example.test.",
            );
            const row = page.locator(".workspace-member", {
                hasText: "late@example.test",
            });
            await expect(row).toContainText("Valid until");
            await expect(row.locator(".tag")).toHaveCount(0);
            await expect(cancel).toBeEnabled();
            expect(rows.map((row) => [row.id, row.state])).toEqual([
                [4, "pending"],
            ]);
        } else {
            await expect(region).toHaveText("Invitation withdrawn.");
            await expect(
                page.getByRole("heading", { name: "Invitations", exact: true }),
            ).toHaveCount(0);
            expect(rows).toEqual([]);
        }
        expect(writes).toEqual([first]);
    });

for (const [language, rolePrefix, roleText, inviterPrefix, inviterLabel] of [
    [
        "en",
        "Role:",
        "Role: Workspace administrator",
        "Invited by:",
        "Invited by: owner@example.test",
    ],
    [
        "tr",
        "Rol:",
        "Rol: \u00c7al\u0131\u015fma alan\u0131 y\u00f6neticisi",
        "Davet eden:",
        "Davet eden: owner@example.test",
    ],
] as const)
    test(`invitation preview shows role only for workspace administrator invitations (${language})`, async ({
        page,
    }) => {
        await mockApi(page, { anonymous: true });
        let preview = {
            ...invitationPreview,
            role: "admin" as "admin" | "viewer",
            inviter: "owner@example.test" as string | null,
        };
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: {
                    authenticated: false,
                    language,
                    csrf_token: "signed-token",
                },
            }),
        );
        await page.route("**/api/invitations/preview/", (route) =>
            route.fulfill({ json: preview }),
        );
        await page.goto("/app/invitation/#token=invite-secret");
        const details = page.locator(".invitation-details");
        await expect(details.locator("p").nth(1)).toHaveText(
            `${roleText} \u00b7 ${inviterLabel}`,
        );

        preview = { ...preview, inviter: null };
        await page.reload();
        await expect(details.locator("p").nth(1)).toHaveText(roleText);

        preview = { ...preview, role: "viewer", inviter: "owner@example.test" };
        await page.reload();
        await expect(details.locator("p").nth(1)).toHaveText(inviterLabel);

        preview = { ...preview, role: "viewer", inviter: null };
        await page.reload();
        await expect(details).toContainText("Sunfield Energy");
        await expect(details.locator("p")).toHaveCount(2);
        await expect(details).not.toContainText(rolePrefix);
        await expect(details).not.toContainText(inviterPrefix);
    });

for (const [language, emailLabel, expectedScope] of [
    [
        "tr",
        "E-posta adresi",
        "Üye bu çalışma alanındaki tüm santralleri görür; üretim ve kesinti değişikliklerini yöneticinin onayına sunar. Yalnızca tahmin e-postası alacaksa ilgili santralde Ayarlar → Tahmin e-postası bölümüne ekleyin.",
    ],
    [
        "en",
        "Email address",
        "Members see all plants in this workspace and submit output and outage changes for admin approval. For forecast emails only, add them under the relevant plant's Settings → Forecast email.",
    ],
] as const)
    test(`member invite form shows workspace scope and forecast-email path before sending (${language})`, async ({
        page,
    }) => {
        const account = await mockApi(page);
        account.current = accountWith({ language_preference: language });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language },
            }),
        );
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({
                json: paged([
                    tenantRow({
                        id: 1,
                        name: "Sunfield Energy",
                        role: "admin",
                    }),
                ]),
            }),
        );
        await page.route("**/api/tenants/1/members/", (route) =>
            route.fulfill({
                json: answer("WorkspaceMembersOutput", {
                    members: [
                        { id: 1, email: "owner@example.test", role: "admin" },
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

        await page.goto("/app/w/1/members/");
        const emailField = page.getByLabel(emailLabel, { exact: true });
        await expect(emailField).toBeVisible();
        const describedBy = await emailField.getAttribute("aria-describedby");
        expect(describedBy).toBeTruthy();
        await expect(page.locator(`#${describedBy}`)).toHaveText(expectedScope);
    });

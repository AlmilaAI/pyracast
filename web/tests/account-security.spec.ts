import { expect, test, type Page } from "./support/test";
import { productionServer } from "./support/server";
import { allauthErrorBody } from "./support/errors";
import english from "../messages/en/core.json";
import turkish from "../messages/tr/core.json";
import {
    mockApi,
    paged,
    sessionIdentity,
    signedInSession,
    tenantRow,
    user,
} from "./support/workspace";

const askPassword = {
    status: 401,
    json: {
        status: 401,
        meta: { is_authenticated: true },
        data: { flows: [{ id: "reauthenticate" }] },
    },
};

async function pendingAddress(page: Page, email: string) {
    await page.route("**/api/auth/browser/v1/account/email", (route) =>
        route.request().method() === "GET"
            ? route.fulfill({
                  json: {
                      status: 200,
                      data: [
                          { email: user.email, primary: true, verified: true },
                          { email, primary: false, verified: false },
                      ],
                  },
              })
            : route.fallback(),
    );
}

function emailChange(page: Page) {
    return page.locator(".account-disclosure").filter({
        has: page.getByText("Change email", { exact: true }),
    });
}

test("a workspace administrator can find saved passkeys while loading and on a browser without WebAuthn", async ({
    page,
}) => {
    await mockApi(page);
    await page.addInitScript(() => {
        Object.defineProperty(window, "PublicKeyCredential", {
            value: undefined,
        });
    });
    const inventory = Promise.withResolvers<void>();
    await page.route(
        "**/api/auth/browser/v1/account/authenticators",
        async (route) => {
            await inventory.promise;
            await route.fulfill({
                json: {
                    status: 200,
                    data: [{ type: "webauthn", id: 8, name: "Travel key" }],
                },
            });
        },
    );
    await page.goto("/app/w/");
    await page.getByRole("button", { name: "Account", exact: true }).click();
    const panel = page.getByRole("region", { name: "Passkeys", exact: true });
    try {
        await expect(panel.getByRole("status")).toHaveText("Loading passkeys…");
    } finally {
        inventory.resolve();
    }
    await expect(
        panel.getByRole("button", { name: "Remove passkey Travel key" }),
    ).toBeVisible();
    await expect(
        panel.getByText(/This browser cannot use passkeys/),
    ).toBeVisible();
    await expect(
        panel.getByRole("button", { name: "Add a passkey" }),
    ).toHaveCount(0);
});

for (const language of ["en", "tr"] as const) {
    test(
        "a platform account manages passkeys in the console in " + language,
        async ({ page, context, baseURL }) => {
            await page.setViewportSize({ width: 320, height: 812 });
            await context.addCookies([
                { name: "pyracast_language", value: language, url: baseURL! },
            ]);
            await mockApi(page, { admin: true });
            await page.goto("/app/account/");
            const panel = page.getByRole("region", {
                name: language === "en" ? "Passkeys" : "Geçiş anahtarları",
                exact: true,
            });
            await expect(
                panel.getByRole("link", {
                    name:
                        language === "en"
                            ? "Manage passkeys"
                            : "Geçiş anahtarlarını yönet",
                }),
            ).toHaveAttribute("href", "/admin/passkeys/");
            await expect(panel.getByRole("button")).toHaveCount(0);
            await expect(
                page.getByRole("heading", {
                    name:
                        language === "en"
                            ? "Two-step verification"
                            : "İki adımlı doğrulama",
                    exact: true,
                }),
            ).toHaveCount(0);
            expect(
                await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth <=
                        window.innerWidth,
                ),
            ).toBe(true);
        },
    );
}

test("an expired account session returns to sign in instead of asking for reauthentication", async ({
    page,
}) => {
    const account = await mockApi(page);
    await page.route(
        "**/api/auth/browser/v1/account/authenticators/totp",
        (route) => {
            account.current = null;
            return route.fulfill({
                status: 401,
                json: { status: 401, meta: { is_authenticated: false } },
            });
        },
    );
    await page.goto("/app/w/");
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).toBeVisible();
    await page.getByRole("button", { name: "Account" }).click();
    await page.getByRole("button", { name: "Set up authenticator" }).click();
    await expect(
        page.getByRole("heading", { name: "Welcome back" }),
    ).toBeVisible();
});

test("an address code that needs a confirmation opens the prompt and reports no success", async ({
    page,
}) => {
    await mockApi(page);
    await pendingAddress(page, "new@example.test");
    await page.route("**/api/auth/browser/v1/auth/email/verify", (route) =>
        route.fulfill(askPassword),
    );
    await page.goto("/app/");
    await page.getByRole("button", { name: "Account" }).click();
    await page.getByText("Change email", { exact: true }).click();
    await page.getByLabel("Email code").fill("ABCD-EFGH");
    await page.getByRole("button", { name: "Verify new email" }).click();
    await expect(
        emailChange(page).getByRole("heading", {
            name: "Confirm your password",
        }),
    ).toBeVisible();
    await expect(page.getByText(/is now your address/)).toHaveCount(0);
});

test("customer recovery codes request a fresh authenticator confirmation", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/api/auth/browser/v1/account/authenticators", (route) =>
        route.fulfill({ json: { status: 200, data: [{ type: "totp" }] } }),
    );
    await page.route(
        "**/api/auth/browser/v1/account/authenticators/recovery-codes",
        (route) =>
            route.fulfill({
                status: 401,
                json: {
                    status: 401,
                    meta: { is_authenticated: true },
                    data: { flows: [{ id: "mfa_reauthenticate" }] },
                    errors: [
                        {
                            code: "mfa_reauthentication_required",
                            message:
                                "Enter your authenticator code or a recovery code.",
                        },
                    ],
                },
            }),
    );
    await page.goto("/app/account/");
    await expect(
        page.getByRole("heading", { name: "Account", exact: true }),
    ).toBeVisible();
    await page.getByRole("button", { name: "Generate recovery codes" }).click();
    await page.getByRole("button", { name: "Replace codes" }).click();
    await expect(
        page.getByRole("heading", {
            name: "Confirm with your authenticator app",
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        page.getByLabel("Authenticator code or recovery code", { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Confirm code", exact: true }),
    ).toBeVisible();
});

test("an email change confirms the password in the shared prompt, resumes the request and verifies the code", async ({
    page,
}) => {
    await mockApi(page);
    const submitted: unknown[] = [];
    const confirmations: unknown[] = [];
    let verified = false;
    await page.route("**/api/auth/browser/v1/account/email", (route) => {
        if (route.request().method() === "GET") return route.fallback();
        submitted.push(route.request().postDataJSON());
        if (submitted.length === 2)
            expect(confirmations).toEqual([{ password: "current-password" }]);
        return route.fulfill(
            submitted.length === 1 ? askPassword : { json: { status: 200 } },
        );
    });
    await page.route("**/api/auth/browser/v1/auth/reauthenticate", (route) => {
        confirmations.push(route.request().postDataJSON());
        return route.fulfill({
            json: { status: 200, meta: { is_authenticated: true } },
        });
    });
    await page.route("**/api/auth/browser/v1/auth/email/verify", (route) => {
        expect(route.request().postDataJSON()).toEqual({ key: "ABCD-EFGH" });
        verified = true;
        return route.fulfill({
            json: { status: 200, meta: { is_authenticated: true } },
        });
    });
    await page.goto("/app/");
    await page.getByRole("button", { name: "Account" }).click();
    const change = emailChange(page);
    await change.getByText("Change email", { exact: true }).click();
    await expect(
        change.getByText(/Other devices are signed out/),
    ).toBeVisible();
    await change.getByLabel("New email address").fill("new@example.test");
    await change.getByRole("button", { name: "Send email code" }).click();
    await expect(
        change.getByRole("heading", { name: "Confirm your password" }),
    ).toBeVisible();
    await change
        .getByLabel("Current password", { exact: true })
        .fill("current-password");
    await change.getByRole("button", { name: "Confirm password" }).click();
    await expect(
        change.getByText(
            "Enter the code sent to new@example.test. It is valid for 10 minutes.",
        ),
    ).toBeVisible();
    expect(submitted).toEqual([
        { email: "new@example.test" },
        { email: "new@example.test" },
    ]);
    expect(confirmations).toEqual([{ password: "current-password" }]);
    await change.getByLabel("Email code").fill("ABCD-EFGH");
    await change.getByRole("button", { name: "Verify new email" }).click();
    await expect(
        change.getByText("new@example.test is now your address."),
    ).toBeVisible();
    expect(verified).toBe(true);
});

test("a pending address change resumes after a reload and can be replaced by another address", async ({
    page,
}) => {
    await mockApi(page);
    await pendingAddress(page, "pending@example.test");
    const removed: unknown[] = [];
    await page.route("**/api/auth/browser/v1/account/email", (route) => {
        if (route.request().method() !== "DELETE") return route.fallback();
        removed.push(route.request().postDataJSON());
        return route.fulfill({ json: { status: 200, data: [] } });
    });
    await page.goto("/app/account/");
    const change = emailChange(page);
    await change.getByText("Change email", { exact: true }).click();
    await expect(change.getByText(/pending@example\.test/)).toBeVisible();
    await change.getByRole("button", { name: "Use another address" }).click();
    await expect(
        change.getByText("The address change was cancelled."),
    ).toBeVisible();
    await expect(change.getByLabel("New email address")).toBeVisible();
    expect(removed).toEqual([{ email: "pending@example.test" }]);
});

for (const [language, copy, forecastHint] of [
    [
        "en",
        english.Dashboard,
        "If your current address is on a forecast email list in one of your workspaces, confirming changes it to your new address on that list.",
    ],
    [
        "tr",
        turkish.Dashboard,
        "Mevcut adresiniz çalışma alanlarınızdan birinin tahmin e-postası listesindeyse onayladığınızda listedeki adresiniz yeni adresinizle değişir.",
    ],
] as const)
    for (const width of [320, 1280])
        for (const [role, platform] of [
            ["workspace administrator", false],
            ["viewer", false],
            ["platform administrator", true],
        ] as const)
            test(`the ${language} forecast email explanation at new and resumed code steps for a ${role} at ${width}px`, async ({
                page,
            }) => {
                await page.setViewportSize({ width, height: 900 });
                const account = await mockApi(page, { admin: platform });
                let supportVisit = false;
                await page.route("**/api/session/", (route) =>
                    route.fulfill({
                        json: {
                            ...sessionIdentity(account.current),
                            language,
                            support: supportVisit
                                ? {
                                      visit_id: 7,
                                      tenant_id: 1,
                                      workspace: "Sunfield Energy",
                                      ends_at: "2026-11-10T12:30:00Z",
                                  }
                                : null,
                        },
                    }),
                );
                if (role === "viewer")
                    await page.route("**/api/tenants/", (route) =>
                        route.fulfill({
                            json: paged([
                                tenantRow({
                                    id: 1,
                                    name: "Sunfield Energy",
                                    role,
                                }),
                            ]),
                        }),
                    );
                const next = "personal@example.test";
                const key = "ABCD-EFGH";
                await page.route(
                    "**/api/auth/browser/v1/account/email",
                    (route) => {
                        if (route.request().method() !== "POST")
                            return route.fallback();
                        expect(route.request().postDataJSON()).toEqual({
                            email: next,
                        });
                        return route.fulfill({ json: { status: 200 } });
                    },
                );
                await page.route(
                    "**/api/auth/browser/v1/auth/email/verify",
                    (route) => {
                        expect(route.request().postDataJSON()).toEqual({ key });
                        return route.fulfill({
                            json: {
                                status: 200,
                                meta: { is_authenticated: true },
                            },
                        });
                    },
                );

                await page.goto("/app/account/");
                const change = page.getByText(copy.changeEmail, {
                    exact: true,
                });
                const code = page.getByRole("textbox", {
                    name: copy.emailCode,
                    exact: true,
                });
                const hint = page.getByText(forecastHint, { exact: true });
                const verify = page.getByRole("button", {
                    name: copy.verifyEmail,
                    exact: true,
                });
                const newAddress = page.getByRole("textbox", {
                    name: copy.newEmail,
                    exact: true,
                });
                async function expectCodeStep() {
                    await expect(code).toBeVisible();
                    if (platform) {
                        await expect(hint).toHaveCount(0);
                    } else {
                        await expect(code).toHaveAccessibleDescription(
                            forecastHint,
                        );
                    }
                    await expect(verify).toBeEnabled();
                }

                await change.click();
                await expect(newAddress).toBeVisible();
                await expect(hint).toHaveCount(0);
                await newAddress.fill(next);
                await page
                    .getByRole("button", {
                        name: copy.sendVerification,
                        exact: true,
                    })
                    .click();
                await expectCodeStep();

                await code.fill(key);
                await pendingAddress(page, next);
                supportVisit = platform;
                await page.reload();
                await change.click();
                await expectCodeStep();
                await expect(code).toHaveValue("");
                await expect(
                    page.getByText(
                        copy.emailCodeSentTo.replace("{email}", next),
                        { exact: true },
                    ),
                ).toBeVisible();
                await code.fill(key);
                await verify.click();
                await expect(
                    page.getByText(copy.emailChanged.replace("{email}", next), {
                        exact: true,
                    }),
                ).toBeVisible();
                await expect(hint).toHaveCount(0);
            });

test("a password change asks for the factor the server names and resumes the same change", async ({
    page,
}) => {
    await mockApi(page);
    const changes: unknown[] = [];
    await page.route(
        "**/api/auth/browser/v1/account/password/change",
        (route) => {
            changes.push(route.request().postDataJSON());
            return route.fulfill(
                changes.length === 1
                    ? askPassword
                    : {
                          json: {
                              status: 200,
                              meta: { is_authenticated: true },
                          },
                      },
            );
        },
    );
    await page.route("**/api/auth/browser/v1/auth/reauthenticate", (route) =>
        route.fulfill({
            json: { status: 200, meta: { is_authenticated: true } },
        }),
    );
    await page.goto("/app/account/");
    const password = page.locator(".password-disclosure");
    await password.locator("summary").click();
    await password
        .getByLabel("Current password", { exact: true })
        .fill("current-password");
    await password
        .getByLabel("New password", { exact: true })
        .fill("a-new-and-long-password");
    await password.getByLabel("Show passwords").check();
    await expect(
        password.getByLabel("New password", { exact: true }),
    ).toHaveAttribute("type", "text");
    await password.getByRole("button", { name: "Change password" }).click();
    await password
        .getByLabel("Current password", { exact: true })
        .fill("current-password");
    await password.getByRole("button", { name: "Confirm password" }).click();
    await expect.poll(() => changes).toHaveLength(2);
    expect(changes[1]).toEqual(changes[0]);
});

test("the account lists where it is signed in and signs out another session", async ({
    page,
}) => {
    await mockApi(page);
    const other = {
        ...signedInSession,
        id: 2,
        ip: "198.51.100.4",
        user_agent:
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Mobile/15E148 Safari/604.1",
        is_current: false,
    };
    const ended: unknown[] = [];
    await page.route("**/api/auth/browser/v1/auth/sessions", (route) => {
        if (route.request().method() === "DELETE") {
            ended.push(route.request().postDataJSON());
            return route.fulfill({
                json: { status: 200, data: [signedInSession] },
            });
        }
        return route.fulfill({
            json: { status: 200, data: [other, signedInSession] },
        });
    });
    await page.goto("/app/account/");
    const devices = page.getByRole("region", {
        name: "Active sessions",
    });
    await expect(devices.getByText("This device")).toBeVisible();
    await expect(devices.getByText("Chrome · Windows")).toBeVisible();
    await devices
        .getByRole("button", { name: "Sign out of Safari · iOS" })
        .click();
    await expect(devices.getByText("Safari · iOS")).toHaveCount(0);
    expect(ended).toEqual([{ sessions: [2] }]);
});

test("one sign-out runs at a time, says it is working and names each session by its own details", async ({
    page,
}) => {
    await mockApi(page);
    const sameDevice = (id: number, hours: number) => ({
        ...signedInSession,
        id,
        ip: `198.51.100.${id}`,
        created_at: signedInSession.created_at - hours * 3600,
        last_seen_at: signedInSession.last_seen_at - hours * 3600,
        is_current: false,
    });
    const first = sameDevice(2, 30);
    const second = sameDevice(3, 60);
    const ended: unknown[] = [];
    let release: () => void = () => {};
    const answered = new Promise<void>((resolve) => {
        release = resolve;
    });
    let arrive: () => void = () => {};
    const arrived = new Promise<void>((resolve) => {
        arrive = resolve;
    });
    await page.route("**/api/auth/browser/v1/auth/sessions", async (route) => {
        if (route.request().method() !== "DELETE")
            return route.fulfill({
                json: {
                    status: 200,
                    data: [first, second, signedInSession],
                },
            });
        ended.push(route.request().postDataJSON());
        arrive();
        await answered;
        return route.fulfill({
            json: { status: 200, data: [second, signedInSession] },
        });
    });
    await page.goto("/app/account/");
    const devices = page.getByRole("region", {
        name: "Active sessions",
    });
    const rows = devices.getByRole("button", {
        name: /^Sign out of Chrome · Windows/,
    });
    await expect(rows).toHaveCount(2);
    const names = await rows.evaluateAll((buttons) =>
        buttons.map((button) => button.getAttribute("aria-label") ?? ""),
    );
    expect(new Set(names).size).toBe(2);
    expect(names.some((name) => name.includes("198.51.100."))).toBe(false);

    await rows.first().click();
    await expect(
        devices.getByRole("button", { name: "Working…", exact: true }),
    ).toBeDisabled();
    await expect(rows).toHaveCount(1);
    await expect(rows).toBeDisabled();
    await expect(
        devices.getByRole("button", { name: "Sign out of other sessions" }),
    ).toBeDisabled();
    await arrived;
    expect(ended).toEqual([{ sessions: [2] }]);
    release();
    await expect(rows).toHaveCount(1);
    await expect(rows).toBeEnabled();
    expect(ended).toEqual([{ sessions: [2] }]);
});

test("the email change runs one action at a time", async ({ page }) => {
    await mockApi(page);
    await pendingAddress(page, "pending@example.test");
    const sent: string[] = [];
    let release: () => void = () => {};
    const answered = new Promise<void>((resolve) => {
        release = resolve;
    });
    let arrive: () => void = () => {};
    const arrived = new Promise<void>((resolve) => {
        arrive = resolve;
    });
    await page.route(
        "**/api/auth/browser/v1/auth/email/verify/resend",
        async (route) => {
            sent.push("resend");
            arrive();
            await answered;
            return route.fulfill({ json: { status: 200 } });
        },
    );
    await page.goto("/app/account/");
    const change = emailChange(page);
    await change.getByText("Change email", { exact: true }).click();
    await change.getByLabel("Email code").fill("ABCD-EFGH");
    await change.getByRole("button", { name: "Send code again" }).click();
    await expect(
        change.getByRole("button", { name: "Working…", exact: true }),
    ).toBeDisabled();
    await expect(
        change.getByRole("button", { name: "Verify new email" }),
    ).toBeDisabled();
    await expect(
        change.getByRole("button", { name: "Use another address" }),
    ).toBeDisabled();
    await arrived;
    expect(sent).toEqual(["resend"]);
    release();
    await expect(change.getByText("A new code was sent.")).toBeVisible();
    await expect(
        change.getByRole("button", { name: "Verify new email" }),
    ).toBeEnabled();
});

test("a resend that finds the code expired starts the change again", async ({
    page,
}) => {
    await mockApi(page);
    await pendingAddress(page, "pending@example.test");
    await page.route(
        "**/api/auth/browser/v1/auth/email/verify/resend",
        (route) =>
            route.fulfill({
                status: 409,
                json: allauthErrorBody(409, "conflict", [
                    {
                        message:
                            "The request conflicts with the current state.",
                    },
                ]),
            }),
    );
    await page.goto("/app/account/");
    const change = emailChange(page);
    await change.getByText("Change email", { exact: true }).click();
    await change.getByRole("button", { name: "Send code again" }).click();
    await expect(
        change.getByText("The code is no longer valid. Request a new one."),
    ).toBeVisible();
    await expect(change.getByLabel("New email address")).toBeVisible();
    await expect(change.getByLabel("Email code")).toHaveCount(0);
});

test("the address form stays disabled while the confirmed request runs", async ({
    page,
}) => {
    await mockApi(page);
    const submitted: unknown[] = [];
    let release: () => void = () => {};
    const answered = new Promise<void>((resolve) => {
        release = resolve;
    });
    let arrive: () => void = () => {};
    const arrived = new Promise<void>((resolve) => {
        arrive = resolve;
    });
    await page.route("**/api/auth/browser/v1/account/email", async (route) => {
        if (route.request().method() === "GET") return route.fallback();
        submitted.push(route.request().postDataJSON());
        if (submitted.length === 1) return route.fulfill(askPassword);
        arrive();
        await answered;
        return route.fulfill({ json: { status: 200 } });
    });
    await page.route("**/api/auth/browser/v1/auth/reauthenticate", (route) =>
        route.fulfill({
            json: { status: 200, meta: { is_authenticated: true } },
        }),
    );
    await page.goto("/app/account/");
    const change = emailChange(page);
    await change.getByText("Change email", { exact: true }).click();
    await change.getByLabel("New email address").fill("new@example.test");
    await change.getByRole("button", { name: "Send email code" }).click();
    await change
        .getByLabel("Current password", { exact: true })
        .fill("current-password");
    await change.getByRole("button", { name: "Confirm password" }).click();
    await arrived;
    await expect(change.getByLabel("New email address")).toBeDisabled();
    await expect(
        change.getByRole("button", { name: "Send email code" }),
    ).toBeDisabled();
    release();
    await expect(
        change.getByText(
            "Enter the code sent to new@example.test. It is valid for 10 minutes.",
        ),
    ).toBeVisible();
    expect(submitted).toEqual([
        { email: "new@example.test" },
        { email: "new@example.test" },
    ]);
});

test("using another address after the change ended starts the change again", async ({
    page,
}) => {
    await mockApi(page);
    let pending = true;
    const removed: unknown[] = [];
    await page.route("**/api/auth/browser/v1/account/email", (route) => {
        const method = route.request().method();
        if (method === "GET")
            return route.fulfill({
                json: {
                    status: 200,
                    data: [
                        { email: user.email, primary: true, verified: true },
                        ...(pending
                            ? [
                                  {
                                      email: "pending@example.test",
                                      primary: false,
                                      verified: false,
                                  },
                              ]
                            : []),
                    ],
                },
            });
        if (method !== "DELETE") return route.fallback();
        removed.push(route.request().postDataJSON());
        return route.fulfill({
            status: 400,
            json: allauthErrorBody(400, "invalid_request", [
                {
                    message: "The address is not assigned to this account.",
                    code: "unknown_email",
                    param: "email",
                },
            ]),
        });
    });
    await page.goto("/app/account/");
    const change = emailChange(page);
    await change.getByText("Change email", { exact: true }).click();
    await expect(change.getByText(/pending@example\.test/)).toBeVisible();
    pending = false;
    await change.getByRole("button", { name: "Use another address" }).click();
    await expect(
        change.getByText("The code is no longer valid. Request a new one."),
    ).toBeVisible();
    await expect(change.getByLabel("New email address")).toBeVisible();
    await expect(
        change.getByText("The address is not assigned to this account."),
    ).toHaveCount(0);
    expect(removed).toEqual([{ email: "pending@example.test" }]);
});

test("a refused removal keeps its failure when the session ends before the addresses are read again", async ({
    page,
}) => {
    await mockApi(page);
    let refused = false;
    let rereads = 0;
    await page.route("**/api/auth/browser/v1/account/email", (route) => {
        const method = route.request().method();
        if (method === "GET") {
            if (refused) {
                rereads += 1;
                return route.fulfill({
                    status: 401,
                    json: {
                        status: 401,
                        meta: { is_authenticated: false },
                        data: { flows: [{ id: "login" }] },
                    },
                });
            }
            return route.fulfill({
                json: {
                    status: 200,
                    data: [
                        { email: user.email, primary: true, verified: true },
                        {
                            email: "pending@example.test",
                            primary: false,
                            verified: false,
                        },
                    ],
                },
            });
        }
        if (method !== "DELETE") return route.fallback();
        refused = true;
        return route.fulfill({
            status: 400,
            json: allauthErrorBody(400, "invalid_request", [
                {
                    message: "The address is not assigned to this account.",
                    code: "unknown_email",
                    param: "email",
                },
            ]),
        });
    });
    await page.goto("/app/account/");
    const change = emailChange(page);
    await change.getByText("Change email", { exact: true }).click();
    await expect(change.getByText(/pending@example\.test/)).toBeVisible();
    await change.getByRole("button", { name: "Use another address" }).click();
    await expect(
        change.getByText("The address is not assigned to this account."),
    ).toBeVisible();
    expect(rereads).toBe(1);
    await expect(change.getByText(/pending@example\.test/)).toBeVisible();
    await expect(
        change.getByText("The code is no longer valid. Request a new one."),
    ).toHaveCount(0);
    await expect(change.getByText(/Something went wrong/)).toHaveCount(0);
});

const unreachable =
    "Pyracast could not be reached. Check your connection and try again.";

async function accountReadOutage(page: Page, endpoint: string) {
    let reachable = false;
    let reads = 0;
    let retryReads = 0;
    await page.route(`**/api/auth/browser/v1/${endpoint}`, (route) => {
        reads += 1;
        if (!reachable) return route.abort();
        retryReads += 1;
        return route.fallback();
    });
    return {
        restore() {
            reachable = true;
        },
        get retryReads() {
            return retryReads;
        },
        get reads() {
            return reads;
        },
    };
}

test("active sessions that cannot be read say so and are read again on request", async ({
    page,
}) => {
    await mockApi(page);
    const outage = await accountReadOutage(page, "auth/sessions");
    await page.goto("/app/account/");
    const devices = page.getByRole("region", { name: "Active sessions" });
    await expect(devices.getByRole("alert")).toContainText(unreachable);
    outage.restore();
    await devices.getByRole("button", { name: "Try again" }).click();
    await expect(devices.getByText("This device")).toBeVisible();
    await expect(devices.getByRole("alert")).toHaveCount(0);
    expect(outage.retryReads).toBe(1);
});

test("connected accounts that cannot be read say so and are read again on request", async ({
    page,
}) => {
    await mockApi(page);
    const outage = await accountReadOutage(page, "account/providers");
    await page.goto("/app/account/");
    const linked = page.getByRole("region", { name: "Connected accounts" });
    await expect(linked.getByRole("alert")).toContainText(unreachable);
    outage.restore();
    await linked.getByRole("button", { name: "Try again" }).click();
    await expect(linked).toHaveCount(0);
    expect(outage.retryReads).toBe(1);
    if (productionServer) expect(outage.reads).toBe(2);
});

test("an address change whose pending state cannot be read offers a new address", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/api/auth/browser/v1/account/email", (route) =>
        route.request().method() === "GET" ? route.abort() : route.fallback(),
    );
    await page.goto("/app/account/");
    const change = emailChange(page);
    await change.getByText("Change email", { exact: true }).click();
    await expect(change.getByLabel("New email address")).toBeEditable();
});

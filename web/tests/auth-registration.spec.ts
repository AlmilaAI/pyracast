import { test, expect, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import {
    accountWith,
    adminUser,
    firstAccount,
    mockApi,
    paged,
    tenantRow,
} from "./support/workspace";
import { allauthErrorBody, errorBody } from "./support/errors";
import enCore from "../messages/en/core.json";
import trCore from "../messages/tr/core.json";

test("signup entry opens registration with public information links", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await mockApi(page, { anonymous: true });
    await page.goto("/app/?signup=1");
    await expect(
        page.getByRole("heading", { name: "Create account" }),
    ).toBeVisible();
    await expect(
        page.getByRole("link", { name: "Homepage", exact: true }),
    ).toHaveAttribute("href", "/");
    await expect(
        page.getByRole("link", { name: "Privacy", exact: true }),
    ).toHaveAttribute("href", "/privacy/");
    await expect(
        page.getByRole("link", { name: "Terms", exact: true }),
    ).toHaveAttribute("href", "/terms/");
    const form = page.locator("form").filter({
        has: page.getByRole("button", { name: "Create account", exact: true }),
    });
    await expect(form.getByText(/By creating an account/)).toBeVisible();
    await expect(
        form.getByRole("link", { name: "terms of use" }),
    ).toHaveAttribute("href", "/terms/");
    await expect(
        form.getByRole("link", { name: "Privacy notice" }),
    ).toHaveAttribute("href", "/privacy/");
    await expect(
        page.getByRole("link", { name: "Data processing", exact: true }),
    ).toHaveAttribute("href", "/data-processing/");
    await expect(
        page.getByRole("link", { name: "Contact", exact: true }),
    ).toHaveAttribute("href", "/contact/");
    await expect(page.getByRole("checkbox")).toHaveCount(0);
    await page
        .getByRole("button", { name: "Sign in", exact: true })
        .first()
        .click();
    await expect(
        page.getByRole("heading", { name: "Welcome back" }),
    ).toBeVisible();
    await expect(
        page.getByRole("link", { name: "Privacy", exact: true }),
    ).toBeVisible();
});

test("signup steps distinguish a licensed code from an unlicensed file and omit school from Microsoft hint", async ({
    page,
}) => {
    for (const viewport of [
        { width: 390, height: 844 },
        { width: 1440, height: 900 },
    ]) {
        await page.setViewportSize(viewport);
        for (const [lang, expectedStep, forbidden, expectedHint] of [
            [
                "tr",
                /Lisanslı santralde EIC kodunu ekleyin, üretim verisini biz alırız; lisanssız santralde saatlik üretim dosyanızı yükleyin/,
                /okul/i,
                "Outlook, Microsoft 365 veya iş hesabınızı kullanın.",
            ],
            [
                "en",
                /Add the EIC code of a licensed plant and we fetch its production, or upload the hourly production file of an unlicensed one/,
                /school/i,
                "Use your Outlook, Microsoft 365 or work account.",
            ],
        ] as const) {
            await mockApi(page, { anonymous: true });
            await page.route("**/api/session/", (route) =>
                route.fulfill({
                    json: { authenticated: false, language: lang },
                }),
            );
            await page.route("**/api/auth/browser/v1/config", (route) =>
                route.fulfill({
                    json: {
                        status: 200,
                        data: {
                            socialaccount: {
                                providers: [
                                    { id: "google" },
                                    { id: "microsoft" },
                                ],
                            },
                        },
                    },
                }),
            );
            await page.goto(`/app/?signup=1&language=${lang}`);
            await expect(page.locator("main")).toContainText(expectedStep);
            await expect(page.locator("main")).toContainText(expectedHint);
            await expect(page.locator("main")).not.toContainText(forbidden);
            expect(
                await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth <=
                        window.innerWidth,
                ),
                `${lang} signup overflow at ${viewport.width}px`,
            ).toBe(true);
        }
    }
});

for (const [flow, title] of [
    ["verify_email", "Verify your email"],
    ["mfa_authenticate", "Two-step verification"],
    ["password_reset_by_code", "Choose a new password"],
    ["provider_signup", "Complete your account"],
] as const) {
    test(`pending ${flow} takes precedence over signup entry`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await mockApi(page, { anonymous: true });
        await page.addInitScript(() =>
            localStorage.setItem("pyracast.pendingAuth", String(Date.now())),
        );
        await page.route(
            "**/api/auth/browser/v1/auth/provider/signup",
            (route) =>
                route.fulfill({ json: { status: 200, data: { email: [] } } }),
        );
        await page.route("**/api/auth/browser/v1/auth/session", (route) =>
            route.fulfill({
                status: 401,
                json: {
                    status: 401,
                    data: { flows: [{ id: flow, is_pending: true }] },
                    meta: { is_authenticated: false },
                },
            }),
        );
        await page.goto("/app/?signup=1");
        await expect(
            page.getByRole("heading", { name: title, exact: true }),
        ).toBeVisible();
        await expect(
            page.getByRole("heading", { name: "Create account" }),
        ).not.toBeVisible();
        if (flow === "provider_signup") {
            const form = page.locator("form").filter({
                has: page.getByRole("button", {
                    name: "Create account",
                    exact: true,
                }),
            });
            await expect(
                form.getByText(/By creating an account/),
            ).toBeVisible();
            await expect(
                form.getByRole("link", { name: "Privacy notice" }),
            ).toBeVisible();
        }
    });
}

test("requires email verification after registration", async ({ page }) => {
    await mockApi(page, { anonymous: true });
    await page.route("**/api/auth/browser/v1/auth/signup", async (route) => {
        expect(route.request().headers()["x-csrftoken"]).toBe(
            "anonymous-token",
        );
        expect(route.request().postDataJSON()).toEqual({
            company_name: "Smart Solar Energy",
            email: "owner@example.test",
            password: "Test-only-cobalt-79!",
        });
        await route.fulfill({
            status: 401,
            json: {
                status: 401,
                data: { flows: [{ id: "verify_email", is_pending: true }] },
                meta: { is_authenticated: false },
            },
        });
    });
    await page.goto("/app/");
    await page
        .getByRole("button", { name: "Create account", exact: true })
        .click();
    await page.getByLabel("Company name").fill("Smart Solar Energy");
    await page.getByLabel("Email").fill("owner@example.test");
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await expect(page.getByLabel("Password", { exact: true })).toHaveAttribute(
        "autocomplete",
        "new-password",
    );
    await page
        .getByRole("button", { name: "Show password", exact: true })
        .click();
    await expect(page.getByLabel("Password", { exact: true })).toHaveAttribute(
        "type",
        "text",
    );
    await page
        .getByRole("button", { name: "Hide password", exact: true })
        .click();
    await page
        .locator("form")
        .getByRole("button", { name: "Create account", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "Verify your email", exact: true }),
    ).toBeVisible();
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).not.toBeVisible();
});

test("registration errors identify the field and move keyboard focus to the summary", async ({
    page,
}) => {
    await mockApi(page, { anonymous: true });
    await page.route("**/api/auth/browser/v1/auth/signup", async (route) =>
        route.fulfill({
            status: 400,
            json: allauthErrorBody(400, "invalid_request", [
                {
                    param: "email",
                    message: "This email is already in use.",
                },
            ]),
        }),
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: "Create account", exact: true })
        .click();
    await page.getByLabel("Company name").fill("Solar Company");
    await page.getByLabel("Email").fill("owner@example.test");
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await page
        .locator("form")
        .getByRole("button", { name: "Create account", exact: true })
        .click();
    await expect(page.locator("form").getByRole("alert")).toBeFocused();
    await expect(page.getByLabel("Email", { exact: true })).toHaveAttribute(
        "aria-invalid",
        "true",
    );
    await page
        .getByRole("button", { name: "This email is already in use." })
        .click();
    await expect(page.getByLabel("Email", { exact: true })).toBeFocused();
    await expect(page.getByLabel("Company name")).toHaveValue("Solar Company");
});

test("a non-JSON authentication failure shows a safe error", async ({
    page,
}) => {
    await mockApi(page, { anonymous: true });
    await page.route("**/api/auth/browser/v1/auth/login", (route) =>
        route.fulfill({
            status: 403,
            contentType: "text/html",
            body: "<html>private gateway details</html>",
        }),
    );
    await page.goto("/app/");
    await page.getByLabel("Email", { exact: true }).fill("owner@example.test");
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await page.locator("form").getByRole("button", { name: "Sign in" }).click();
    await expect(page.locator("form").getByRole("alert")).toContainText(
        "Something went wrong. Try again.",
    );
    await expect(page.locator("form").getByRole("alert")).not.toContainText(
        "private gateway details",
    );
});

test("a sign-in server error shows its reference", async ({ page }) => {
    await mockApi(page, { anonymous: true });
    await page.route("**/api/auth/browser/v1/auth/login", (route) =>
        route.fulfill({
            status: 500,
            json: errorBody(
                "server_error",
                "Something went wrong. Try again.",
                { request_id: "0123456789abcdef0123456789abcdef" },
            ),
        }),
    );
    await page.goto("/app/");
    await page.getByLabel("Email", { exact: true }).fill("owner@example.test");
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await page.locator("form").getByRole("button", { name: "Sign in" }).click();
    await expect(page.locator("form").getByRole("alert")).toContainText(
        "Something went wrong. Try again. Reference: 0123456789abcdef0123456789abcdef",
    );
});

test("an ended session asks to sign in again", async ({ page }) => {
    await mockApi(page, { anonymous: true });
    await page.route("**/api/auth/browser/v1/auth/login", (route) =>
        route.fulfill({
            status: 400,
            json: errorBody("session_ended", "Sign in again."),
        }),
    );
    await page.goto("/app/");
    await expect(page.getByLabel("Email", { exact: true })).toHaveAttribute(
        "autocomplete",
        "username webauthn",
    );
    await page.getByLabel("Email", { exact: true }).fill("owner@example.test");
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await page.locator("form").getByRole("button", { name: "Sign in" }).click();
    await expect(page.locator("form").getByRole("alert")).toContainText(
        "Sign in again.",
    );
});

test("pending verification requires the code before completing", async ({
    page,
}) => {
    await mockApi(page, { anonymous: true });
    await page.addInitScript(() =>
        localStorage.setItem("pyracast.pendingAuth", String(Date.now())),
    );
    await page.route("**/api/auth/browser/v1/auth/session", (route) =>
        route.fulfill({
            status: 401,
            json: {
                status: 401,
                data: { flows: [{ id: "verify_email", is_pending: true }] },
                meta: { is_authenticated: false },
            },
        }),
    );
    let posts = 0;
    await page.route(
        "**/api/auth/browser/v1/auth/email/verify",
        async (route) => {
            posts += 1;
            expect(route.request().headers()["x-csrftoken"]).toBe(
                "anonymous-token",
            );
            expect(route.request().postDataJSON()).toEqual({
                key: "123456",
            });
            await route.fulfill({
                status: 401,
                json: {
                    status: 401,
                    data: { flows: [{ id: "login" }] },
                    meta: { is_authenticated: false },
                },
            });
        },
    );
    await page.goto("/app/");
    await expect(
        page.getByRole("heading", { name: "Verify your email" }),
    ).toBeVisible();
    expect(posts).toBe(0);
    await page.getByLabel("Email code").fill("123456");
    await page
        .getByRole("button", { name: "Verify email", exact: true })
        .click();
    await expect(
        page.getByText("Email verified. You can sign in now."),
    ).toBeVisible();
    expect(posts).toBe(1);
});

async function pendingVerification(page: Page) {
    await mockApi(page, { anonymous: true });
    await page.addInitScript(() =>
        localStorage.setItem("pyracast.pendingAuth", String(Date.now())),
    );
    await page.route("**/api/auth/browser/v1/auth/session", (route) =>
        route.fulfill({
            status: 401,
            json: {
                status: 401,
                data: { flows: [{ id: "verify_email", is_pending: true }] },
                meta: { is_authenticated: false },
            },
        }),
    );
}

async function pendingStage(page: Page, flow: string) {
    await mockApi(page, { anonymous: true });
    if (flow !== "login")
        await page.addInitScript(() =>
            localStorage.setItem("pyracast.pendingAuth", String(Date.now())),
        );
    await page.route("**/api/auth/browser/v1/auth/provider/signup", (route) =>
        route.fulfill({ json: { status: 200, data: { email: [] } } }),
    );
    let ended = 0;
    await page.route("**/api/auth/browser/v1/auth/session", (route) => {
        if (route.request().method() === "DELETE") {
            ended += 1;
            return route.fulfill({
                status: 401,
                json: {
                    status: 401,
                    data: { flows: [{ id: "login" }] },
                    meta: { is_authenticated: false },
                },
            });
        }
        return route.fulfill({
            status: 401,
            json: {
                status: 401,
                data: {
                    flows: ended ? [] : [{ id: flow, is_pending: true }],
                },
                meta: { is_authenticated: false },
            },
        });
    });
    return { ended: () => ended };
}

test("the code stage names the address and leaving it ends the pending sign-up on the server", async ({
    page,
}) => {
    const stage = await pendingStage(page, "login");
    await page.route("**/api/auth/browser/v1/auth/signup", (route) =>
        route.fulfill({
            status: 401,
            json: {
                status: 401,
                data: { flows: [{ id: "verify_email", is_pending: true }] },
                meta: { is_authenticated: false },
            },
        }),
    );
    await page.goto("/app/?signup=1");
    await expect(
        page.getByLabel("Password", { exact: true }),
    ).toHaveAccessibleDescription("Use at least 15 characters.");
    await page.getByLabel("Company name").fill("Smart Solar Energy");
    await page.getByLabel("Email").fill("owner@example.test");
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await page
        .locator("form")
        .getByRole("button", { name: "Create account", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "Verify your email", exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText("Enter the code sent to owner@example.test."),
    ).toBeVisible();
    await expect(
        page.getByRole("navigation", { name: "Account access" }),
    ).toHaveCount(0);
    await page
        .getByRole("button", { name: "Use a different address", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "Welcome back", exact: true }),
    ).toBeVisible();
    expect(stage.ended()).toBe(1);
});

for (const [flow, title, guide, leave] of [
    [
        "verify_email",
        "Verify your email",
        "Enter the code sent to your email.",
        "Use a different address",
    ],
    [
        "mfa_authenticate",
        "Two-step verification",
        null,
        "Use a different account",
    ],
    [
        "password_reset_by_code",
        "Choose a new password",
        "If a code reached the address you entered, enter it and choose a new password.",
        "Cancel password reset",
    ],
    [
        "provider_signup",
        "Complete your account",
        "If you already have a Pyracast account, sign in and connect this one under Account → Connected accounts.",
        "Use another sign-in method",
    ],
] as const) {
    test(`the pending ${flow} stage explains itself and its exit ends it on the server`, async ({
        page,
    }) => {
        const stage = await pendingStage(page, flow);
        await page.goto("/app/");
        await expect(
            page.getByRole("heading", { name: title, exact: true }),
        ).toBeVisible();
        if (guide)
            await expect(page.getByText(guide, { exact: true })).toBeVisible();
        await expect(
            page.getByRole("navigation", { name: "Account access" }),
        ).toHaveCount(0);
        await page.getByRole("button", { name: leave, exact: true }).click();
        await expect(
            page.getByRole("heading", { name: "Welcome back", exact: true }),
        ).toBeVisible();
        expect(stage.ended()).toBe(1);
        await expect(
            page.getByRole("navigation", { name: "Account access" }),
        ).toBeVisible();
    });
}

test("a verification the server no longer holds shows an ended stage that starts again from sign-in", async ({
    page,
}) => {
    const stage = await pendingStage(page, "verify_email");
    await page.route("**/api/auth/browser/v1/auth/email/verify", (route) =>
        route.fulfill({
            status: 409,
            json: allauthErrorBody(409, "conflict", [{ message: "Conflict." }]),
        }),
    );
    await page.goto("/app/");
    await page.getByLabel("Email code").fill("ABCD-EFGH");
    await page
        .getByRole("button", { name: "Verify email", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "This step has ended", exact: true }),
    ).toBeFocused();
    await expect(
        page.getByText(
            "This code no longer works. Start again, then choose Forgot password to get a new code.",
            { exact: true },
        ),
    ).toBeVisible();
    await expect(page.getByLabel("Email code")).toHaveCount(0);
    await expect(page.getByText("Conflict.")).toHaveCount(0);
    await page
        .getByRole("button", { name: "Start again", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "Welcome back", exact: true }),
    ).toBeVisible();
    expect(stage.ended()).toBe(1);
});

test("a rate-limited verification shows a wait stage that returns to the code or leaves", async ({
    page,
}) => {
    const stage = await pendingStage(page, "verify_email");
    await page.route("**/api/auth/browser/v1/auth/email/verify", (route) =>
        route.fulfill({
            status: 429,
            json: allauthErrorBody(429, "throttled", [
                { message: "Too many requests." },
            ]),
        }),
    );
    await page.goto("/app/");
    await page.getByLabel("Email code").fill("ABCD-EFGH");
    await page
        .getByRole("button", { name: "Verify email", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "Too many attempts", exact: true }),
    ).toBeFocused();
    await expect(
        page.getByText("Wait a few minutes, then try again.", { exact: true }),
    ).toBeVisible();
    await page.getByRole("button", { name: "Try again", exact: true }).click();
    await expect(
        page.getByRole("heading", { name: "Verify your email", exact: true }),
    ).toBeVisible();
    await expect(page.getByLabel("Email code")).toBeVisible();
    expect(stage.ended()).toBe(0);
    await page.getByLabel("Email code").fill("ABCD-EFGH");
    await page
        .getByRole("button", { name: "Verify email", exact: true })
        .click();
    await page
        .getByRole("button", { name: "Use a different address", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "Welcome back", exact: true }),
    ).toBeVisible();
    expect(stage.ended()).toBe(1);
});

for (const [status, code, title] of [
    [409, "conflict", "This step has ended"],
    [429, "throttled", "Too many attempts"],
] as const) {
    test(`a ${status} refusal after a resend replaces the resend notice`, async ({
        page,
    }) => {
        await pendingStage(page, "verify_email");
        await page.route(
            "**/api/auth/browser/v1/auth/email/verify/resend",
            (route) => route.fulfill({ json: { status: 200 } }),
        );
        await page.route("**/api/auth/browser/v1/auth/email/verify", (route) =>
            route.fulfill({
                status,
                json: allauthErrorBody(status, code, [{ message: "Refused." }]),
            }),
        );
        await page.goto("/app/");
        await page
            .getByRole("button", {
                name: "Send email code again",
                exact: true,
            })
            .click();
        await expect(
            page.getByText("Check your email for a new code.", { exact: true }),
        ).toBeVisible();
        await page.getByLabel("Email code").fill("ABCD-EFGH");
        await page
            .getByRole("button", { name: "Verify email", exact: true })
            .click();
        await expect(
            page.getByRole("heading", { name: title, exact: true }),
        ).toBeFocused();
        await expect(
            page.getByText("Check your email for a new code.", { exact: true }),
        ).toHaveCount(0);
    });
}

for (const [flow, field, value, submit] of [
    [
        "mfa_authenticate",
        "Authenticator code or recovery code",
        "123456",
        "Verify code",
    ],
    ["provider_signup", "Company name", "Solar Company", "Create account"],
] as const) {
    test(`an ended ${flow} stage does not speak of an emailed code`, async ({
        page,
    }) => {
        await pendingStage(page, flow);
        await page.route(
            /\/api\/auth\/browser\/v1\/auth\/(2fa\/authenticate|provider\/signup)$/,
            (route) =>
                route.request().method() === "POST"
                    ? route.fulfill({
                          status: 409,
                          json: allauthErrorBody(409, "conflict", [
                              { message: "Conflict." },
                          ]),
                      })
                    : route.fallback(),
        );
        await page.goto("/app/");
        await page.getByLabel(field, { exact: true }).fill(value);
        if (flow === "provider_signup")
            await page.getByLabel("Email").fill("owner@example.test");
        await page.getByRole("button", { name: submit, exact: true }).click();
        await expect(
            page.getByRole("heading", {
                name: "This step has ended",
                exact: true,
            }),
        ).toBeFocused();
        await expect(
            page.getByText(
                "This step can no longer be completed. Start again from sign-in.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(page.getByText("This code no longer works")).toHaveCount(
            0,
        );
    });
}

test("a resend offered again after a wait stage counts from the code that was sent", async ({
    page,
}) => {
    await mockApi(page, { anonymous: true });
    await page.route("**/api/auth/browser/v1/auth/signup", (route) =>
        route.fulfill({
            status: 401,
            json: {
                status: 401,
                data: { flows: [{ id: "verify_email", is_pending: true }] },
                meta: { is_authenticated: false },
            },
        }),
    );
    await page.route("**/api/auth/browser/v1/auth/email/verify", (route) =>
        route.fulfill({
            status: 429,
            json: allauthErrorBody(429, "throttled", [
                { message: "Too many requests." },
            ]),
        }),
    );
    await page.goto("/app/?signup=1");
    await page.getByLabel("Company name").fill("Solar Company");
    await page.getByLabel("Email").fill("owner@example.test");
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await page
        .locator("form")
        .getByRole("button", { name: "Create account", exact: true })
        .click();
    await expect(
        page.getByRole("button", {
            name: "Send code again in 60 s",
            exact: true,
        }),
    ).toBeDisabled();
    await page.clock.runFor(45_000);
    await page.getByLabel("Email code").fill("ABCD-EFGH");
    await page
        .getByRole("button", { name: "Verify email", exact: true })
        .click();
    await page.getByRole("button", { name: "Try again", exact: true }).click();
    await expect(
        page.getByRole("button", {
            // A slow machine lets real seconds pass beside the 45 s.
            name: /^Send code again in 1[0-5] s$/,
        }),
    ).toBeDisabled();
    await page.clock.runFor(15_000);
    await page.getByLabel("Email code").fill("ABCD-EFGH");
    await page
        .getByRole("button", { name: "Verify email", exact: true })
        .click();
    await page.getByRole("button", { name: "Try again", exact: true }).click();
    await expect(
        page.getByRole("button", {
            name: "Send email code again",
            exact: true,
        }),
    ).toBeEnabled();
});

test("a failed exit keeps the stage and says the sign-in was not ended", async ({
    page,
}) => {
    await pendingStage(page, "mfa_authenticate");
    await page.route("**/api/auth/browser/v1/auth/session", (route) =>
        route.request().method() === "DELETE"
            ? route.fulfill({
                  status: 503,
                  json: errorBody("busy", "Try again in a moment."),
              })
            : route.fallback(),
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: "Use a different account", exact: true })
        .click();
    const alert = page.getByRole("main").getByRole("alert");
    await expect(alert).toContainText("Could not end this step");
    await expect(alert).toContainText("Try again in a moment.");
    await expect(
        page.getByRole("heading", {
            name: "Two-step verification",
            exact: true,
        }),
    ).toBeVisible();
});

test("resend is disabled with a countdown after a code is sent", async ({
    page,
}) => {
    await mockApi(page, { anonymous: true });
    await page.route("**/api/auth/browser/v1/auth/signup", (route) =>
        route.fulfill({
            status: 401,
            json: {
                status: 401,
                data: { flows: [{ id: "verify_email", is_pending: true }] },
                meta: { is_authenticated: false },
            },
        }),
    );
    let resends = 0;
    await page.route(
        "**/api/auth/browser/v1/auth/email/verify/resend",
        (route) => {
            resends += 1;
            return route.fulfill({ json: { status: 200 } });
        },
    );
    await page.goto("/app/?signup=1");
    await page.getByLabel("Company name").fill("Solar Company");
    await page.getByLabel("Email").fill("owner@example.test");
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await page
        .locator("form")
        .getByRole("button", { name: "Create account", exact: true })
        .click();
    await expect(
        page.getByRole("button", {
            name: "Send code again in 60 s",
            exact: true,
        }),
    ).toBeDisabled();
    await page.clock.runFor(30_000);
    await expect(
        page.getByRole("button", {
            name: "Send code again in 30 s",
            exact: true,
        }),
    ).toBeDisabled();
    await expect(
        page.getByRole("button", {
            name: "Send code again in 30 s",
            exact: true,
        }),
    ).toHaveJSProperty("textContent", "Send code again in 30\u00a0s");
    await page.clock.runFor(30_000);
    await page
        .getByRole("button", { name: "Send email code again", exact: true })
        .click();
    await expect(
        page.getByText("Check your email for a new code.", { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByRole("button", {
            name: "Send code again in 60 s",
            exact: true,
        }),
    ).toBeDisabled();
    expect(resends).toBe(1);
});

for (const [status, text] of [
    [429, "Wait a minute before asking for another code."],
    [409, "No more codes can be sent. Reset your password to get a new code."],
] as const) {
    test(`a resend answered with ${status} explains what to do next`, async ({
        page,
    }) => {
        await pendingVerification(page);
        await page.route(
            "**/api/auth/browser/v1/auth/email/verify/resend",
            (route) => route.fulfill({ status, json: { status } }),
        );
        await page.goto("/app/");
        await page
            .getByRole("button", {
                name: "Send email code again",
                exact: true,
            })
            .click();
        const alert = page.locator("form").getByRole("alert");
        await expect(alert).toContainText(text);
        await expect(alert).not.toContainText("Something went wrong");
    });
}

test("a resend that ends the pending sign-up asks to reset the password", async ({
    page,
}) => {
    await pendingVerification(page);
    await page.route(
        "**/api/auth/browser/v1/auth/email/verify/resend",
        (route) =>
            route.fulfill({
                status: 401,
                json: {
                    status: 401,
                    data: { flows: [{ id: "login" }] },
                    meta: { is_authenticated: false },
                },
            }),
    );
    await page.goto("/app/");
    const resend = page.getByRole("button", {
        name: "Send email code again",
        exact: true,
    });
    await resend.click();
    await expect(page.locator("form").getByRole("alert")).toContainText(
        "No more codes can be sent. Reset your password to get a new code.",
    );
    await expect(resend).toBeDisabled();
});

test("a failed resend shows the server message and can be retried", async ({
    page,
}) => {
    await pendingVerification(page);
    await page.route(
        "**/api/auth/browser/v1/auth/email/verify/resend",
        (route) =>
            route.fulfill({
                status: 500,
                json: allauthErrorBody(500, "server_error", [
                    { message: "Mail is unavailable." },
                ]),
            }),
    );
    await page.goto("/app/");
    const resend = page.getByRole("button", {
        name: "Send email code again",
        exact: true,
    });
    await resend.click();
    await expect(page.locator("form").getByRole("alert")).toContainText(
        "Mail is unavailable.",
    );
    await expect(resend).toBeEnabled();
});

test("an unexplained 429 on sign-in offers a password reset", async ({
    page,
}) => {
    await mockApi(page, { anonymous: true });
    await page.route("**/api/auth/browser/v1/auth/login", (route) =>
        route.fulfill({ status: 429, json: { status: 429 } }),
    );
    await page.goto("/app/");
    await page.getByLabel("Email", { exact: true }).fill("owner@example.test");
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await page.locator("form").getByRole("button", { name: "Sign in" }).click();
    await expect(page.locator("form").getByRole("alert")).toContainText(
        "Too many attempts. Wait a few minutes and try again, or reset your password.",
    );
    await page
        .getByRole("button", { name: "Forgot password", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "Reset your password" }),
    ).toBeVisible();
});

test("an unexplained 429 on sign-up asks to wait", async ({ page }) => {
    await mockApi(page, { anonymous: true });
    await page.route("**/api/auth/browser/v1/auth/signup", (route) =>
        route.fulfill({ status: 429, json: { status: 429 } }),
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: "Create account", exact: true })
        .click();
    await page.getByLabel("Company name").fill("Smart Solar Energy");
    await page.getByLabel("Email").fill("owner@example.test");
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await page
        .locator("form")
        .getByRole("button", { name: "Create account", exact: true })
        .click();
    await expect(page.locator("form").getByRole("alert")).toContainText(
        "Too many attempts. Wait a few minutes and try again.",
    );
});

test("requires the second factor before opening the workspace", async ({
    page,
}) => {
    const account = await mockApi(page, { anonymous: true });
    await page.route("**/api/auth/browser/v1/auth/login", (route) =>
        route.fulfill({
            status: 401,
            json: {
                status: 401,
                data: { flows: [{ id: "mfa_authenticate", is_pending: true }] },
                meta: { is_authenticated: false },
            },
        }),
    );
    await page.route(
        "**/api/auth/browser/v1/auth/2fa/authenticate",
        (route) => {
            expect(route.request().postDataJSON()).toEqual({ code: "123456" });
            account.current = firstAccount;
            return route.fulfill({
                json: { status: 200, meta: { is_authenticated: true } },
            });
        },
    );
    await page.goto("/app/");
    await page.getByLabel("Email", { exact: true }).fill("owner@example.test");
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await page
        .getByRole("button", { name: "Sign in", exact: true })
        .last()
        .click();
    await expect(
        page.getByRole("heading", { name: "Two-step verification" }),
    ).toBeVisible();
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).not.toBeVisible();
    await page.getByLabel("Authenticator code or recovery code").fill("123456");
    await page.getByRole("button", { name: "Verify code" }).click();
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).toBeVisible();
});

test("sign in only follows the permitted admin return path", async ({
    page,
}) => {
    await mockApi(page, { anonymous: true, admin: true });
    await page.route("**/admin/", (route) =>
        route.fulfill({ contentType: "text/html", body: "<h1>Admin</h1>" }),
    );
    await page.goto("/app/?next=%2Fadmin%2F");
    await page.getByLabel("Email", { exact: true }).fill("owner@example.test");
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await page.locator("form").getByRole("button", { name: "Sign in" }).click();
    await expect(page.getByRole("heading", { name: "Admin" })).toBeVisible();
});

test("a console deep link survives sign in and the second factor", async ({
    page,
}) => {
    const account = await mockApi(page, { anonymous: true, admin: true });
    await page.route("**/api/auth/browser/v1/auth/login", (route) =>
        route.fulfill({
            status: 401,
            json: {
                status: 401,
                data: { flows: [{ id: "mfa_authenticate", is_pending: true }] },
                meta: { is_authenticated: false },
            },
        }),
    );
    await page.route(
        "**/api/auth/browser/v1/auth/2fa/authenticate",
        (route) => {
            account.current = accountWith(adminUser);
            return route.fulfill({
                json: { status: 200, meta: { is_authenticated: true } },
            });
        },
    );
    await page.route(/\/admin\/plants\/7\/\?tab=review$/, (route) =>
        route.fulfill({
            contentType: "text/html",
            body: "<h1>Plant review</h1>",
        }),
    );
    await page.goto("/app/?next=%2Fadmin%2Fplants%2F7%2F%3Ftab%3Dreview");
    await page.getByLabel("Email", { exact: true }).fill("owner@example.test");
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await page
        .getByRole("button", { name: "Sign in", exact: true })
        .last()
        .click();
    await page.getByLabel("Authenticator code or recovery code").fill("123456");
    await page.getByRole("button", { name: "Verify code" }).click();
    await expect(
        page.getByRole("heading", { name: "Plant review" }),
    ).toBeVisible();
    expect(new URL(page.url()).pathname).toBe("/admin/plants/7/");
});

for (const next of [
    "//evil.example/admin/",
    "/\\evil.example/admin/",
    "/admin/../app/w/",
    "/admin/%2e%2e/app/w/",
    "https://evil.example/admin/",
    "http://[::1/admin/",
    " /admin/plants/7/",
    "/admin/plants/7/\u2028",
    "/admin/plants\\7/",
    "/admin/plants/\t7/",
]) {
    test(`an administrator lands on the console overview for ${JSON.stringify(next)}`, async ({
        page,
    }) => {
        await mockApi(page, { admin: true });
        await page.route("**/admin/", (route) =>
            route.fulfill({
                contentType: "text/html",
                body: "<h1>Administration</h1>",
            }),
        );
        await page.goto(`/app/?next=${encodeURIComponent(next)}`);
        await expect(
            page.getByRole("heading", { name: "Administration" }),
        ).toBeVisible();
        expect(new URL(page.url()).pathname).toBe("/admin/");
    });
}

test("an administrator opens administration by default", async ({ page }) => {
    await mockApi(page, { admin: true });
    await page.route("**/admin/", (route) =>
        route.fulfill({
            contentType: "text/html",
            body: "<h1>Administration</h1>",
        }),
    );
    await page.goto("/app/");
    await expect(
        page.getByRole("heading", { name: "Administration" }),
    ).toBeVisible();
});

test("a platform administrator can return to the console from account settings", async ({
    page,
}) => {
    await mockApi(page, { admin: true });
    await page.route("**/admin/", (route) =>
        route.fulfill({
            contentType: "text/html",
            body: "<h1>Administration</h1>",
        }),
    );
    await page.goto("/app/account/");
    await expect(
        page.getByRole("heading", { name: "Account", exact: true }),
    ).toBeVisible();
    await expect(
        page.getByRole("combobox", { name: "Workspace", exact: true }),
    ).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Plants", exact: true }),
    ).toHaveCount(0);
    await page.getByRole("link", { name: "Pyracast console" }).click();
    await expect(
        page.getByRole("heading", { name: "Administration" }),
    ).toBeVisible();
});

test("a customer cannot enter administration through a return parameter", async ({
    page,
}) => {
    await mockApi(page);
    await page.goto("/app/?next=%2Fadmin%2F");
    await expect(page.getByRole("heading", { name: "Plants" })).toBeVisible();
    await expect(
        page.getByRole("link", { name: "Pyracast console" }),
    ).toHaveCount(0);
});

test("sign in ignores an external return path", async ({ page }) => {
    await mockApi(page, { anonymous: true });
    await page.goto("/app/?next=https%3A%2F%2Fevil.example%2F");
    await page.getByLabel("Email", { exact: true }).fill("owner@example.test");
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await page.locator("form").getByRole("button", { name: "Sign in" }).click();
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).toBeVisible();
    expect(new URL(page.url()).hostname).toBe("127.0.0.1");
});

test("a completed password reset returns to sign in", async ({ page }) => {
    await mockApi(page, { anonymous: true });
    await page.route("**/api/auth/browser/v1/auth/password/request", (route) =>
        route.fulfill({
            status: 401,
            json: {
                status: 401,
                data: {
                    flows: [{ id: "password_reset_by_code", is_pending: true }],
                },
                meta: { is_authenticated: false },
            },
        }),
    );
    await page.route(
        "**/api/auth/browser/v1/auth/password/reset",
        async (route) => {
            expect(route.request().postDataJSON()).toEqual({
                key: "123456",
                password: "Test-new-password-123!",
            });
            await route.fulfill({
                status: 401,
                json: {
                    status: 401,
                    meta: { is_authenticated: false },
                    data: { flows: [{ id: "login" }] },
                },
            });
        },
    );
    await page.goto("/app/");
    await page.getByRole("button", { name: "Forgot password" }).click();
    await page.getByLabel("Email", { exact: true }).fill("owner@example.test");
    await page.getByRole("button", { name: "Send email code" }).click();
    await expect(
        page.getByRole("heading", { name: "Choose a new password" }),
    ).toBeVisible();
    await expect(
        page.getByText(
            "If a code reached owner@example.test, enter it and choose a new password.",
            { exact: true },
        ),
    ).toBeVisible();
    await page.getByLabel("Email code").fill("123456");
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-new-password-123!");
    await page
        .getByRole("button", { name: "Reset password", exact: true })
        .click();
    await expect(
        page.getByText("Password reset. Sign in with your new password."),
    ).toBeVisible();
});

test("account access reflows on a narrow screen without accessibility violations", async ({
    page,
}) => {
    await page.setViewportSize({ width: 320, height: 740 });
    await mockApi(page, { anonymous: true });
    await page.goto("/app/");
    await page
        .getByRole("button", { name: "Create account", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "Create account" }),
    ).toBeVisible();
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        ),
    ).toBe(true);
    expect(await accessibilityViolations(page)).toEqual([]);
});

test("a verification answered with a refusal that is not allauth's does not report the email verified", async ({
    page,
}) => {
    await pendingVerification(page);
    await page.route("**/api/auth/browser/v1/auth/email/verify", (route) =>
        route.fulfill({ status: 401, json: { detail: "Unauthorized" } }),
    );
    await page.goto("/app/");
    await page.getByLabel("Email code").fill("123456");
    await page
        .getByRole("button", { name: "Verify email", exact: true })
        .click();
    await expect(
        page.getByText("Something went wrong. Try again.", {
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        page.getByText("Email verified. You can sign in now."),
    ).toHaveCount(0);
    await expect(page.getByLabel("Email code")).toBeVisible();
});

for (const [next, target] of [
    ["/admin/plants/7/?tab=review", "/admin/plants/7/"],
    ["//evil.example/admin/", "/admin/"],
] as const) {
    test(`an administrator's request for the console is sent to ${target} for ${JSON.stringify(next)}`, async ({
        page,
    }) => {
        await mockApi(page, { admin: true });
        const requested: string[] = [];
        await page.route("**/admin/**", (route) => {
            requested.push(new URL(route.request().url()).pathname);
            return route.abort();
        });
        await page.goto(`/app/?next=${encodeURIComponent(next)}`);
        await expect.poll(() => requested).toEqual([target]);
    });
}

test("a workspace administrator can read and accept the current terms on a phone", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await mockApi(page);
    let version: string | null = "2026-12-26";
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow(
                    { id: 1, name: "Sunfield Energy", role: "admin" },
                    { terms_to_accept: version },
                ),
            ]),
        }),
    );
    await page.route("**/api/tenants/1/terms/", async (route) => {
        expect(route.request().method()).toBe("POST");
        expect(route.request().postDataJSON()).toEqual({ version });
        version = null;
        await route.fulfill({ status: 204 });
    });
    await page.goto("/app/w/1/");
    const notice = page.getByRole("region", {
        name: "The new terms of use limit our liability and change the data processing rules.",
    });
    await expect(notice.getByRole("link", { name: "Read" })).toHaveAttribute(
        "href",
        "/terms/",
    );
    await expect(notice.locator("time")).toHaveAttribute(
        "datetime",
        "2026-12-26",
    );
    await expect(notice.locator("time")).toContainText("2026");
    await notice.getByRole("button", { name: "Accept" }).click();
    await expect(notice).toBeHidden();
});

test("anonymous sign-in and signup views fire zero 401 probes and keep passkey & email login working", async ({
    page,
}) => {
    await mockApi(page, { anonymous: true });
    await page.route("**/api/auth/browser/v1/config", (route) =>
        route.fulfill({
            json: {
                status: 200,
                data: {
                    socialaccount: { providers: [{ id: "google" }] },
                    mfa: { passkey_login_enabled: true },
                },
            },
        }),
    );
    await page.route("**/api/session/language/", (route) =>
        route.fulfill({
            json: {
                user: null,
                csrf_token: "anonymous-token",
                language: "tr",
            },
        }),
    );
    await page.route("**/api/auth/browser/v1/auth/webauthn/login*", (route) =>
        route.fulfill({
            json: {
                status: 200,
                data: { request_options: { publicKey: { challenge: "AQI" } } },
            },
        }),
    );
    const probes: string[] = [];
    const statuses401: string[] = [];
    const consoleErrors: string[] = [];
    page.on("request", (req) => {
        if (req.url().includes("/api/auth/browser/v1/auth/session"))
            probes.push(`${req.method()} ${req.url()}`);
    });
    page.on("response", (res) => {
        if (res.status() === 401) statuses401.push(res.url());
    });
    page.on("console", (msg) => {
        if (msg.type() === "error") consoleErrors.push(msg.text());
    });

    for (const url of [
        "/app/",
        "/app/?signup=1&language=tr",
        "/app/?next=/admin/",
    ]) {
        await page.goto(url);
        await expect(page.locator("h1")).toBeVisible();
    }
    expect(probes).toEqual([]);
    expect(statuses401).toEqual([]);
    expect(consoleErrors).toEqual([]);

    // Passkey button renders from config and appears above the email divider on sign-in.
    await page.goto("/app/");
    const passkeyBtn = page.getByRole("button", {
        name: "Sign in with a passkey",
        exact: true,
    });
    await expect(passkeyBtn).toBeVisible();
    const divider = page.locator(".auth-divider");
    await expect(divider).toBeVisible();
    expect((await passkeyBtn.boundingBox())!.y).toBeLessThan(
        (await divider.boundingBox())!.y,
    );

    // Email sign-in still succeeds after zero anonymous 401 probes.
    await page.getByLabel("Email", { exact: true }).fill("owner@example.test");
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await page
        .locator("form")
        .getByRole("button", { name: "Sign in", exact: true })
        .click();
    await expect(page).toHaveURL(/\/app\/w\//);
});

test("auth screens keep inline password toggle, live 0/15 counter, above-fold forgot link, titles, heading order and ?plant chip", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await mockApi(page, { anonymous: true });
    await page.goto("/app/");
    await expect(page).toHaveTitle("Sign in | Pyracast");

    // Heading order: visible H1, zero H2 before H1.
    const headings = await page.locator("h1, h2").evaluateAll((els) =>
        els.map((e) => ({
            tag: e.tagName,
            visible: (e as HTMLElement).offsetParent !== null,
        })),
    );
    expect(headings[0]).toEqual({ tag: "H1", visible: true });

    // Forgot password stays above the 900px viewport fold on desktop.
    const forgotBtn = page.getByRole("button", { name: "Forgot password" });
    await expect(forgotBtn).toBeVisible();
    const forgotBox = (await forgotBtn.boundingBox())!;
    expect(forgotBox.y + forgotBox.height).toBeLessThanOrEqual(900);

    // Inline Show password button sits beside input without overlapping it and toggles type.
    const pwInput = page.getByLabel("Password", { exact: true });
    const pwToggle = page.getByRole("button", { name: "Show password" });
    const inBox = (await pwInput.boundingBox())!;
    const togBox = (await pwToggle.boundingBox())!;
    expect(inBox.x + inBox.width).toBeLessThanOrEqual(togBox.x + 1);
    await expect(pwInput).toHaveAttribute("type", "password");
    await pwToggle.click();
    await expect(pwInput).toHaveAttribute("type", "text");
    await expect(
        page.getByRole("button", { name: "Hide password" }),
    ).toBeVisible();

    // Direct ?plant=<validEIC> in a fresh tab shows confirmation chip, live 0/15 counter, and signup title.
    await page.goto("/app/?signup=1&plant=40W0000000123055");
    await expect(page).toHaveTitle("Create account | Pyracast");
    const chip = page.locator(".auth-chip");
    await expect(chip).toBeVisible();
    await expect(chip).toContainText("40W0000000123055");

    const counter = page.locator(".pw-count");
    await expect(counter).toHaveText("0/15");
    const regPw = page.getByLabel("Password", { exact: true });
    await regPw.fill("short");
    await expect(counter).toHaveText("5/15");
    await expect(counter).not.toHaveAttribute("data-met", "");
    await regPw.fill("long-enough-15+");
    await expect(counter).toHaveText("15/15");
    await expect(counter).toHaveAttribute("data-met", "");

    // Switching ?plant= to a different EIC drops any stale plant name across reloads.
    await page.evaluate(() => {
        sessionStorage.setItem("pyracast.chosenPlant", "40W0000000123047");
        sessionStorage.setItem("pyracast.chosenPlantName", "Old Plant");
    });
    await page.goto("/app/?signup=1&plant=40W0000000123055");
    await expect(page.locator(".auth-chip")).toContainText("40W0000000123055");
    await expect(page.locator(".auth-chip")).not.toContainText("Old Plant");
    await page.reload();
    await expect(page.locator(".auth-chip")).toContainText("40W0000000123055");
    await expect(page.locator(".auth-chip")).not.toContainText("Old Plant");

    // An address that names no plant, or no valid one, outranks an earlier choice.
    for (const plant of ["", "40W0000000123056"]) {
        await page.evaluate(() => {
            sessionStorage.setItem("pyracast.chosenPlant", "40W0000000123047");
            sessionStorage.setItem("pyracast.chosenPlantName", "Old Plant");
        });
        await page.goto(`/app/?signup=1&plant=${plant}`);
        await expect(page.locator("form").first()).toBeVisible();
        await expect(page.locator(".auth-chip")).toHaveCount(0);
        expect(
            await page.evaluate(() =>
                Object.keys(sessionStorage).filter((key) =>
                    key.startsWith("pyracast.chosenPlant"),
                ),
            ),
        ).toEqual([]);
    }

    // Invalid check-digit EIC is ignored cleanly on a fresh tab.
    await page.evaluate(() => sessionStorage.clear());
    await page.goto("/app/?signup=1&plant=40W0000000123056");
    await expect(page.locator(".auth-chip")).toHaveCount(0);
});

test("pending verification survives failed exit and recovers in a second tab", async ({
    page,
    context,
}) => {
    await mockApi(page, { anonymous: true });
    let pending = false;
    await page.route("**/api/auth/browser/v1/auth/signup", (route) => {
        pending = true;
        return route.fulfill({
            status: 401,
            json: {
                status: 401,
                data: { flows: [{ id: "verify_email", is_pending: true }] },
                meta: { is_authenticated: false },
            },
        });
    });
    await page.route("**/api/auth/browser/v1/auth/session", (route) => {
        if (route.request().method() === "DELETE") {
            return route.fulfill({
                status: 503,
                json: errorBody("busy", "Try again in a moment."),
            });
        }
        return route.fulfill({
            status: 401,
            json: {
                status: 401,
                data: {
                    flows: pending
                        ? [{ id: "verify_email", is_pending: true }]
                        : [],
                },
                meta: { is_authenticated: false },
            },
        });
    });
    await page.goto("/app/?signup=1");
    await page.getByLabel("Company name").fill("Smart Solar Energy");
    await page.getByLabel("Email", { exact: true }).fill("owner@example.test");
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await page
        .locator("form")
        .getByRole("button", { name: "Create account", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "Verify your email", exact: true }),
    ).toBeVisible();

    // A failed exit keeps pendingAuth so reload still recovers the stage.
    await page
        .getByRole("button", { name: "Use a different address", exact: true })
        .click();
    await expect(page.getByRole("main").getByRole("alert")).toContainText(
        "Could not end this step",
    );
    await page.reload();
    await expect(
        page.getByRole("heading", { name: "Verify your email", exact: true }),
    ).toBeVisible();

    // A fresh independent tab in the same browser context also recovers the pending stage.
    const tab2 = await context.newPage();
    await mockApi(tab2, { anonymous: true });
    await tab2.route("**/api/auth/browser/v1/auth/session", (route) =>
        route.fulfill({
            status: 401,
            json: {
                status: 401,
                data: { flows: [{ id: "verify_email", is_pending: true }] },
                meta: { is_authenticated: false },
            },
        }),
    );
    await tab2.goto("/app/");
    await expect(
        tab2.getByRole("heading", { name: "Verify your email", exact: true }),
    ).toBeVisible();
    await tab2.close();
});

test("sign-in screen holds zero CLS when options arrive after session and preloads no public motion stylesheet", async ({
    page,
    request,
}) => {
    const appHtml = await (await request.get("/app/")).text();
    expect(appHtml).not.toContain("/solar/motion.css");
    expect(appHtml).not.toContain("/solar/dm.woff2");
    const homeHtml = await (await request.get("/")).text();
    expect(homeHtml).toContain("/solar/motion.css");

    await mockApi(page, { anonymous: true });
    await page.route("**/api/auth/browser/v1/auth/webauthn/login*", (route) =>
        route.fulfill({
            json: {
                status: 200,
                data: { request_options: { publicKey: { challenge: "AQI" } } },
            },
        }),
    );

    let sessionSettled = Promise.withResolvers<void>();
    let releaseConfig = Promise.withResolvers<void>();
    await page.route("**/api/session/", async (route) => {
        await route.fallback();
        sessionSettled.resolve();
    });
    await page.route("**/api/auth/browser/v1/config", async (route) => {
        await releaseConfig.promise;
        await route.fulfill({
            json: {
                status: 200,
                data: {
                    socialaccount: {
                        providers: [{ id: "google" }, { id: "microsoft" }],
                    },
                    mfa: { passkey_login_enabled: true },
                },
            },
        });
    });
    await page.addInitScript(() => {
        const w = window as unknown as { __cls?: number };
        w.__cls = 0;
        new PerformanceObserver((list) => {
            for (const entry of list.getEntries()) {
                const shift = entry as PerformanceEntry & {
                    value: number;
                    hadRecentInput: boolean;
                };
                if (!shift.hadRecentInput)
                    w.__cls = (w.__cls ?? 0) + shift.value;
            }
        }).observe({ type: "layout-shift", buffered: true });
    });

    for (const viewport of [
        { width: 1440, height: 900 },
        { width: 390, height: 844 },
    ]) {
        sessionSettled = Promise.withResolvers<void>();
        releaseConfig = Promise.withResolvers<void>();
        await page.setViewportSize(viewport);
        const nav = page.goto("/app/");
        await sessionSettled.promise;
        // Let the post-session render pass commit before releasing sign-in options.
        await page.evaluate(
            () =>
                new Promise<void>((resolve) =>
                    requestAnimationFrame(() =>
                        requestAnimationFrame(() => resolve()),
                    ),
                ),
        );
        releaseConfig.resolve();
        await nav;
        await expect(
            page.getByRole("button", { name: "Sign in with Google" }),
        ).toBeVisible();
        await expect(
            page.getByRole("button", {
                name: "Sign in with a passkey",
                exact: true,
            }),
        ).toBeVisible();
        await page.evaluate(
            () =>
                new Promise<void>((resolve) =>
                    requestAnimationFrame(() =>
                        requestAnimationFrame(() => resolve()),
                    ),
                ),
        );
        const cls = await page.evaluate(
            () => (window as unknown as { __cls?: number }).__cls ?? -1,
        );
        expect(cls, `CLS at ${viewport.width}x${viewport.height}`).toBe(0);
        await expect(
            page.locator('link[href^="/solar/motion.css"]'),
        ).toHaveCount(0);
    }

    // Mobile responsive padding keeps the 360px sign-in screen compact (media query not overridden).
    await page.setViewportSize({ width: 360, height: 740 });
    const topPadding = await page
        .locator(".auth-page")
        .evaluate((el) => parseFloat(getComputedStyle(el).paddingTop));
    expect(topPadding).toBeLessThanOrEqual(16);
});

test("a late probe completion with pending options never unmounts or clears an already visible sign-in form", async ({
    page,
}) => {
    await mockApi(page, { anonymous: true });
    const probeGate = Promise.withResolvers<void>();
    const configGate = Promise.withResolvers<void>();
    await page.route("**/api/auth/browser/v1/auth/session", async (route) => {
        await probeGate.promise;
        await route.fulfill({
            status: 401,
            json: {
                status: 401,
                data: { flows: [] },
                meta: { is_authenticated: false },
            },
        });
    });
    await page.route("**/api/auth/browser/v1/config", async (route) => {
        await configGate.promise;
        await route.fulfill({
            json: {
                status: 200,
                data: {
                    socialaccount: { providers: [{ id: "google" }] },
                    mfa: { passkey_login_enabled: false },
                },
            },
        });
    });

    await page.goto("/app/?social_callback=1&error=denied");
    const email = page.getByLabel("Email", { exact: true });
    await expect(email).toBeVisible();
    await email.fill("operator@example.test");
    await email.focus();

    probeGate.resolve();
    await expect(
        page.getByText("Signing in with Google or Microsoft did not complete."),
    ).toBeVisible();
    await expect(email).toHaveValue("operator@example.test");
    expect(await email.evaluate((el) => document.activeElement === el)).toBe(
        true,
    );

    configGate.resolve();
    await expect(
        page.getByRole("button", { name: "Sign in with Google" }),
    ).toBeVisible();
    await expect(email).toHaveValue("operator@example.test");
});

test("sign-up uses DM Sans, shows time-free onboarding steps at 390px and 1440px, and preserves legal text and link", async ({
    page,
    baseURL,
}) => {
    const inventedTimePattern =
        /\b\d+\s*(?:dk|dakika|saat|gün|hafta|min|minute|minutes|hour|hours|day|days|week|weeks)\b|\b\d{1,2}:\d{2}\b/i;

    for (const { lang, termsHref, expectedAcceptTerms, heading } of [
        {
            lang: "tr",
            termsHref: "/tr/terms/",
            expectedAcceptTerms: trCore.Auth.acceptTerms.replace(
                /<\/?terms>/g,
                "",
            ),
            heading: "İlk tahmine kadar adımlar",
        },
        {
            lang: "en",
            termsHref: "/terms/",
            expectedAcceptTerms: enCore.Auth.acceptTerms.replace(
                /<\/?terms>/g,
                "",
            ),
            heading: "Before your first forecast",
        },
    ] as const) {
        await page
            .context()
            .addCookies([
                { name: "pyracast_language", value: lang, url: baseURL! },
            ]);
        await mockApi(page, { anonymous: true });

        for (const viewport of [
            { width: 390, height: 844 },
            { width: 1440, height: 900 },
        ]) {
            await page.setViewportSize(viewport);
            await page.goto("/app/?signup=1");
            // The launch card shares .auth-page and leaves once the form is ready.
            const story = page.locator(".auth-story");
            await expect(
                story.getByRole("heading", { name: heading, exact: true }),
            ).toBeVisible();
            await page.evaluate(() => document.fonts.ready);

            const fontFamily = await page
                .locator(".auth-page")
                .evaluate((el) => getComputedStyle(el).fontFamily);
            expect(fontFamily).toMatch(/\bDM\b/);

            const steps = story.locator(".auth-steps li");
            await expect(steps).toHaveCount(4);
            await expect(steps.nth(2)).toHaveText(
                lang === "tr"
                    ? "Pyracast santral kaydınızı onaylar"
                    : "Pyracast approves your plant",
            );
            const stepsText = await story.innerText();
            expect(stepsText).not.toMatch(inventedTimePattern);

            // Steps sit beside the form on desktop and above it at 390px without overflowing.
            const storyBox = (await story.boundingBox())!;
            const formBox = (await page
                .locator(".auth-form-panel")
                .boundingBox())!;
            if (viewport.width === 1440) {
                expect(storyBox.x + storyBox.width).toBeLessThanOrEqual(
                    formBox.x + 1,
                );
            } else {
                expect(storyBox.y + storyBox.height).toBeLessThanOrEqual(
                    formBox.y + 1,
                );
            }

            // Rendered legal line matches core.json byte for byte and keeps its Terms link.
            const termsLink = page
                .locator("form")
                .locator(`a[href="${termsHref}"]`);
            await expect(termsLink).toBeVisible();
            const legalParagraph = termsLink.locator("xpath=ancestor::p[1]");
            await expect(legalParagraph).toHaveText(expectedAcceptTerms);
        }
    }
});

test("signed-in app workspace does not preload or download DM Sans", async ({
    page,
}) => {
    const fontRequests: string[] = [];
    page.on("request", (req) => {
        if (req.url().includes("/solar/dm.woff2")) fontRequests.push(req.url());
    });
    await mockApi(page, { anonymous: false });
    await page.goto("/app/");
    await page.waitForLoadState("networkidle");
    await page.evaluate(() => document.fonts.ready);
    expect(fontRequests).toEqual([]);
});

import { readFile } from "node:fs/promises";
import { expect, test, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import jsQR from "jsqr";
import { PNG } from "pngjs";
import {
    accountWith,
    mockApi,
    paged,
    sessionIdentity,
    user,
    tenantRow,
} from "./support/workspace";
import { allauthErrorBody, errorBody } from "./support/errors";

const secret = "JBSWY3DPEHPK3PXP";
const provisioningUri = `otpauth://totp/Pyracast:solar%40example.test?secret=${secret}&issuer=Pyracast`;
const authenticatorsPath = "/api/auth/browser/v1/account/authenticators";
const askAuthenticator = {
    status: 401,
    json: {
        status: 401,
        meta: { is_authenticated: true },
        data: { flows: [{ id: "mfa_reauthenticate" }] },
        errors: [
            {
                code: "mfa_reauthentication_required",
                message: "Enter your authenticator code or a recovery code.",
            },
        ],
    },
};
const askPassword = {
    status: 401,
    json: {
        status: 401,
        meta: { is_authenticated: true },
        data: { flows: [{ id: "reauthenticate" }] },
    },
};

async function mockTwoFactor(
    page: Page,
    { enabled = false, admin = false, viewer = false } = {},
) {
    const account = await mockApi(page, { admin });
    if (viewer)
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
    const state = {
        account,
        enabled,
        setupRequests: 0,
        activations: [] as string[],
        removals: 0,
        recoveryRequests: [] as string[],
        recoveryCodes: ["10000001", "10000002", "10000003"],
    };
    await page.route(`**${authenticatorsPath}/**`, async (route) => {
        expect(route.request().headers()["x-csrftoken"]).toBe("signed-token");
        const path = new URL(route.request().url()).pathname;
        const method = route.request().method();
        if (path.endsWith("/totp")) {
            if (method === "GET") {
                state.setupRequests += 1;
                await route.fulfill({
                    status: 404,
                    json: {
                        status: 404,
                        meta: { secret, totp_url: provisioningUri },
                    },
                });
            } else if (method === "POST") {
                state.activations.push(route.request().postDataJSON().code);
                state.enabled = true;
                await route.fulfill({
                    json: {
                        status: 200,
                        data: { type: "totp", created_at: 1767225600 },
                        meta: { recovery_codes: state.recoveryCodes },
                    },
                });
            } else if (method === "DELETE") {
                state.removals += 1;
                state.enabled = false;
                await route.fulfill({ json: { status: 200 } });
            } else throw new Error(`Unexpected TOTP method: ${method}`);
        } else if (path.endsWith("/recovery-codes")) {
            state.recoveryRequests.push(method);
            if (method !== "POST")
                throw new Error(`Unexpected recovery-code method: ${method}`);
            state.recoveryCodes = ["20000001", "20000002", "20000003"];
            await route.fulfill({
                json: {
                    status: 200,
                    data: { unused_codes: state.recoveryCodes },
                },
            });
        } else throw new Error(`Unexpected authenticator endpoint: ${path}`);
    });
    await page.route(`**${authenticatorsPath}`, (route) =>
        route.fulfill({
            json: {
                status: 200,
                data: state.enabled
                    ? [
                          {
                              type: "totp",
                              created_at: 1767225600,
                              last_used_at: null,
                          },
                          {
                              type: "recovery_codes",
                              unused_code_count: 3,
                              total_code_count: 3,
                          },
                      ]
                    : [],
            },
        }),
    );
    return state;
}

async function openSettings(page: Page) {
    await page.goto("/app/w/");
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).toBeVisible();
    await page.getByRole("button", { name: "Account" }).click();
}

function twoFactorPanel(page: Page) {
    return page.locator("section").filter({
        has: page.getByRole("heading", {
            name: "Two-step verification",
            exact: true,
        }),
    });
}

test("two-step verification refuses a malformed authenticator type", async ({
    page,
}) => {
    await mockTwoFactor(page);
    await page.route(`**${authenticatorsPath}`, (route) =>
        route.fulfill({ json: { status: 200, data: [{ type: 7 }] } }),
    );
    await page.goto("/app/account/");
    const panel = twoFactorPanel(page);
    await expect(panel.getByRole("alert")).toHaveText(
        "Something went wrong. Try again.",
    );
    await expect(
        panel.getByRole("button", { name: "Set up authenticator" }),
    ).toHaveCount(0);
});

async function replaceCodes(page: Page) {
    const panel = twoFactorPanel(page);
    await panel
        .getByRole("button", { name: "Replace recovery codes", exact: true })
        .click();
    await panel
        .getByRole("button", { name: "Replace codes", exact: true })
        .click();
}

test("a viewer enrolls with one code and receives the recovery codes with the activation", async ({
    page,
    baseURL,
}) => {
    const state = await mockTwoFactor(page, { viewer: true });
    const leakedRequests: string[] = [];
    page.on("request", (request) => {
        const url = new URL(request.url());
        if (
            url.origin !== new URL(baseURL!).origin &&
            (request.url().includes(secret) ||
                request.url().includes("otpauth"))
        )
            leakedRequests.push(request.url());
    });
    await openSettings(page);
    await expect(
        page.getByRole("button", { name: "Replace recovery codes" }),
    ).not.toBeVisible();
    await page.getByRole("button", { name: "Set up authenticator" }).click();
    const qr = page.getByRole("img", { name: /QR/i });
    await expect(qr).toBeVisible();
    const png = PNG.sync.read(await qr.screenshot());
    expect(
        jsQR(new Uint8ClampedArray(png.data), png.width, png.height)?.data,
    ).toBe(provisioningUri);
    await page.getByText("Show setup key", { exact: true }).click();
    await expect(page.getByText(secret, { exact: true })).toBeVisible();
    await expect(
        twoFactorPanel(page).getByText("Enabled", { exact: true }),
    ).not.toBeVisible();
    await page.getByLabel("Authenticator code", { exact: true }).fill("012345");
    await page.getByRole("button", { name: "Activate authenticator" }).click();
    await expect(
        page.getByRole("heading", { name: "Save your recovery codes" }),
    ).toBeVisible();
    await expect(page.getByText("10000001", { exact: true })).toBeVisible();
    await expect(
        twoFactorPanel(page).getByText(/Other devices were signed out/),
    ).toBeVisible();
    expect(state.activations).toEqual(["012345"]);
    expect(state.recoveryRequests).toEqual([]);
    await expect(qr).not.toBeVisible();
    await expect(page.getByText(secret, { exact: true })).not.toBeVisible();
    expect(leakedRequests).toEqual([]);
    expect(
        await page.evaluate(() =>
            JSON.stringify({ ...localStorage, ...sessionStorage }),
        ),
    ).not.toContain(secret);
    await page
        .getByRole("button", { name: "I have saved my codes", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "Save your recovery codes" }),
    ).toHaveCount(0);
    await expect(twoFactorPanel(page).getByRole("status")).toHaveCount(0);
    await expect(
        page.getByRole("heading", {
            name: "Two-step verification",
            exact: true,
        }),
    ).toBeFocused();
    await page.reload();
    await page.getByRole("button", { name: "Account" }).click();
    await expect(
        page.getByRole("button", { name: "Set up authenticator" }),
    ).not.toBeVisible();
    await expect(page.getByText("10000001", { exact: true })).not.toBeVisible();
    expect(state.setupRequests).toBe(1);
});

test("failed enrollment retains the key and a corrected code can be submitted", async ({
    page,
}) => {
    const state = await mockTwoFactor(page);
    let attempts = 0;
    await page.route(`**${authenticatorsPath}/totp`, async (route) => {
        if (route.request().method() === "GET") return route.fallback();
        attempts += 1;
        if (attempts === 1)
            return route.fulfill({
                status: 400,
                json: allauthErrorBody(400, "invalid_request", [
                    {
                        code: "invalid",
                        param: "code",
                        message: "Invalid code.",
                    },
                ]),
            });
        return route.fallback();
    });
    await openSettings(page);
    await page.getByRole("button", { name: "Set up authenticator" }).click();
    await page.getByText("Show setup key", { exact: true }).click();
    await page.getByLabel("Authenticator code", { exact: true }).fill("000000");
    await page.getByRole("button", { name: "Activate authenticator" }).click();
    await expect(
        page.getByRole("alert").filter({ hasText: "Invalid code." }),
    ).toBeVisible();
    await expect(page.getByText(secret, { exact: true })).toBeVisible();
    await page.getByLabel("Authenticator code", { exact: true }).fill("012345");
    await page.getByRole("button", { name: "Activate authenticator" }).click();
    await expect(
        page.getByRole("heading", { name: "Save your recovery codes" }),
    ).toBeVisible();
    expect(state.activations).toEqual(["012345"]);
});

test("cancelling setup clears the provisioning key without enabling MFA", async ({
    page,
}) => {
    const state = await mockTwoFactor(page);
    await openSettings(page);
    await page.getByRole("button", { name: "Set up authenticator" }).click();
    await page.getByText("Show setup key", { exact: true }).click();
    await expect(page.getByText(secret, { exact: true })).toBeVisible();
    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(page.getByText(secret, { exact: true })).not.toBeVisible();
    await expect(page.getByRole("img", { name: /QR/i })).not.toBeVisible();
    await expect(
        page.getByRole("button", { name: "Set up authenticator" }),
    ).toBeVisible();
    expect(state.activations).toEqual([]);
});

test("an authenticator read refused for a renewed session key is read again after the session read", async ({
    page,
}) => {
    const state = await mockTwoFactor(page);
    const reads: string[] = [];
    await page.route("**/api/session/", (route) => {
        if (reads.includes("refused")) reads.push("session");
        return route.fallback();
    });
    await page.route(`**${authenticatorsPath}`, (route) => {
        if (reads.includes("session")) {
            reads.push("answered");
            return route.fallback();
        }
        reads.push("refused");
        return route.fulfill({
            status: 409,
            json: errorBody("session_changed", "The session changed."),
        });
    });
    await openSettings(page);
    const setup = page.getByRole("button", { name: "Set up authenticator" });
    await expect(setup).toBeVisible();
    await expect(twoFactorPanel(page).getByRole("alert")).toHaveCount(0);
    expect(reads[0]).toBe("refused");
    expect(reads).toContain("answered");
    expect(reads.indexOf("session")).toBeLessThan(reads.indexOf("answered"));
    await setup.click();
    await page.getByText("Show setup key", { exact: true }).click();
    await expect(page.getByText(secret, { exact: true })).toBeVisible();
    expect(state.setupRequests).toBe(1);
});

test("activation prevents duplicate submissions while the server is responding", async ({
    page,
}) => {
    await mockTwoFactor(page);
    let release: () => void = () => {};
    const responseReady = new Promise<void>((resolve) => {
        release = resolve;
    });
    let submissions = 0;
    await page.route(`**${authenticatorsPath}/totp`, async (route) => {
        if (route.request().method() !== "POST") return route.fallback();
        submissions += 1;
        await responseReady;
        await route.fallback();
    });
    await openSettings(page);
    await page.getByRole("button", { name: "Set up authenticator" }).click();
    await page.getByLabel("Authenticator code", { exact: true }).fill("012345");
    const activate = page.getByRole("button", {
        name: "Activate authenticator",
    });
    await activate.evaluate((button) => {
        (button as HTMLButtonElement).click();
        (button as HTMLButtonElement).click();
    });
    await expect(
        page.getByRole("button", { name: "Verifying…" }),
    ).toBeDisabled();
    release();
    await expect(
        page.getByRole("heading", { name: "Save your recovery codes" }),
    ).toBeVisible();
    expect(submissions).toBe(1);
});

test("MFA setup and recovery codes remain accessible on desktop and a 320px screen", async ({
    page,
}, testInfo) => {
    await mockTwoFactor(page);
    await openSettings(page);
    await page.getByRole("button", { name: "Set up authenticator" }).click();
    for (const width of [1440, 320]) {
        await page.setViewportSize({ width, height: 900 });
        await expect(page.getByRole("img", { name: /QR/i })).toBeVisible();
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= window.innerWidth,
            ),
        ).toBe(true);
        expect(await accessibilityViolations(page)).toEqual([]);
        await page.screenshot({
            path: testInfo.outputPath(`mfa-setup-${width}.png`),
            fullPage: true,
        });
    }
    await page.getByLabel("Authenticator code", { exact: true }).fill("012345");
    await page.getByRole("button", { name: "Activate authenticator" }).click();
    await expect(page.getByText("10000001", { exact: true })).toBeVisible();
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        ),
    ).toBe(true);
    expect(await accessibilityViolations(page)).toEqual([]);
    await page.screenshot({
        path: testInfo.outputPath("mfa-recovery-320.png"),
        fullPage: true,
    });
});

for (const [unused, warning] of [
    [0, "No recovery codes left. Create new ones."],
    [2, "Only a few recovery codes remain."],
] as const) {
    test(`an authenticator with ${unused} unused recovery codes says what to do`, async ({
        page,
    }) => {
        await mockTwoFactor(page, { enabled: true });
        await page.route(`**${authenticatorsPath}`, (route) =>
            route.fulfill({
                json: {
                    status: 200,
                    data: [
                        {
                            type: "totp",
                            created_at: 1767225600,
                            last_used_at: null,
                        },
                        {
                            type: "recovery_codes",
                            unused_code_count: unused,
                            total_code_count: 10,
                        },
                    ],
                },
            }),
        );
        await openSettings(page);
        await expect(twoFactorPanel(page).getByRole("status")).toHaveText(
            warning,
        );
    });
}

test("an enabled authenticator shows its facts and replaces codes only after confirmation", async ({
    page,
}) => {
    const state = await mockTwoFactor(page, { enabled: true });
    await openSettings(page);
    const panel = twoFactorPanel(page);
    await expect(
        panel.getByText("3 of 3 recovery codes unused."),
    ).toBeVisible();
    await expect(panel.getByText(/Added on/)).toBeVisible();
    await expect(panel.getByText(/Not used to sign in yet/)).toBeVisible();
    await expect(
        panel.getByRole("button", { name: "Show recovery codes" }),
    ).toHaveCount(0);
    await panel
        .getByRole("button", { name: "Replace recovery codes", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "Replace recovery codes?" }),
    ).toBeVisible();
    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    expect(state.recoveryRequests).toEqual([]);
    await replaceCodes(page);
    await expect(page.getByText("20000001", { exact: true })).toBeVisible();
    expect(state.recoveryRequests).toEqual(["POST"]);
    await page
        .getByRole("button", { name: "I have saved my codes", exact: true })
        .click();
    await expect(page.getByText("20000001", { exact: true })).not.toBeVisible();
    await page.reload();
    await page.getByRole("button", { name: "Account" }).click();
    await expect(page.getByText("20000001", { exact: true })).not.toBeVisible();
    expect(
        await page.evaluate(() =>
            JSON.stringify({ ...localStorage, ...sessionStorage }),
        ),
    ).not.toContain("20000001");
});

test("an account without recovery codes generates them", async ({ page }) => {
    await mockTwoFactor(page, { enabled: true });
    await page.route(`**${authenticatorsPath}`, (route) =>
        route.fulfill({ json: { status: 200, data: [{ type: "totp" }] } }),
    );
    await openSettings(page);
    await expect(
        twoFactorPanel(page).getByRole("button", {
            name: "Generate recovery codes",
            exact: true,
        }),
    ).toBeVisible();
});

test("removing an optional authenticator requires confirmation and cancellation preserves it", async ({
    page,
}) => {
    const state = await mockTwoFactor(page, { enabled: true, viewer: true });
    await openSettings(page);
    await page
        .getByRole("button", { name: "Remove authenticator app", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "Remove authenticator app?" }),
    ).toBeVisible();
    expect(state.removals).toBe(0);
    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    await page
        .getByRole("button", { name: "Remove authenticator app", exact: true })
        .click();
    await page
        .getByRole("button", { name: "Remove authenticator app", exact: true })
        .click();
    await expect(
        page.getByRole("button", { name: "Set up authenticator" }),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Replace recovery codes" }),
    ).not.toBeVisible();
    expect(state.removals).toBe(1);
});

test("removing the authenticator resumes once after the authenticator confirms", async ({
    page,
}) => {
    const state = await mockTwoFactor(page, { enabled: true });
    let verified = false;
    let attempts = 0;
    await page.route(`**${authenticatorsPath}/totp`, (route) => {
        attempts += 1;
        return verified ? route.fallback() : route.fulfill(askAuthenticator);
    });
    await page.route(
        "**/api/auth/browser/v1/auth/2fa/reauthenticate",
        (route) => {
            verified = true;
            return route.fulfill({ json: { status: 200 } });
        },
    );
    await openSettings(page);
    const panel = twoFactorPanel(page);
    const remove = panel.getByRole("button", {
        name: "Remove authenticator app",
        exact: true,
    });
    await remove.click();
    await remove.click();
    await panel
        .getByLabel("Authenticator code or recovery code")
        .fill("012345");
    await expect(panel.getByText(/Authenticator app removed/)).toHaveCount(0);
    expect(state.removals).toBe(0);
    await panel.getByRole("button", { name: "Confirm code" }).click();
    await expect(
        panel.getByRole("button", { name: "Set up authenticator" }),
    ).toBeVisible();
    expect(attempts).toBe(2);
    expect(state.removals).toBe(1);
});

test("a platform administrator manages factors in the console, not with customer two-step controls", async ({
    page,
}) => {
    const state = await mockTwoFactor(page, { enabled: true, admin: true });
    await page.goto("/app/account/");
    await expect(
        page.getByRole("link", { name: "Manage passkeys" }),
    ).toHaveAttribute("href", "/admin/passkeys/");
    await expect(
        page.getByRole("heading", {
            name: "Two-step verification",
            exact: true,
        }),
    ).toHaveCount(0);
    for (const name of [
        "Remove authenticator app",
        "Set up authenticator",
        "Replace recovery codes",
    ]) {
        await expect(page.getByRole("button", { name })).toHaveCount(0);
    }
    expect(state.removals).toBe(0);
});

test("a failed authenticator list offers an explicit retry without guessing account status", async ({
    page,
}) => {
    await mockTwoFactor(page, { enabled: true });
    let unavailable = true;
    await page.route(`**${authenticatorsPath}`, (route) => {
        if (unavailable)
            return route.fulfill({
                status: 503,
                json: allauthErrorBody(503, "server_error", [
                    { message: "Security settings unavailable." },
                ]),
            });
        return route.fallback();
    });
    await openSettings(page);
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "Security settings unavailable." }),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Set up authenticator" }),
    ).not.toBeVisible();
    unavailable = false;
    await twoFactorPanel(page)
        .getByRole("button", { name: "Try again", exact: true })
        .click();
    await expect(
        page.getByRole("button", { name: "Replace recovery codes" }),
    ).toBeVisible();
});

test("the setup asks for the password first, then shows the secret, and cancelling asks for nothing", async ({
    page,
}) => {
    const state = await mockTwoFactor(page);
    let verified = false;
    await page.route(`**${authenticatorsPath}/totp`, (route) => {
        if (verified) return route.fallback();
        return route.fulfill(askPassword);
    });
    await page.route("**/api/auth/browser/v1/auth/reauthenticate", (route) => {
        expect(route.request().postDataJSON()).toEqual({
            password: "Test-password-123!",
        });
        verified = true;
        return route.fulfill({ json: { status: 200 } });
    });
    await openSettings(page);
    const panel = twoFactorPanel(page);
    await panel.getByRole("button", { name: "Set up authenticator" }).click();
    await expect(
        panel.getByRole("heading", { name: "Confirm your password" }),
    ).toBeVisible();
    await expect(panel.getByRole("img", { name: /QR/i })).not.toBeVisible();
    await panel.getByRole("button", { name: "Cancel", exact: true }).click();
    expect(state.setupRequests).toBe(0);
    await panel.getByRole("button", { name: "Set up authenticator" }).click();
    await panel
        .getByLabel("Current password", { exact: true })
        .fill("Test-password-123!");
    await panel
        .getByRole("button", { name: "Confirm password", exact: true })
        .click();
    await expect(panel.getByRole("img", { name: /QR/i })).toBeVisible();
    expect(state.setupRequests).toBe(1);
});

for (const resumeAllowed of [true, false]) {
    test(`a recovery-code replacement ${resumeAllowed ? "resumes after the authenticator confirms" : "asks again when it is refused after the confirmation"}`, async ({
        page,
    }) => {
        await mockTwoFactor(page, { enabled: true });
        let verified = false;
        let recoveryRequests = 0;
        let verifications = 0;
        await page.route(`**${authenticatorsPath}/recovery-codes`, (route) => {
            recoveryRequests += 1;
            if (verified && resumeAllowed) return route.fallback();
            return route.fulfill(askAuthenticator);
        });
        await page.route(
            "**/api/auth/browser/v1/auth/2fa/reauthenticate",
            (route) => {
                expect(route.request().postDataJSON()).toEqual({
                    code: "000001",
                });
                verifications += 1;
                verified = true;
                return route.fulfill({ json: { status: 200 } });
            },
        );
        await openSettings(page);
        const panel = twoFactorPanel(page);
        await replaceCodes(page);
        await expect(
            panel.getByRole("heading", {
                name: "Confirm with your authenticator",
            }),
        ).toBeVisible();
        await panel
            .getByLabel("Authenticator code or recovery code")
            .fill("000001");
        await panel.getByRole("button", { name: "Confirm code" }).click();
        if (resumeAllowed)
            await expect(
                panel.getByText("20000001", { exact: true }),
            ).toBeVisible();
        else {
            await expect(
                panel.getByText("This change needs your confirmation again."),
            ).toBeVisible();
            await expect(
                panel.getByLabel("Authenticator code or recovery code"),
            ).toHaveValue("");
            await expect(
                panel.getByRole("heading", {
                    name: "Confirm with your authenticator",
                }),
            ).toBeVisible();
            await expect(
                panel.getByText("20000001", { exact: true }),
            ).not.toBeVisible();
        }
        expect(recoveryRequests).toBe(2);
        expect(verifications).toBe(1);
    });
}

test("recovery codes can be copied or downloaded without persisting them in browser storage", async ({
    page,
}) => {
    await mockTwoFactor(page, { enabled: true });
    await page.addInitScript(() => {
        Object.defineProperty(navigator, "clipboard", {
            configurable: true,
            value: {
                writeText: (text: string) => {
                    (window as Window & { copiedText?: string }).copiedText =
                        text;
                    return Promise.resolve();
                },
            },
        });
    });
    await openSettings(page);
    await replaceCodes(page);
    await page.getByRole("button", { name: "Copy codes", exact: true }).click();
    await expect(
        page.getByText("Recovery codes copied.", { exact: true }),
    ).toBeVisible();
    expect(
        await page.evaluate(
            () => (window as Window & { copiedText?: string }).copiedText,
        ),
    ).toBe("20000001\n20000002\n20000003");
    const downloading = page.waitForEvent("download");
    await page
        .getByRole("button", { name: "Download (.txt)", exact: true })
        .click();
    const download = await downloading;
    await expect(twoFactorPanel(page).getByRole("status")).toHaveText([
        "Save these codes now. They are shown once, and each works once.",
    ]);
    expect(download.suggestedFilename()).toBe("pyracast-recovery-codes.txt");
    expect(await readFile(await download.path(), "utf8")).toBe(
        "20000001\n20000002\n20000003\n",
    );
    expect(
        await page.evaluate(() =>
            JSON.stringify({ ...localStorage, ...sessionStorage }),
        ),
    ).not.toContain("20000001");
});

test("switching language preserves the in-progress QR, code draft and shown-once recovery codes", async ({
    page,
}) => {
    const state = await mockTwoFactor(page);
    await page.route("**/api/session/language/", (route) => {
        const language = route.request().postDataJSON().language as string;
        state.account.current = accountWith({ language_preference: language });
        return route.fulfill({
            json: { ...sessionIdentity(state.account.current), language },
        });
    });
    await openSettings(page);
    await page.getByRole("button", { name: "Set up authenticator" }).click();
    await page.getByText("Show setup key", { exact: true }).click();
    const panel = page
        .locator("section")
        .filter({ has: page.locator(".mfa-header") });
    await page.getByLabel("Authenticator code", { exact: true }).fill("012345");
    await page.getByLabel("Language", { exact: true }).selectOption("tr");
    await expect(page.locator("html")).toHaveAttribute("lang", "tr");
    await expect(panel.locator("svg[role='img']")).toBeVisible();
    await expect(panel.locator("input[name='code']")).toHaveValue("012345");
    await expect(page.getByText(secret, { exact: true })).toBeVisible();
    expect(state.setupRequests).toBe(1);
    await page.getByLabel("Dil", { exact: true }).selectOption("en");
    await page.getByRole("button", { name: "Activate authenticator" }).click();
    await expect(page.getByText("10000001", { exact: true })).toBeVisible();
    await page.getByLabel("Language", { exact: true }).selectOption("tr");
    await expect(page.locator("html")).toHaveAttribute("lang", "tr");
    await expect(page.getByText("10000001", { exact: true })).toBeVisible();
    expect(state.recoveryRequests).toEqual([]);
});

test("an activation whose confirmation lapsed asks for a fresh code", async ({
    page,
}) => {
    const state = await mockTwoFactor(page);
    let verified = false;
    let activations = 0;
    await page.route(`**${authenticatorsPath}/totp`, (route) => {
        if (route.request().method() !== "POST") return route.fallback();
        activations += 1;
        if (verified) return route.fallback();
        return route.fulfill(askPassword);
    });
    await page.route("**/api/auth/browser/v1/auth/reauthenticate", (route) => {
        verified = true;
        return route.fulfill({ json: { status: 200 } });
    });
    await openSettings(page);
    const panel = twoFactorPanel(page);
    await panel.getByRole("button", { name: "Set up authenticator" }).click();
    await panel
        .getByLabel("Authenticator code", { exact: true })
        .fill("012345");
    await panel.getByRole("button", { name: "Activate authenticator" }).click();
    await panel
        .getByLabel("Current password", { exact: true })
        .fill("Test-password-123!");
    await panel
        .getByRole("button", { name: "Confirm password", exact: true })
        .click();
    await expect(
        panel.getByLabel("Authenticator code", { exact: true }),
    ).toHaveValue("");
    await expect(panel.getByText(/Enter the current code/)).toBeVisible();
    expect(activations).toBe(1);
    expect(state.activations).toEqual([]);
    await panel
        .getByLabel("Authenticator code", { exact: true })
        .fill("012346");
    await panel.getByRole("button", { name: "Activate authenticator" }).click();
    await expect(
        panel.getByRole("heading", { name: "Save your recovery codes" }),
    ).toBeVisible();
    expect(state.activations).toEqual(["012346"]);
});

test("refreshing a masked CSRF token preserves displayed recovery codes", async ({
    page,
}) => {
    const state = await mockTwoFactor(page, { enabled: true });
    let freshToken: string | undefined;
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: {
                ...sessionIdentity(state.account.current),
                ...(freshToken && { csrf_token: freshToken }),
            },
        }),
    );
    await page.route("**/api/auth/browser/v1/account/email", (route) =>
        route.fulfill({
            json: {
                status: 200,
                data: [
                    { email: user.email, primary: true, verified: true },
                    {
                        email: "new@example.test",
                        primary: false,
                        verified: false,
                    },
                ],
            },
        }),
    );
    await page.route("**/api/auth/browser/v1/auth/email/verify", (route) => {
        freshToken = "fresh-masked-token";
        state.account.current = accountWith({ username: "solar.refreshed" });
        return route.fulfill({ json: { status: 200 } });
    });
    await openSettings(page);
    await replaceCodes(page);
    await expect(page.getByText("20000001", { exact: true })).toBeVisible();
    await page.getByText("Change email", { exact: true }).click();
    await page.getByLabel("Email code").fill("ABCD-EFGH");
    await page.getByRole("button", { name: "Verify new email" }).click();
    await expect(
        page.getByText("solar.refreshed", { exact: true }),
    ).toBeVisible();
    await expect(page.getByText("20000001", { exact: true })).toBeVisible();
    await expect(
        page.getByRole("button", {
            name: "I have saved my codes",
            exact: true,
        }),
    ).toBeVisible();
    expect(state.recoveryRequests).toEqual(["POST"]);
});

for (const operation of ["remove", "replace"] as const) {
    test(`leaving settings during the confirmation cannot resume the pending ${operation}`, async ({
        page,
    }) => {
        const state = await mockTwoFactor(page, { enabled: true });
        let verified = false;
        let resumedMutations = 0;
        const endpoint = operation === "remove" ? "totp" : "recovery-codes";
        const method = operation === "remove" ? "DELETE" : "POST";
        await page.route(`**${authenticatorsPath}/${endpoint}`, (route) => {
            if (route.request().method() !== method) return route.fallback();
            if (verified) {
                resumedMutations += 1;
                return route.fallback();
            }
            return route.fulfill(askAuthenticator);
        });
        let release: () => void = () => {};
        const authenticationReady = new Promise<void>((resolve) => {
            release = resolve;
        });
        await page.route(
            "**/api/auth/browser/v1/auth/2fa/reauthenticate",
            async (route) => {
                await authenticationReady;
                verified = true;
                await route.fulfill({ json: { status: 200 } });
            },
        );
        await openSettings(page);
        const panel = twoFactorPanel(page);
        await panel
            .getByRole("button", {
                name:
                    operation === "remove"
                        ? "Remove authenticator app"
                        : "Replace recovery codes",
                exact: true,
            })
            .click();
        await panel
            .getByRole("button", {
                name:
                    operation === "remove"
                        ? "Remove authenticator app"
                        : "Replace codes",
                exact: true,
            })
            .click();
        await panel
            .getByLabel("Authenticator code or recovery code")
            .fill("012345");
        const authenticating = page.waitForRequest(
            "**/api/auth/browser/v1/auth/2fa/reauthenticate",
        );
        const authenticated = page.waitForResponse(
            "**/api/auth/browser/v1/auth/2fa/reauthenticate",
        );
        await panel.getByRole("button", { name: "Confirm code" }).click();
        await authenticating;
        await page.getByRole("button", { name: "Plants", exact: true }).click();
        await expect(
            page.getByRole("heading", { name: "Plants", exact: true }),
        ).toBeVisible();
        release();
        await (await authenticated).finished();
        await page.getByRole("button", { name: "Account" }).click();
        await expect(
            twoFactorPanel(page).getByRole("button", {
                name: "Replace recovery codes",
            }),
        ).toBeVisible();
        expect(resumedMutations).toBe(0);
        expect(state.removals).toBe(0);
        expect(state.recoveryRequests).toEqual([]);
    });
}

for (const lost of ["aborted", "cut"] as const)
    test(`replacing recovery codes whose answer was ${lost} heads the change as unconfirmed without calling a repeat safe, also after the language changed`, async ({
        page,
    }) => {
        const state = await mockTwoFactor(page, { enabled: true });
        await page.route("**/api/session/language/", (route) => {
            const language = route.request().postDataJSON().language as string;
            state.account.current = accountWith({
                language_preference: language,
            });
            return route.fulfill({
                json: { ...sessionIdentity(state.account.current), language },
            });
        });
        await page.route(`**${authenticatorsPath}/recovery-codes`, (route) =>
            route.request().method() !== "POST"
                ? route.fallback()
                : lost === "aborted"
                  ? route.abort("failed")
                  : route.fulfill({
                        status: 200,
                        contentType: "application/json",
                        body: "{",
                    }),
        );
        await openSettings(page);
        await replaceCodes(page);
        const alert = twoFactorPanel(page).getByRole("alert");
        await expect(alert).toHaveText(
            "Outcome unknownIt is not known whether it was saved. Check before you send it again.",
        );
        await page.getByLabel("Language", { exact: true }).selectOption("tr");
        await expect(page.locator("html")).toHaveAttribute("lang", "tr");
        await expect(
            page
                .locator("section")
                .filter({ has: page.locator(".mfa-header") })
                .getByRole("alert"),
        ).toHaveText(
            "Sonuç bilinmiyorKaydedilip kaydedilmediği bilinmiyor. Yeniden göndermeden önce kontrol edin.",
        );
    });

test("an activation committed before a lost response reconciles the actual enabled status", async ({
    page,
}) => {
    const state = await mockTwoFactor(page);
    let activations = 0;
    await page.route(`**${authenticatorsPath}/totp`, async (route) => {
        if (route.request().method() !== "POST") return route.fallback();
        activations += 1;
        state.enabled = true;
        await route.abort("failed");
    });
    await openSettings(page);
    const panel = twoFactorPanel(page);
    await panel.getByRole("button", { name: "Set up authenticator" }).click();
    await panel
        .getByLabel("Authenticator code", { exact: true })
        .fill("012345");
    await panel.getByRole("button", { name: "Activate authenticator" }).click();
    await expect(panel.getByText("Enabled", { exact: true })).toBeVisible();
    await expect(panel.getByRole("alert")).toHaveText(/\S/);
    await expect(
        panel.getByRole("button", { name: "Set up authenticator" }),
    ).not.toBeVisible();
    await replaceCodes(page);
    await expect(panel.getByText("20000001", { exact: true })).toBeVisible();
    expect(activations).toBe(1);
});

test("a malformed authenticator list offers retry without claiming MFA is absent", async ({
    page,
}) => {
    await mockTwoFactor(page, { enabled: true });
    let malformed = true;
    await page.route(`**${authenticatorsPath}`, (route) =>
        malformed
            ? route.fulfill({ json: { status: 200, data: { type: "totp" } } })
            : route.fallback(),
    );
    await openSettings(page);
    const panel = twoFactorPanel(page);
    await expect(panel.getByRole("alert")).toBeVisible();
    await expect(
        panel.getByText("Authenticator app not set up", { exact: true }),
    ).not.toBeVisible();
    await expect(
        panel.getByRole("button", { name: "Set up authenticator" }),
    ).not.toBeVisible();
    malformed = false;
    await panel.getByRole("button", { name: "Try again", exact: true }).click();
    await expect(panel.getByText("Enabled", { exact: true })).toBeVisible();
});

test("a rejected enrollment code preserves the QR without refetching authenticator status", async ({
    page,
}) => {
    await mockTwoFactor(page);
    let listRequests = 0;
    let enrollmentStarted = false;
    await page.route(`**${authenticatorsPath}`, (route) => {
        if (!enrollmentStarted) return route.fallback();
        listRequests += 1;
        return route.fulfill({
            status: 500,
            json: allauthErrorBody(500, "server_error", [
                { message: "Status unavailable." },
            ]),
        });
    });
    await page.route(`**${authenticatorsPath}/totp`, (route) => {
        if (route.request().method() !== "POST") return route.fallback();
        return route.fulfill({
            status: 400,
            json: allauthErrorBody(400, "invalid_request", [
                {
                    code: "invalid",
                    param: "code",
                    message: "Incorrect authenticator code.",
                },
            ]),
        });
    });
    await openSettings(page);
    const panel = twoFactorPanel(page);
    await panel.getByRole("button", { name: "Set up authenticator" }).click();
    await expect(panel.getByRole("img", { name: /QR/i })).toBeVisible();
    enrollmentStarted = true;
    await panel
        .getByLabel("Authenticator code", { exact: true })
        .fill("000000");
    await panel.getByRole("button", { name: "Activate authenticator" }).click();
    await expect(
        panel
            .getByRole("alert")
            .filter({ hasText: "Incorrect authenticator code." }),
    ).toBeVisible();
    await expect(panel.getByRole("img", { name: /QR/i })).toBeVisible();
    await expect(
        panel.getByLabel("Authenticator code", { exact: true }),
    ).toHaveValue("000000");
    expect(listRequests).toBe(0);
});

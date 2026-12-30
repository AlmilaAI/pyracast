import { expect, test, type Page } from "./support/test";
import { errorBody } from "./support/errors";
import {
    firstAccount,
    mockApi,
    sessionIdentity,
    type AccountState,
} from "./support/workspace";

const base = "**/api/auth/browser/v1";
const management = `${base}/account/authenticators/webauthn`;
const key = { type: "webauthn", id: 8, name: "Test device" };
const value = { id: "test-key" };
const recoveryCodes = ["10000001", "10000002"] as const;
const success = { status: 200, meta: { is_authenticated: true } };
const askPasskey = {
    status: 401,
    json: {
        status: 401,
        meta: { is_authenticated: true },
        data: {
            flows: [
                {
                    id: "mfa_reauthenticate",
                    types: ["webauthn", "recovery_codes"],
                },
            ],
        },
    },
};

async function loginFlows(
    page: Page,
    flows: ({ id?: string; is_pending?: boolean } & Record<string, unknown>)[],
    providers: { id: string }[] = [],
) {
    const passkeyEnabled = flows.some(
        (flow) => flow.id === "mfa_login_webauthn",
    );
    const hasPending = flows.some((flow) => flow.is_pending);
    if (hasPending) {
        await page.addInitScript(() =>
            localStorage.setItem("pyracast.pendingAuth", String(Date.now())),
        );
    }
    await page.route(`${base}/config`, (route) =>
        route.fulfill({
            json: {
                status: 200,
                data: {
                    socialaccount: { providers },
                    mfa: { passkey_login_enabled: passkeyEnabled },
                },
            },
        }),
    );
    await page.route(`${base}/auth/session`, (route) =>
        route.request().method() === "GET"
            ? route.fulfill({
                  status: 401,
                  json: {
                      status: 401,
                      data: { flows },
                      meta: { is_authenticated: false },
                  },
              })
            : route.fallback(),
    );
}

function browserCredentials(page: Page, decline = false) {
    return page.addInitScript(
        ({ decline, value }) => {
            Object.defineProperty(
                PublicKeyCredential,
                "isConditionalMediationAvailable",
                {
                    value: () => Promise.resolve(false),
                },
            );
            const credential = Object.create(PublicKeyCredential.prototype, {
                toJSON: { value: () => value },
            });
            Object.defineProperties(CredentialsContainer.prototype, {
                create: { value: () => Promise.resolve(credential) },
                get: {
                    value: () =>
                        decline
                            ? Promise.reject(
                                  new DOMException(
                                      "Dismissed",
                                      "NotAllowedError",
                                  ),
                              )
                            : Promise.resolve(credential),
                },
            });
        },
        { decline, value },
    );
}

function assertion(page: Page, method: string, complete: () => void) {
    return page.route(`${base}/auth/webauthn/${method}`, async (route) => {
        if (route.request().method() === "GET") {
            await route.fulfill({
                json: {
                    status: 200,
                    data: {
                        request_options: { publicKey: { challenge: "AQI" } },
                    },
                },
            });
            return;
        }
        expect(route.request().postDataJSON()).toEqual({ credential: value });
        if (method.includes("autofill"))
            expect(
                new URL(route.request().url()).searchParams.get("autofill"),
            ).toBe("AQI");
        complete();
        await route.fulfill({ json: success });
    });
}

function conditionalPicker(page: Page) {
    return page.addInitScript((value) => {
        Object.defineProperty(
            PublicKeyCredential,
            "isConditionalMediationAvailable",
            {
                value: () => Promise.resolve(true),
            },
        );
        Object.defineProperty(CredentialsContainer.prototype, "get", {
            value: ({ mediation, signal }: CredentialRequestOptions) => {
                const field = document.querySelector<HTMLInputElement>(
                    'input[name="email"]',
                )!;
                if (mediation !== "conditional")
                    return Promise.reject(
                        new DOMException("Dismissed", "NotAllowedError"),
                    );
                field.dataset.picker = "waiting";
                return new Promise<Credential>((resolve, reject) => {
                    signal?.addEventListener(
                        "abort",
                        () => {
                            field.dataset.picker = "aborted";
                            reject(new DOMException("Cancelled", "AbortError"));
                        },
                        { once: true },
                    );
                    field.addEventListener(
                        "pick-passkey",
                        () => {
                            resolve(
                                Object.create(PublicKeyCredential.prototype, {
                                    toJSON: { value: () => value },
                                }),
                            );
                        },
                        { once: true, signal },
                    );
                });
            },
        });
    }, value);
}

test("choosing a suggested passkey signs in without typing an email or password", async ({
    page,
}) => {
    const account = await mockApi(page, { anonymous: true });
    await loginFlows(page, [{ id: "mfa_login_webauthn" }]);
    await conditionalPicker(page);
    await assertion(page, "login?autofill*", () => {
        account.current = firstAccount;
    });
    await page.goto("/app/");
    const email = page.getByLabel("Email", { exact: true });
    await expect(email).toHaveAttribute("autocomplete", "username webauthn");
    await expect(email).toHaveAttribute("data-picker", "waiting");
    await email.dispatchEvent("pick-passkey");
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).toBeVisible();
});

test("conditional passkey autofill waits until the launch card yields to the sign-in form", async ({
    page,
}) => {
    const account = await mockApi(page, { anonymous: true });
    await loginFlows(page, [{ id: "mfa_login_webauthn" }]);
    await conditionalPicker(page);
    await assertion(page, "login?autofill*", () => {
        account.current = firstAccount;
    });
    const fontRequested = Promise.withResolvers<void>();
    const releaseFont = Promise.withResolvers<void>();
    await page.route("**/solar/dm.woff2", async (route) => {
        fontRequested.resolve();
        await releaseFont.promise;
        await route.continue();
    });
    let autofillRequests = 0;
    await page.route(`${base}/auth/webauthn/login*`, async (route) => {
        if (route.request().method() === "GET") autofillRequests += 1;
        await route.fallback();
    });
    const nav = page.goto("/app/");
    await fontRequested.promise;
    await expect(page.getByLabel("Email", { exact: true })).toHaveCount(0);
    expect(autofillRequests).toBe(0);
    releaseFont.resolve();
    await nav;
    const email = page.getByLabel("Email", { exact: true });
    await expect(email).toHaveAttribute("data-picker", "waiting");
    expect(autofillRequests).toBe(1);
    await email.dispatchEvent("pick-passkey");
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).toBeVisible();
});

test("a passkey selected just before expiry continues to its pending stage", async ({
    page,
}) => {
    await mockApi(page, { anonymous: true });
    await loginFlows(page, [{ id: "mfa_login_webauthn" }]);
    await conditionalPicker(page);
    await assertion(page, "login?autofill", () => {
        throw new Error("Verification must identify the selected challenge");
    });
    const sent = Promise.withResolvers<void>();
    const complete = Promise.withResolvers<void>();
    await page.route(
        `${base}/auth/webauthn/login?autofill=AQI`,
        async (route) => {
            sent.resolve();
            await complete.promise;
            await route.fulfill({
                status: 401,
                json: {
                    status: 401,
                    meta: { is_authenticated: null },
                    data: { flows: [{ id: "verify_email", is_pending: true }] },
                },
            });
        },
    );
    await page.goto("/app/");
    const email = page.getByLabel("Email", { exact: true });
    await expect(email).toHaveAttribute("data-picker", "waiting");
    await page.clock.fastForward("04:44");
    await email.dispatchEvent("pick-passkey");
    await sent.promise;
    await page.clock.fastForward(2_000);
    complete.resolve();
    await expect(
        page.getByRole("button", { name: "Verify email" }),
    ).toBeVisible();
});

test("an expired autofill request waits for interaction and hands off to the explicit button", async ({
    page,
}) => {
    await mockApi(page, { anonymous: true });
    await loginFlows(page, [{ id: "mfa_login_webauthn" }]);
    await conditionalPicker(page);
    let autofillRequests = 0;
    await page.route(`${base}/auth/webauthn/login?autofill*`, async (route) => {
        expect(route.request().method()).toBe("GET");
        autofillRequests++;
        await route.fulfill({
            json: {
                status: 200,
                data: { request_options: { publicKey: { challenge: "AQI" } } },
            },
        });
    });
    await assertion(page, "login", () => {
        throw new Error("A dismissed prompt cannot submit a credential");
    });
    await page.goto("/app/");
    const email = page.getByLabel("Email", { exact: true });
    await expect(email).toHaveAttribute("data-picker", "waiting");
    await page.clock.fastForward("05:01");
    await expect(email).toHaveAttribute("data-picker", "aborted");
    expect(autofillRequests).toBe(1);
    await email.focus();
    await expect(email).toHaveAttribute("data-picker", "waiting");
    expect(autofillRequests).toBe(2);
    await page.getByRole("button", { name: "Sign in with a passkey" }).click();
    await expect(page.getByText(/No passkey was used/)).toBeVisible();
    await expect(email).toHaveAttribute("data-picker", "waiting");
    expect(autofillRequests).toBe(3);
});

test("submitting a password cancels a pending passkey verification retry", async ({
    page,
}) => {
    const account = await mockApi(page, { anonymous: true });
    await loginFlows(page, [{ id: "mfa_login_webauthn" }]);
    await conditionalPicker(page);
    await assertion(page, "login?autofill", () => {
        throw new Error("Verification must identify the selected challenge");
    });
    const received = Promise.withResolvers<void>();
    const release = Promise.withResolvers<void>();
    let sent = 0;
    await page.route(
        `${base}/auth/webauthn/login?autofill=AQI`,
        async (route) => {
            sent++;
            received.resolve();
            await release.promise;
            await route.fulfill({
                status: 429,
                json: errorBody("session_busy", "Busy.", { retry_after: 0 }),
            });
        },
    );
    await page.route(`${base}/auth/login`, async (route) => {
        expect(route.request().postDataJSON()).toEqual({
            email: "owner@example.com",
            password: "password",
        });
        account.current = firstAccount;
        await route.fulfill({ json: success });
    });
    await page.goto("/app/");
    const email = page.getByLabel("Email", { exact: true });
    await email.fill("owner@example.com");
    await page.getByLabel("Password", { exact: true }).fill("password");
    await expect(email).toHaveAttribute("data-picker", "waiting");
    await email.dispatchEvent("pick-passkey");
    await received.promise;
    await page
        .locator("form")
        .getByRole("button", { name: "Sign in", exact: true })
        .click();
    release.resolve();
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).toBeVisible();
    expect(sent).toBe(1);
});

async function signInPage(page: Page, url: string, language: "en" | "tr") {
    const account = await mockApi(page, { anonymous: true });
    await page
        .context()
        .addCookies([{ name: "pyracast_language", value: language, url }]);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language },
        }),
    );
    await page.setViewportSize({ width: 320, height: 844 });
    return account;
}

async function recoveryCode(page: Page, account: AccountState) {
    await page.route(`${base}/auth/2fa/authenticate`, async (route) => {
        expect(route.request().method()).toBe("POST");
        expect(route.request().postDataJSON()).toEqual({
            code: recoveryCodes[0],
        });
        account.current = firstAccount;
        await route.fulfill({ json: success });
    });
}

const signInWords = {
    en: {
        code: "Authenticator code or recovery code",
        verifyCode: "Verify code",
        mfa: "Two-step verification",
        leave: "Use a different account",
        confirmPasskey: "Confirm with a passkey",
        signInPasskey: "Sign in with a passkey",
        signIn: "Sign in",
        email: "Email",
        password: "Password",
        plants: "Plants",
        dismissed:
            "No passkey was used. Try again or choose another available method.",
    },
    tr: {
        code: "Uygulama kodu veya kurtarma kodu",
        verifyCode: "Kodu doğrula",
        mfa: "İki adımlı doğrulama",
        leave: "Başka bir hesap kullan",
        confirmPasskey: "Geçiş anahtarıyla doğrula",
        signInPasskey: "Geçiş anahtarıyla giriş yap",
        signIn: "Giriş yap",
        email: "E-posta",
        password: "Şifre",
        plants: "Santraller",
        dismissed:
            "Geçiş anahtarı kullanılmadı. Tekrar deneyin veya başka bir doğrulama yöntemi seçin.",
    },
} as const;

async function expectPrimaryAction(page: Page, label: string) {
    const primary = page.locator(
        ".auth-form-panel button.button:not(.secondary):visible",
    );
    expect.soft(await primary.allTextContents()).toEqual([label]);
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBe(320);
}

for (const language of ["en", "tr"] as const) {
    const words = signInWords[language];

    test(`dismissing a first-factor passkey leaves password sign-in primary in ${language}`, async ({
        page,
        baseURL,
    }) => {
        await signInPage(page, baseURL!, language);
        await loginFlows(page, [{ id: "mfa_login_webauthn" }]);
        await browserCredentials(page, true);
        await assertion(page, "login", () => {
            throw new Error("A dismissed prompt cannot submit a credential");
        });
        await page.goto("/app/");
        const passkey = page.getByRole("button", {
            name: words.signInPasskey,
            exact: true,
        });
        await expect(passkey).toHaveClass(/\bsecondary\b/);
        await expectPrimaryAction(page, words.signIn);
        await passkey.click();
        await expect(
            page.getByText(words.dismissed, { exact: true }),
        ).toBeVisible();
        await expect(
            page.getByLabel(words.email, { exact: true }),
        ).toBeVisible();
        await expect(
            page.getByLabel(words.password, { exact: true }),
        ).toBeVisible();
        await expect(
            page
                .locator("form")
                .getByRole("button", { name: words.signIn, exact: true }),
        ).toBeEnabled();
    });

    for (const factors of [
        "passkey only",
        "passkey and code",
        "code only",
        "unsupported passkey and code",
    ] as const)
        test(`the ${factors} second-factor screen offers one primary action in ${language}`, async ({
            page,
            baseURL,
        }) => {
            const account = await signInPage(page, baseURL!, language);
            const offerPasskey = factors !== "code only";
            const offerCode = factors !== "passkey only";
            const canUsePasskey =
                offerPasskey && factors !== "unsupported passkey and code";
            if (factors === "unsupported passkey and code")
                await page.addInitScript(() => {
                    Object.defineProperty(window, "PublicKeyCredential", {
                        value: undefined,
                    });
                });
            else await browserCredentials(page);
            await loginFlows(page, [
                {
                    id: "mfa_authenticate",
                    is_pending: true,
                    types: [
                        ...(offerPasskey ? ["webauthn"] : []),
                        ...(offerCode ? ["recovery_codes"] : []),
                    ],
                },
            ]);
            if (canUsePasskey)
                await assertion(page, "authenticate", () => {
                    account.current = firstAccount;
                });
            else await recoveryCode(page, account);

            await page.goto("/app/");
            await expect(
                page.getByRole("heading", { name: words.mfa, exact: true }),
            ).toBeVisible();
            const passkey = page.getByRole("button", {
                name: words.confirmPasskey,
                exact: true,
            });
            const code = page.getByLabel(words.code, { exact: true });
            const verifyCode = page.getByRole("button", {
                name: words.verifyCode,
                exact: true,
            });
            await expect(
                page.getByRole("button", { name: words.leave, exact: true }),
            ).toHaveClass(/\bsecondary\b/);
            await expectPrimaryAction(
                page,
                canUsePasskey ? words.confirmPasskey : words.verifyCode,
            );
            if (!offerCode) {
                await expect(code).toHaveCount(0);
                await expect(verifyCode).toHaveCount(0);
            }
            if (canUsePasskey) {
                await expect.soft(passkey).not.toHaveClass(/\bsecondary\b/);
                if (offerCode) {
                    await expect(code).toBeVisible();
                    await expect.soft(verifyCode).toHaveClass(/\bsecondary\b/);
                }
                await passkey.click();
            } else {
                await expect(passkey).toHaveCount(0);
                await code.fill(recoveryCodes[0]);
                await verifyCode.click();
            }
            await expect(
                page.getByRole("heading", { name: words.plants, exact: true }),
            ).toBeVisible();
        });
}

const enrollmentOptions = {
    status: 200,
    data: {
        creation_options: {
            publicKey: {
                challenge: "AQI",
                rp: { name: "Pyracast" },
                user: {
                    id: "AQI",
                    name: "Test account",
                    displayName: "Test account",
                },
                pubKeyCredParams: [{ type: "public-key", alg: -7 }],
            },
        },
    },
};

for (const [field, malformed] of [
    ["id", { ...key, id: String(key.id) }],
    ["name", { ...key, name: null }],
] as const) {
    test(`account enrollment refuses a malformed passkey ${field}`, async ({
        page,
    }) => {
        await mockApi(page);
        await browserCredentials(page);
        await page.route(`${base}/account/authenticators`, (route) =>
            route.fulfill({ json: { status: 200, data: [] } }),
        );
        await page.route(`${management}**`, (route) =>
            route.fulfill({
                json:
                    route.request().method() === "GET"
                        ? enrollmentOptions
                        : { status: 200, data: malformed },
            }),
        );
        await page.goto("/app/account/");
        const settings = page.getByRole("region", { name: "Passkeys" });
        await settings.getByRole("button", { name: "Add a passkey" }).click();
        await expect(settings.getByRole("alert")).toHaveText(
            "Could not load passkeys.",
        );
        await expect(
            settings.getByText("This account has no passkeys."),
        ).toBeVisible();
    });
}

test("account settings omit malformed entries from a mixed passkey list", async ({
    page,
}) => {
    await mockApi(page);
    await page.route(`${base}/account/authenticators`, (route) =>
        route.fulfill({
            json: {
                status: 200,
                data: [key, { ...key, id: 9, name: null }],
            },
        }),
    );
    await page.goto("/app/account/");
    const settings = page.getByRole("region", { name: "Passkeys" });
    const passkeys = settings.getByRole("listitem");
    await expect(passkeys).toHaveCount(1);
    await expect(passkeys).toContainText(key.name);
});

test("account settings enroll, replace recovery codes and revoke a passkey", async ({
    page,
}) => {
    await mockApi(page);
    await browserCredentials(page);
    await page.route(`${base}/config`, (route) =>
        route.fulfill({
            json: {
                status: 200,
                data: { mfa: { passkey_login_enabled: true } },
            },
        }),
    );
    let keys: (typeof key)[] = [];
    let confirmed = false;
    await page.route(`${base}/account/authenticators`, (route) =>
        route.fulfill({
            json: { status: 200, data: keys },
        }),
    );
    await assertion(page, "reauthenticate", () => {
        confirmed = true;
    });
    await page.route(`${management}**`, async (route) => {
        const request = route.request();
        if (request.method() === "GET") {
            expect(
                new URL(request.url()).searchParams.get("passwordless"),
            ).toBe("true");
            await route.fulfill({ json: enrollmentOptions });
        } else if (request.method() === "POST") {
            expect(request.postDataJSON()).toEqual({
                name: key.name,
                credential: value,
            });
            keys = [key];
            await route.fulfill({
                json: {
                    status: 200,
                    data: key,
                    meta: { recovery_codes: recoveryCodes },
                },
            });
        } else if (!confirmed) {
            await route.fulfill(askPasskey);
        } else {
            expect(request.postDataJSON()).toEqual({
                authenticators: [key.id],
            });
            keys = [];
            await route.fulfill({ json: { status: 200 } });
        }
    });
    await page.route(`${base}/account/authenticators/recovery-codes`, (route) =>
        route.fulfill({
            json: { status: 200, data: { unused_codes: ["10000003"] } },
        }),
    );
    await page.goto("/app/account/");
    const settings = page.getByRole("region", { name: "Passkeys" });
    await settings.getByLabel("Passkey name (optional)").fill(key.name);
    await settings.getByRole("button", { name: "Add a passkey" }).click();
    await expect(
        settings.getByText(recoveryCodes[0], { exact: true }),
    ).toBeVisible();
    const downloaded = page.waitForEvent("download");
    await settings
        .getByRole("button", { name: "Download (.txt)", exact: true })
        .click();
    expect((await downloaded).suggestedFilename()).toBe(
        "pyracast-recovery-codes.txt",
    );
    await settings
        .getByRole("button", { name: "I have saved my codes" })
        .click();
    await settings
        .getByRole("button", { name: "Replace recovery codes" })
        .click();
    await settings.getByRole("button", { name: "Replace codes" }).click();
    await expect(settings.getByText("10000003", { exact: true })).toBeVisible();
    await settings
        .getByRole("button", { name: "I have saved my codes" })
        .click();
    await expect(
        settings.getByText(
            "Removing this passkey also deletes your recovery codes.",
        ),
    ).toBeVisible();
    await settings
        .getByRole("button", { name: "Remove passkey Test device" })
        .click();
    await settings
        .getByRole("button", { name: "Confirm with a passkey", exact: true })
        .click();
    await expect(
        settings.getByText("This account has no passkeys."),
    ).toBeVisible();
});

test("recovery code management follows authenticator app changes on the same page", async ({
    page,
}) => {
    await mockApi(page);
    await page.route(`${base}/config`, (route) =>
        route.fulfill({
            json: {
                status: 200,
                data: { mfa: { passkey_login_enabled: true } },
            },
        }),
    );
    let totp = false;
    await page.route(`${base}/account/authenticators`, (route) =>
        route.fulfill({
            json: {
                status: 200,
                data: [
                    key,
                    {
                        type: "recovery_codes",
                        unused_code_count: 2,
                        total_code_count: 2,
                    },
                    ...(totp ? [{ type: "totp" }] : []),
                ],
            },
        }),
    );
    await page.route(`${base}/account/authenticators/totp`, async (route) => {
        const method = route.request().method();
        if (method === "GET") {
            const secret = "JBSWY3DPEHPK3PXP";
            await route.fulfill({
                status: 404,
                json: {
                    status: 404,
                    meta: {
                        secret,
                        totp_url: `otpauth://totp/Pyracast?secret=${secret}`,
                    },
                },
            });
            return;
        }
        expect(["POST", "DELETE"]).toContain(method);
        totp = method === "POST";
        await route.fulfill({ json: { status: 200 } });
    });
    await page.goto("/app/account/");
    const passkeys = page.getByRole("region", { name: "Passkeys" });
    const manage = page.getByRole("button", {
        name: "Replace recovery codes",
        exact: true,
    });
    await expect(
        page.getByText("Authenticator app not set up", { exact: true }),
    ).toBeVisible();
    await passkeys
        .getByRole("button", { name: "Replace recovery codes" })
        .click();
    await expect(
        passkeys.getByRole("heading", { name: "Replace recovery codes?" }),
    ).toBeVisible();
    await page
        .getByRole("button", { name: "Set up authenticator app" })
        .click();
    await page.getByLabel("Authenticator code", { exact: true }).fill("012345");
    await page
        .getByRole("button", { name: "Activate authenticator app" })
        .click();
    await expect(
        passkeys.getByRole("heading", { name: "Replace recovery codes?" }),
    ).toHaveCount(0);
    await expect(manage).toHaveCount(1);
    await expect(
        passkeys.getByRole("button", { name: "Replace recovery codes" }),
    ).toHaveCount(0);
    const remove = page.getByRole("button", {
        name: "Remove authenticator app",
        exact: true,
    });
    await remove.click();
    await expect(
        page.getByText(
            /If you have a passkey, you can keep using it and your recovery codes/,
        ),
    ).toBeVisible();
    await remove.click();
    await expect(
        passkeys.getByRole("button", { name: "Replace recovery codes" }),
    ).toBeVisible();
    await expect(manage).toHaveCount(1);
});

async function settledButtonContrast(button: ReturnType<Page["getByRole"]>) {
    return button.evaluate(async (el) => {
        await new Promise((resolve) =>
            requestAnimationFrame(() => requestAnimationFrame(resolve)),
        );
        await Promise.allSettled(
            el.getAnimations().map((animation) => animation.finished),
        );
        const parseColor = (css: string): [number, number, number, number] => {
            const match = css.match(/rgba?\(([^)]+)\)/);
            if (!match) throw new Error(`Unsupported color value: ${css}`);
            const parts = match[1]!.split(/[\s,/]+/).filter(Boolean);
            return [
                Number(parts[0]),
                Number(parts[1]),
                Number(parts[2]),
                parts[3] === undefined ? 1 : Number(parts[3]),
            ];
        };
        const composite = (
            fg: [number, number, number, number],
            bg: [number, number, number],
        ): [number, number, number] => [
            fg[0] * fg[3] + bg[0] * (1 - fg[3]),
            fg[1] * fg[3] + bg[1] * (1 - fg[3]),
            fg[2] * fg[3] + bg[2] * (1 - fg[3]),
        ];
        const effectiveBackground = (
            node: Element | null,
        ): [number, number, number] => {
            const layers: [number, number, number, number][] = [];
            let current = node;
            while (current) {
                const bg = parseColor(
                    getComputedStyle(current).backgroundColor,
                );
                if (bg[3] > 0) layers.push(bg);
                if (bg[3] === 1) break;
                current = current.parentElement;
            }
            let base: [number, number, number] = [255, 255, 255];
            for (let i = layers.length - 1; i >= 0; i -= 1) {
                base = composite(layers[i]!, base);
            }
            return base;
        };
        const luminance = ([r, g, b]: [number, number, number]) => {
            const channel = (value: number) => {
                const s = value / 255;
                return s <= 0.04045
                    ? s / 12.92
                    : Math.pow((s + 0.055) / 1.055, 2.4);
            };
            return (
                0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)
            );
        };
        const ratio = (
            first: [number, number, number],
            second: [number, number, number],
        ) => {
            const l1 = luminance(first);
            const l2 = luminance(second);
            return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
        };

        const nonOpaqueAncestors: string[] = [];
        let node: Element | null = el;
        while (node) {
            const opacity = getComputedStyle(node).opacity;
            if (opacity !== "1") {
                const tag = node.tagName.toLowerCase();
                const classes =
                    node.className && typeof node.className === "string"
                        ? `.${node.className.trim().replace(/\s+/g, ".")}`
                        : "";
                nonOpaqueAncestors.push(
                    `${tag}${classes} (opacity: ${opacity})`,
                );
            }
            if (node === document.documentElement) break;
            node = node.parentElement;
        }

        const style = getComputedStyle(el);
        const panel = el.closest(".auth-form-panel");
        const panelBg = effectiveBackground(panel);
        const buttonBg = effectiveBackground(el);
        const borders = [
            {
                side: "top",
                width: Number.parseFloat(style.borderTopWidth),
                style: style.borderTopStyle,
                cssColor: style.borderTopColor,
                color: composite(parseColor(style.borderTopColor), buttonBg),
            },
            {
                side: "right",
                width: Number.parseFloat(style.borderRightWidth),
                style: style.borderRightStyle,
                cssColor: style.borderRightColor,
                color: composite(parseColor(style.borderRightColor), buttonBg),
            },
            {
                side: "bottom",
                width: Number.parseFloat(style.borderBottomWidth),
                style: style.borderBottomStyle,
                cssColor: style.borderBottomColor,
                color: composite(parseColor(style.borderBottomColor), buttonBg),
            },
            {
                side: "left",
                width: Number.parseFloat(style.borderLeftWidth),
                style: style.borderLeftStyle,
                cssColor: style.borderLeftColor,
                color: composite(parseColor(style.borderLeftColor), buttonBg),
            },
        ];
        return {
            nonOpaqueAncestors,
            focusVisible: el.matches(":focus-visible"),
            outlineStyle: style.outlineStyle,
            outlineWidth: Number.parseFloat(style.outlineWidth),
            outlineColor: style.outlineColor,
            outlineVsPanel: ratio(
                composite(parseColor(style.outlineColor), panelBg),
                panelBg,
            ),
            backgroundColor: style.backgroundColor,
            borders: borders.map((border) => ({
                side: border.side,
                width: border.width,
                style: border.style,
                cssColor: border.cssColor,
                vsButtonBg: ratio(border.color, buttonBg),
                vsPanelBg: ratio(border.color, panelBg),
            })),
        };
    });
}

for (const colorScheme of ["light", "dark"] as const) {
    test(`first-factor passkey and sibling auth buttons keep >= 3:1 border contrast in ${colorScheme} mode`, async ({
        page,
        baseURL,
    }) => {
        await page.emulateMedia({ colorScheme });
        await signInPage(page, baseURL!, "en");
        await loginFlows(
            page,
            [{ id: "mfa_login_webauthn" }],
            [{ id: "google" }],
        );
        await browserCredentials(page, true);
        await page.setViewportSize({ width: 1440, height: 900 });
        await page.goto("/app/");

        const google = page.getByRole("button", {
            name: "Sign in with Google",
            exact: true,
        });
        const passkey = page.getByRole("button", {
            name: "Sign in with a passkey",
            exact: true,
        });
        await expect(google).toBeVisible();
        await expect(passkey).toBeVisible();

        const checkBorders = async (
            target: ReturnType<Page["getByRole"]>,
            label: string,
        ) => {
            const state = await settledButtonContrast(target);
            expect(
                state.nonOpaqueAncestors,
                `${label} button and ancestors must have opacity 1`,
            ).toEqual([]);
            for (const border of state.borders) {
                expect(border.style, `${label} ${border.side} style`).not.toBe(
                    "none",
                );
                expect(
                    border.width,
                    `${label} ${border.side} width`,
                ).toBeGreaterThanOrEqual(1);
                expect(
                    border.vsButtonBg,
                    `${label} ${border.side} border (${border.cssColor}) vs button bg (${state.backgroundColor})`,
                ).toBeGreaterThanOrEqual(3);
                expect(
                    border.vsPanelBg,
                    `${label} ${border.side} border (${border.cssColor}) vs panel bg`,
                ).toBeGreaterThanOrEqual(3);
            }
            return state;
        };

        await checkBorders(google, "Google resting");
        await google.hover();
        await checkBorders(google, "Google hover");

        await checkBorders(passkey, "Passkey resting");
        await passkey.hover();
        await checkBorders(passkey, "Passkey hover");

        // Verify pressed (:active) state without submitting the passkey click.
        const box = (await passkey.boundingBox())!;
        await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
        await page.mouse.down();
        await checkBorders(passkey, "Passkey active");
        await page.mouse.move(0, 0);
        await page.mouse.up();

        // Move keyboard focus from Google onto Passkey so :focus-visible engages.
        await page.mouse.move(0, 0);
        await google.focus();
        await page.keyboard.press("Tab");
        await expect(passkey).toBeFocused();
        const focused = await checkBorders(passkey, "Passkey focus-visible");
        expect(focused.focusVisible).toBe(true);
        expect(focused.outlineStyle).not.toBe("none");
        expect(focused.outlineWidth).toBeGreaterThanOrEqual(2);
        expect(focused.outlineVsPanel).toBeGreaterThanOrEqual(3);
    });
}

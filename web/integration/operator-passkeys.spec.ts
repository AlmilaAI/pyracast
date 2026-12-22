import { expect, test, type Page } from "@playwright/test";
import type { BrowserContext, Locator, Request } from "@playwright/test";
import { rename, writeFile } from "node:fs/promises";
import { recordCspViolations, signInToConsole } from "./support/console";

const name = "Phone".repeat(20);
const passkeys = "/admin/passkeys/";
const addPage = "/admin/passkeys/new/";
const settings = "/admin/settings/";
const proof = "/api/auth/browser/v1/auth/webauthn/reauthenticate";
const workspace = `/admin/workspaces/${process.env.BROWSER_OPERATOR_TENANT}/`;
const formWorkspace = `/admin/workspaces/${process.env.BROWSER_CONSOLE_FORM_TENANT}/`;
const plantReview = `/admin/plants/${process.env.BROWSER_CONSOLE_REVIEW_PLANT}/`;
const referencePlant = `/admin/plants/${process.env.BROWSER_CONSOLE_REFERENCE_PLANT}/`;
const proofWindow = Number(process.env.BROWSER_CONSOLE_PROOF_SECONDS);
const limitInput = (page: Page) =>
    page.getByRole("spinbutton", { name: "Recipients per plant" });
const saveLimit = (page: Page) =>
    page.getByRole("button", { name: "Save limit" });

async function setProofOffset(seconds: number) {
    const clock = process.env.BROWSER_CONSOLE_PROOF_CLOCK!;
    const next = clock + ".next";
    await writeFile(next, String(seconds));
    await rename(next, clock);
}

async function expireProof(page: Page) {
    await setProofOffset(proofWindow);
    await Promise.all(
        page
            .context()
            .pages()
            .map((tab) =>
                tab.evaluate((elapsed) => {
                    const now = performance.now.bind(performance);
                    Object.defineProperty(performance, "now", {
                        value: () => now() + elapsed,
                    });
                }, proofWindow * 1000),
            ),
    );
}

function requestsAt(page: Page, path: string) {
    const requests: Request[] = [];
    page.on("request", (request) => {
        if (new URL(request.url()).pathname === path) requests.push(request);
    });
    return requests;
}

function submittedFields(requests: Request[]) {
    return requests
        .filter((request) => request.method() === "POST")
        .map((request) => {
            const fields = new URLSearchParams(request.postData() ?? "");
            fields.delete("csrfmiddlewaretoken");
            return Object.fromEntries(fields);
        });
}

function proofMethods(requests: Request[]) {
    return requests.map((request) => request.method());
}

async function installPasskey(page: Page, context: BrowserContext) {
    const session = await context.newCDPSession(page);
    await session.send("WebAuthn.enable");
    const { authenticatorId } = await session.send(
        "WebAuthn.addVirtualAuthenticator",
        {
            options: {
                protocol: "ctap2",
                transport: "internal",
                hasResidentKey: true,
                hasUserVerification: true,
                isUserVerified: true,
                automaticPresenceSimulation: true,
            },
        },
    );
    const credential = JSON.parse(process.env.BROWSER_CONSOLE_CREDENTIAL!) as {
        credentialId: string;
        privateKey: string;
        userHandle: string;
    };
    await session.send("WebAuthn.addCredential", {
        authenticatorId,
        credential: {
            ...credential,
            rpId: "localhost",
            isResidentCredential: true,
            signCount: 0,
        },
    });
}

async function useSeededPasskey(page: Page, context: BrowserContext) {
    await installPasskey(page, context);
    await page.addInitScript(() => {
        Object.defineProperty(
            PublicKeyCredential,
            "isConditionalMediationAvailable",
            { value: () => Promise.resolve(false) },
        );
        const original = navigator.credentials.get.bind(navigator.credentials);
        Object.defineProperty(navigator.credentials, "get", {
            async value(options: CredentialRequestOptions) {
                const { dataset } = document.body;
                dataset.testPasskeyPrompts = String(
                    Number(dataset.testPasskeyPrompts ?? 0) + 1,
                );
                if (dataset.testHoldPasskey === "true") {
                    await new Promise<void>((resolve) => {
                        window.addEventListener(
                            "testreleasepasskey",
                            () => resolve(),
                            {
                                once: true,
                            },
                        );
                    });
                }
                if (dataset.testDismissPasskey === "true")
                    throw new DOMException("Dismissed", "NotAllowedError");
                return original(options);
            },
        });
    });
    await page.goto("/app/?next=/admin/");
    await page.getByRole("button", { name: "Sign in with a passkey" }).click();
    await expect(page).toHaveURL("/admin/");
}

async function confirmAtSettings(page: Page) {
    await page.goto("/admin/confirm/?next=/admin/settings/");
    await page.getByRole("button", { name: "Use passkey" }).click();
    await expect(page).toHaveURL(settings);
}

async function openSettingsAtFive(page: Page) {
    await confirmAtSettings(page);
    if ((await limitInput(page).inputValue()) !== "5") {
        await limitInput(page).fill("5");
        await saveLimit(page).click();
        await expect(
            page.getByText("5 recipients per plant", { exact: true }),
        ).toBeVisible();
    }
    await page.goto(settings);
    await expect(limitInput(page)).toHaveValue("5");
}

async function verticalGap(before: Locator, after: Locator) {
    await expect(before).toBeVisible();
    await expect(after).toBeVisible();
    const previous = (await before.boundingBox())!;
    const next = (await after.boundingBox())!;
    return next.y - previous.y - previous.height;
}

test.beforeEach(async () => {
    await setProofOffset(0);
});

async function addPasskey(page: Page, label: string) {
    await page.getByRole("link", { name: "Add a passkey" }).first().click();
    await expect(page).toHaveURL(addPage);
    await page.waitForLoadState();
    await page.getByLabel(/^(?:Passkey name|Name) \(optional\)$/).fill(label);
    await page.getByRole("button", { name: "Create passkey" }).click();
    await expect(
        page.getByText("Use the new passkey once to finish."),
    ).toBeVisible();
    await page.getByRole("button", { name: "Use passkey" }).click();
    await expect(page).toHaveURL(passkeys);
    await expect(
        page.getByText("Passkey added.", { exact: true }),
    ).toBeVisible();
}

async function signInWithPasskey(page: Page) {
    await page.goto(passkeys);
    await page.getByRole("button", { name: "Sign out", exact: true }).click();
    await page.getByRole("button", { name: "Sign in with a passkey" }).click();
    await expect(page).toHaveURL("/admin/");
}

async function checkConsole(page: Page, language: string) {
    await expect(page.locator("html")).toHaveAttribute("lang", language);
    await expect(page.locator("script:not([src])")).toHaveCount(0);
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        ),
    ).toBe(true);
    expect(
        await page.evaluate(
            () =>
                (window as Window & { cspViolations?: string[] })
                    .cspViolations ?? [],
        ),
    ).toEqual([]);
}

test("the operator adds, confirms with and removes passkeys under the console policy", async ({
    page,
    context,
    baseURL,
}) => {
    const violations = await recordCspViolations(page);
    const cdp = await context.newCDPSession(page);
    await cdp.send("WebAuthn.enable");
    const addAuthenticator = async () =>
        (
            await cdp.send("WebAuthn.addVirtualAuthenticator", {
                options: {
                    protocol: "ctap2",
                    transport: "internal",
                    hasResidentKey: true,
                    hasUserVerification: true,
                    isUserVerified: true,
                    automaticPresenceSimulation: true,
                },
            })
        ).authenticatorId;
    const phone = await addAuthenticator();
    await page.addInitScript(() => {
        Object.defineProperty(
            PublicKeyCredential,
            "isConditionalMediationAvailable",
            {
                value: () => Promise.resolve(false),
            },
        );
        const original = navigator.credentials.get.bind(navigator.credentials);
        Object.defineProperty(navigator.credentials, "get", {
            value: (options: CredentialRequestOptions) =>
                document.body.hasAttribute("data-dismiss-passkey")
                    ? Promise.reject(
                          new DOMException("Dismissed", "NotAllowedError"),
                      )
                    : original(options),
        });
    });

    await signInToConsole(
        page,
        process.env.BROWSER_OPERATOR_EMAIL!,
        process.env.BROWSER_OPERATOR_PASSWORD!,
        process.env.BROWSER_OPERATOR_CODES!,
    );
    await expect(
        page.getByRole("link", { name: "Add a passkey" }),
    ).toBeVisible();
    await addPasskey(page, name);
    await signInWithPasskey(page);

    const reason = "Check the forecast";
    const entryRequests: string[] = [];
    page.on("request", (request) => {
        if (new URL(request.url()).pathname === workspace + "open/")
            entryRequests.push(request.method());
    });
    await page.goto(workspace);
    await page.getByLabel(/^Reason/).fill(reason);
    await page.evaluate(() =>
        document.body.setAttribute("data-dismiss-passkey", ""),
    );
    const start = page.getByRole("button", { name: "Start support visit" });
    await start.click();
    const feedback = page.locator("[data-passkey-feedback]");
    await expect(feedback).toBeVisible();
    await expect(feedback).toHaveText("No passkey was used. Try again.");
    await expect(start).toBeFocused();
    await expect(page.getByLabel(/^Reason/)).toHaveValue(reason);
    expect(entryRequests).toEqual([]);
    await page.evaluate(() =>
        document.body.removeAttribute("data-dismiss-passkey"),
    );
    await start.click();
    await expect(page).toHaveURL(
        "/app/w/" + process.env.BROWSER_OPERATOR_TENANT + "/",
    );
    expect(entryRequests).toEqual(["POST"]);

    // The phone is lost: the computer adds its own passkey and alone signs in, confirms and
    // removes the phone's.
    await cdp.send("WebAuthn.removeVirtualAuthenticator", {
        authenticatorId: phone,
    });
    await addAuthenticator();
    await page.goto(passkeys);
    await addPasskey(page, "Computer");
    const removal = await page
        .getByRole("link", { name: "Remove " + name, exact: true })
        .getAttribute("href");
    expect(removal).toBeTruthy();
    await page.setViewportSize({ width: 320, height: 812 });
    for (const language of ["en", "tr"]) {
        await context.addCookies([
            { name: "pyracast_language", value: language, url: baseURL! },
        ]);
        const list = await page.goto(passkeys);
        expect(list?.headers()["content-security-policy"]).toContain(
            "script-src",
        );
        await checkConsole(page, language);
        const remove = language === "en" ? "Remove " : "Kaldır ";
        await expect(
            page.getByRole("link", { name: remove + name, exact: true }),
        ).toBeVisible();
        await expect(
            page.getByRole("link", { name: remove + "Computer", exact: true }),
        ).toBeVisible();
        await page.goto(addPage);
        await expect(
            page.getByRole("heading", {
                name:
                    language === "en" ? "Add a passkey" : "Geçiş anahtarı ekle",
            }),
        ).toBeVisible();
        await checkConsole(page, language);
        await page.goto("/admin/confirm/?next=/admin/passkeys/");
        await expect(
            page.getByRole("button", {
                name:
                    language === "en"
                        ? "Use passkey"
                        : "Geçiş anahtarını kullan",
            }),
        ).toBeVisible();
        await checkConsole(page, language);
        await page.goto(removal!);
        await expect(
            page.getByRole("heading", { name: new RegExp(name) }),
        ).toBeVisible();
        await checkConsole(page, language);
    }
    await context.addCookies([
        { name: "pyracast_language", value: "en", url: baseURL! },
    ]);
    await page.setViewportSize({ width: 1280, height: 812 });
    await signInWithPasskey(page);
    await context.addCookies([
        { name: "pyracast_language", value: "tr", url: baseURL! },
    ]);
    await page.setViewportSize({ width: 320, height: 812 });
    await page.goto(removal!);
    await page.getByRole("button", { name: "Geçiş anahtarını kaldır" }).click();
    await expect(page).toHaveURL(passkeys);
    await expect(
        page.getByText("Geçiş anahtarı kaldırıldı.", { exact: true }),
    ).toBeVisible();
    await expect(page.getByRole("link", { name: /^Kaldır/ })).toHaveCount(0);
    await checkConsole(page, "tr");
    expect(violations).toEqual([]);
});

test("the console spaces flash, confirmation and bridge notices together", async ({
    page,
}) => {
    await signInToConsole(
        page,
        process.env.BROWSER_BRIDGE_EMAIL!,
        process.env.BROWSER_OPERATOR_PASSWORD!,
        process.env.BROWSER_BRIDGE_CODES!.split(",").slice(0, 2).join(","),
    );
    await page.goto(settings);
    const token = await limitInput(page)
        .locator("xpath=ancestor::form")
        .locator('[name="csrfmiddlewaretoken"]')
        .inputValue();
    const saved = await limitInput(page).inputValue();
    const flash = await page.request.post(settings, {
        form: {
            csrfmiddlewaretoken: token,
            max_recipients: saved,
            expected_max_recipients: saved,
        },
        headers: { Referer: page.url() },
        maxRedirects: 0,
    });
    expect(flash.status()).toBe(302);
    await setProofOffset(proofWindow);
    await page.goto(settings);
    const notice = page.getByRole("status").filter({
        hasText: `The recipient limit is already ${saved}.`,
    });
    const confirmation = page.getByRole("status").filter({
        hasText: "Changes need a recent confirmation with your authenticator.",
    });
    const bridge = page.getByRole("status").filter({
        hasText: "Protect the console with a passkey.",
    });
    const firstPanel = page.getByRole("region", {
        name: "Forecast email",
        exact: true,
    });
    for (const width of [320, 1280]) {
        await page.setViewportSize({ width, height: 812 });
        expect(await verticalGap(notice, confirmation)).toBe(8);
        expect(await verticalGap(confirmation, bridge)).toBe(8);
        expect(await verticalGap(bridge, firstPanel)).toBe(24);
    }
    const confirm = confirmation.getByRole("link", {
        name: "Confirm with your authenticator",
    });
    await confirm.focus();
    await page.keyboard.press("Tab");
    await expect(
        bridge.getByRole("link", { name: "Add a passkey" }),
    ).toBeFocused();
});

test("support passkey feedback adds space above Reason only while visible", async ({
    page,
    context,
}) => {
    await useSeededPasskey(page, context);
    await page.goto(workspace);
    const reason = page.getByLabel(/^Reason/);
    const label = page.locator("label").filter({ hasText: "Reason" });
    const form = reason.locator("xpath=ancestor::form");
    const feedback = form.getByRole("alert");
    const start = page.getByRole("button", { name: "Start support visit" });
    const top = async (element: Locator) => (await element.boundingBox())!.y;
    const widths = [320, 1280];
    for (const width of widths) {
        await page.setViewportSize({ width, height: 812 });
        await expect(feedback).toBeHidden();
        expect((await top(label)) - (await top(form))).toBe(0);
    }
    await reason.fill("Review the current forecast");
    await page.locator("body").evaluate((body) => {
        body.dataset.testDismissPasskey = "true";
    });
    await start.press("Enter");
    await expect(feedback).toBeVisible();
    await expect(feedback).toHaveText("No passkey was used. Try again.");
    for (const width of widths) {
        await page.setViewportSize({ width, height: 812 });
        expect(await verticalGap(feedback, label)).toBeGreaterThanOrEqual(8);
    }
    await expect(start).toBeFocused();
    await expect(reason).toHaveValue("Review the current forecast");
});

test("the last passkey warning is spaced from Add and empty notices take no room", async ({
    page,
    context,
}) => {
    await useSeededPasskey(page, context);
    await confirmAtSettings(page);
    await page.goto(settings);
    const main = page.getByRole("main");
    const heading = main.locator("header").first();
    const firstPanel = main.getByRole("region", {
        name: "Forecast email",
        exact: true,
    });
    await expect(main.getByRole("status")).toHaveCount(0);
    for (const width of [320, 1280]) {
        await page.setViewportSize({ width, height: 812 });
        expect(await verticalGap(heading, firstPanel)).toBe(24);
    }

    await page.goto(
        `/admin/passkeys/${process.env.BROWSER_CONSOLE_LAST_KEY}/removal/`,
    );
    const warning = main.getByRole("status").filter({
        hasText: "Add another passkey first.",
    });
    const add = main.getByRole("link", { name: "Add a passkey", exact: true });
    for (const width of [320, 1280]) {
        await page.setViewportSize({ width, height: 812 });
        expect(await verticalGap(warning, add)).toBeGreaterThanOrEqual(8);
    }
    await main.getByRole("link", { name: "Passkeys", exact: true }).focus();
    await page.keyboard.press("Tab");
    await expect(add).toBeFocused();
});

test("an expired open Settings page confirms once and saves the typed draft once", async ({
    page,
    context,
}) => {
    await useSeededPasskey(page, context);
    await openSettingsAtFive(page);
    await expect(
        page.getByRole("link", { name: "Confirm with your passkey" }),
    ).toHaveCount(0);
    const saves = requestsAt(page, settings);
    const proofs = requestsAt(page, proof);
    const body = page.locator("body");
    const save = saveLimit(page);
    await limitInput(page).fill("6");
    await expireProof(page);
    await body.evaluate((element) => {
        element.dataset.testDismissPasskey = "true";
    });
    await save.press("Enter");
    const feedback = page.getByRole("main").getByRole("alert");
    await expect(feedback).toBeVisible();
    await expect(feedback).toHaveText("No passkey was used. Try again.");
    await expect(save).toBeFocused();
    await expect(limitInput(page)).toHaveValue("6");
    expect(proofMethods(proofs)).toEqual(["GET"]);
    expect(submittedFields(saves)).toEqual([]);
    await body.evaluate((element) => {
        delete element.dataset.testDismissPasskey;
        element.dataset.testHoldPasskey = "true";
    });
    await save.press("Enter");
    await expect(body).toHaveAttribute("data-test-passkey-prompts", "2");
    await save.press("Enter");
    await expect(body).toHaveAttribute("data-test-passkey-prompts", "2");
    expect(proofMethods(proofs)).toEqual(["GET", "GET"]);
    expect(submittedFields(saves)).toEqual([]);
    await body.evaluate((element) => {
        delete element.dataset.testHoldPasskey;
        window.dispatchEvent(new Event("testreleasepasskey"));
    });
    await expect(
        page.getByText("6 recipients per plant", { exact: true }),
    ).toBeVisible();
    expect(proofMethods(proofs)).toEqual(["GET", "GET", "POST"]);
    expect(submittedFields(saves)).toEqual([
        { max_recipients: "6", expected_max_recipients: "5" },
    ]);
    await page.reload();
    await expect(limitInput(page)).toHaveValue("6");
});

test("fresh proof saves Settings without an extra passkey prompt", async ({
    page,
    context,
}) => {
    await useSeededPasskey(page, context);
    await openSettingsAtFive(page);
    const saves = requestsAt(page, settings);
    const proofs = requestsAt(page, proof);
    await limitInput(page).fill("6");
    await saveLimit(page).press("Enter");
    await expect(
        page.getByText("6 recipients per plant", { exact: true }),
    ).toBeVisible();
    expect(proofMethods(proofs)).toEqual([]);
    expect(submittedFields(saves)).toEqual([
        { max_recipients: "6", expected_max_recipients: "5" },
    ]);
});

test("Settings refused as proof expires returns by GET without retrying the save", async ({
    page,
    context,
}) => {
    await useSeededPasskey(page, context);
    await openSettingsAtFive(page);
    const saves = requestsAt(page, settings);
    const proofs = requestsAt(page, proof);
    await page.route(settings, async (route) => {
        if (route.request().method() === "POST")
            await setProofOffset(proofWindow);
        await route.continue();
    });
    const refused = page.waitForResponse(
        (response) =>
            new URL(response.url()).pathname === settings &&
            response.request().method() === "POST",
    );
    await limitInput(page).fill("6");
    await saveLimit(page).click();
    expect((await refused).status()).toBe(403);
    await expect(
        page.getByText(
            "Nothing was saved. Confirm with your passkey, then submit the change again.",
        ),
    ).toBeVisible();
    expect(proofMethods(proofs)).toEqual([]);
    await page.waitForLoadState();
    await page.getByRole("button", { name: "Use passkey" }).click();
    await expect(page).toHaveURL(settings);
    await expect(limitInput(page)).toHaveValue("5");
    expect(proofMethods(proofs)).toEqual(["GET", "POST"]);
    expect(proofMethods(saves)).toEqual(["POST", "GET"]);
});

test("a code-bridge operator confirms a refused save and returns to the saved limit", async ({
    page,
}) => {
    const codes = process.env.BROWSER_BRIDGE_CODES!.split(",");
    await signInToConsole(
        page,
        process.env.BROWSER_BRIDGE_EMAIL!,
        process.env.BROWSER_OPERATOR_PASSWORD!,
        codes.slice(2, 4).join(","),
    );
    await page.goto(settings);
    const saved = await limitInput(page).inputValue();
    const saves = requestsAt(page, settings);
    await limitInput(page).fill("7");
    await setProofOffset(proofWindow);
    const refused = page.waitForResponse(
        (response) =>
            new URL(response.url()).pathname === settings &&
            response.request().method() === "POST",
    );
    await saveLimit(page).press("Enter");
    expect((await refused).status()).toBe(403);
    await expect(
        page.getByText(
            "Nothing was saved. Confirm with your authenticator, then submit the change again.",
        ),
    ).toBeVisible();
    await page.getByLabel("Authenticator or recovery code").fill(codes[4]!);
    await page.getByRole("button", { name: "Confirm", exact: true }).click();
    await expect(limitInput(page)).toHaveValue(saved);
    expect(proofMethods(saves)).toEqual(["POST", "GET"]);
});

const guardedForms = [
    {
        form: "new workspace",
        path: "/admin/workspaces/new/",
        button: "Create workspace",
        draft: [
            { label: /^Workspace name/, value: "Console inline workspace" },
        ],
        fields: { name: "Console inline workspace", language: "en" },
        saved: (page: Page) =>
            page.getByRole("heading", {
                name: "Console inline workspace",
                exact: true,
            }),
    },
    {
        form: "invitation",
        path: formWorkspace + "invitations/new/",
        button: "Send invitation",
        draft: [
            {
                label: /^Email address/,
                value: "inline-invitation@example.test",
            },
        ],
        fields: { email: "inline-invitation@example.test", language: "en" },
        saved: (page: Page) =>
            page.getByRole("status").filter({
                hasText:
                    "The invitation to inline-invitation@example.test is being sent;",
            }),
    },
    {
        form: "plant review",
        path: plantReview,
        button: "Validate connection",
        otherAction: "Approve plant",
        draft: [],
        fields: { action: "validate" },
        saved: (page: Page) =>
            page.getByRole("status").filter({
                hasText:
                    "The current provider connection is validated. The plant can now be approved.",
            }),
    },
];

for (const form of guardedForms) {
    test(`an initially stale ${form.form} confirms and submits the selected action from the keyboard`, async ({
        page,
        context,
    }) => {
        await useSeededPasskey(page, context);
        await page.goto(form.path);
        await expect(
            page.getByRole("link", { name: "Confirm with your passkey" }),
        ).toBeVisible();
        const writes = requestsAt(page, form.path);
        const proofs = requestsAt(page, proof);
        const invitationLanguage = page.getByLabel("Invitation language");
        if (form.draft.length > 0) await invitationLanguage.selectOption("en");
        for (const field of form.draft)
            await page.getByLabel(field.label).fill(field.value);
        if (form.otherAction)
            await expect(
                page.getByRole("button", { name: form.otherAction }),
            ).toBeEnabled();
        const body = page.locator("body");
        await body.evaluate((element) => {
            element.dataset.testHoldPasskey = "true";
        });
        await page
            .getByRole("button", { name: form.button, exact: true })
            .press("Enter");
        await expect(body).toHaveAttribute("data-test-passkey-prompts", "1");
        expect(proofMethods(proofs)).toEqual(["GET"]);
        expect(submittedFields(writes)).toEqual([]);
        for (const field of form.draft)
            await expect(page.getByLabel(field.label)).toHaveValue(field.value);
        await body.evaluate(() =>
            window.dispatchEvent(new Event("testreleasepasskey")),
        );
        await expect(form.saved(page)).toBeVisible();
        expect(proofMethods(proofs)).toEqual(["GET", "POST"]);
        expect(submittedFields(writes)).toMatchObject([form.fields]);
    });
}

test("historical Preview and Save each submit once with the original file after confirmation", async ({
    page,
    context,
}) => {
    await useSeededPasskey(page, context);
    const path = referencePlant + "historical-import/";
    await page.goto(path);
    const writes = requestsAt(page, path);
    const proofs = requestsAt(page, proof);
    const waitForUpload = () =>
        page.waitForResponse(
            (response) =>
                new URL(response.url()).pathname === path &&
                response.request().method() === "POST",
        );
    const file = page.getByLabel("Drop a Solcast file here or choose a file");
    const filename = "console-history.json";
    await file.setInputFiles({
        name: filename,
        mimeType: "application/json",
        buffer: Buffer.from(process.env.BROWSER_CONSOLE_HISTORY!),
    });
    const preview = page.getByRole("button", { name: "Preview file" });
    const save = page.getByRole("button", { name: "Save historical data" });
    const confirm = page.getByRole("checkbox", {
        name: "This is historical model data for the selected reference configuration.",
    });
    const body = page.locator("body");
    await body.evaluate((element) => {
        element.dataset.testHoldPasskey = "true";
    });
    await preview.press("Enter");
    await expect(body).toHaveAttribute("data-test-passkey-prompts", "1");
    await expect(file).toHaveValue(new RegExp(filename + "$"));
    await expect(preview).toBeEnabled();
    expect(writes).toHaveLength(0);
    const previewResponse = waitForUpload();
    await body.evaluate((element) => {
        delete element.dataset.testHoldPasskey;
        window.dispatchEvent(new Event("testreleasepasskey"));
    });
    const previewed = await previewResponse;
    expect(previewed.status()).toBe(200);
    expect(await previewed.json()).toMatchObject({
        can_save: true,
        token: expect.any(String),
    });
    await expect(save).toBeVisible();
    expect(writes.map((request) => request.method())).toEqual(["POST"]);
    expect(proofMethods(proofs)).toEqual(["GET", "POST"]);

    await confirm.check();
    await expireProof(page);
    const saveResponse = waitForUpload();
    await save.click();
    const saved = await saveResponse;
    expect(saved.status()).toBe(200);
    expect(await saved.json()).toMatchObject({
        saved: true,
        created: true,
        interval_count: 1,
    });
    await expect(
        page.getByRole("status").filter({
            hasText: "Historical data saved.",
        }),
    ).toBeVisible();
    await expect(body).toHaveAttribute("data-test-passkey-prompts", "2");
    await expect(file).toHaveValue(new RegExp(filename + "$"));
    expect(writes.map((request) => request.method())).toEqual(["POST", "POST"]);
    expect(proofMethods(proofs)).toEqual(["GET", "POST", "GET", "POST"]);
});

test("retrospective Start confirms once and sends the selected dates once", async ({
    page,
    context,
}) => {
    await useSeededPasskey(page, context);
    const path = referencePlant + "retrospective/";
    await page.goto(path);
    const firstDay = page.getByLabel("First day");
    const lastDay = page.getByLabel("Last day");
    const start = page.getByRole("button", {
        name: "Start calculation",
        exact: true,
    });
    const writes = requestsAt(page, path);
    const proofs = requestsAt(page, proof);
    await firstDay.fill("2026-11-24");
    await lastDay.fill("2026-11-25");
    await expect(start).toBeEnabled();
    const body = page.locator("body");
    await body.evaluate((element) => {
        element.dataset.testHoldPasskey = "true";
    });
    await start.press("Enter");
    await expect(body).toHaveAttribute("data-test-passkey-prompts", "1");
    await expect(start).toBeEnabled();
    await expect(firstDay).toHaveValue("2026-11-24");
    await expect(lastDay).toHaveValue("2026-11-25");
    expect(submittedFields(writes)).toEqual([]);
    await body.evaluate(() =>
        window.dispatchEvent(new Event("testreleasepasskey")),
    );
    await expect(page).toHaveURL(/\/retrospective\/\?request=\d+$/);
    expect(proofMethods(proofs)).toEqual(["GET", "POST"]);
    expect(submittedFields(writes)).toMatchObject([
        { first_day: "2026-11-24", last_day: "2026-11-25" },
    ]);
});

test("two Settings tabs keep independent proposals and reject an intervening limit change", async ({
    page,
    context,
}) => {
    await useSeededPasskey(page, context);
    await openSettingsAtFive(page);
    const second = await context.newPage();
    await installPasskey(second, context);
    await second.goto(settings);
    await limitInput(page).fill("6");
    await limitInput(second).fill("7");
    const secondSaves = requestsAt(second, settings);
    const proofs = requestsAt(second, proof);
    await saveLimit(page).click();
    await expect(
        page.getByText("6 recipients per plant", { exact: true }),
    ).toBeVisible();
    await expect(limitInput(second)).toHaveValue("7");
    await expireProof(page);
    await saveLimit(second).click();
    await expect(
        second.getByText(
            "The settings changed. Reload this page before saving.",
            { exact: true },
        ),
    ).toBeVisible();
    await expect(limitInput(second)).toHaveValue("7");
    await expect(
        second.getByText("6 recipients per plant", { exact: true }),
    ).toBeVisible();
    const saved = await second.goto(settings);
    expect(saved?.request().method()).toBe("GET");
    await expect(limitInput(second)).toHaveValue("6");
    expect(proofMethods(proofs)).toEqual(["GET", "POST"]);
    expect(submittedFields(secondSaves)).toEqual([
        { max_recipients: "7", expected_max_recipients: "5" },
    ]);
});

test("an expired pause acknowledgment requires reviewing the affected plants and acknowledging again", async ({
    page,
    context,
}) => {
    await useSeededPasskey(page, context);
    await openSettingsAtFive(page);
    const saves = requestsAt(page, settings);
    const proofs = requestsAt(page, proof);
    const pause = page.getByRole("checkbox", {
        name: "Pause the forecast email of the plants listed above",
    });
    const review = limitInput(page).locator("xpath=ancestor::form");
    await limitInput(page).fill("3");
    await saveLimit(page).click();
    await expect(
        review.getByRole("link", { name: "Ridge plant" }),
    ).toBeVisible();
    await expect(
        review.getByRole("link", { name: "Valley plant" }),
    ).toHaveCount(0);
    await pause.check();
    await limitInput(page).fill("2");
    await expect(pause).toBeChecked();
    await expireProof(page);
    await saveLimit(page).click();
    await expect(
        review.getByRole("link", { name: "Ridge plant" }),
    ).toBeVisible();
    await expect(
        review.getByRole("link", { name: "Valley plant" }),
    ).toBeVisible();
    await expect(pause).not.toBeChecked();
    await expect(limitInput(page)).toHaveValue("2");
    await expect(
        page.getByText("5 recipients per plant", { exact: true }),
    ).toBeVisible();
    expect(proofMethods(proofs)).toEqual(["GET", "POST"]);
    expect(submittedFields(saves)).toEqual([
        { max_recipients: "3", expected_max_recipients: "5" },
        { max_recipients: "2", expected_max_recipients: "5" },
    ]);
    await pause.check();
    await saveLimit(page).press("Enter");
    await expect(
        page.getByText("2 recipients per plant", { exact: true }),
    ).toBeVisible();
    expect(proofMethods(proofs)).toEqual(["GET", "POST"]);
    expect(submittedFields(saves).at(-1)).toEqual({
        max_recipients: "2",
        expected_max_recipients: "5",
        confirm_pause: "on",
    });
    expect(submittedFields(saves)).toHaveLength(3);
});

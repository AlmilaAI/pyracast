import type { Page } from "@playwright/test";
import type { components } from "@/lib/schema";
import { accessibilityViolations } from "./support/accessibility";
import { errorBody } from "./support/errors";
import { expect, test } from "./support/test";
import {
    accountWith,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";

type Schemas = components["schemas"];
type FeedToken = Schemas["FeedTokenOutput"];

const NOW_ISO = "2027-01-05T07:20:00Z"; // 10:20 Europe/Istanbul
const TOMORROW = "2027-01-06";
const XLSX_MIME =
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";
const SAMPLE_SECRET = "pyr_feed_testSecretValue_9876543210abcdef_ONE_TIME";
const ROTATED_SECRET = "pyr_feed_rotatedSecretValue_0123456789fedcba_NEW";

async function watchCspAndConsole(page: Page) {
    const consoleErrors: string[] = [];
    page.on("pageerror", (error) => consoleErrors.push(error.message));
    page.on("console", (message) => {
        if (message.type() === "error") consoleErrors.push(message.text());
    });
    await page.addInitScript(() => {
        const list: string[] = [];
        (window as unknown as { __cspViolations?: string[] }).__cspViolations =
            list;
        window.addEventListener("securitypolicyviolation", (event) => {
            list.push(`${event.violatedDirective}: ${event.blockedURI}`);
        });
    });
    return async () => ({
        csp: await page.evaluate(
            () =>
                (window as unknown as { __cspViolations?: string[] })
                    .__cspViolations ?? [],
        ),
        consoleErrors,
    });
}

async function installMockClipboard(page: Page, fail = false) {
    await page.addInitScript((shouldFail: boolean) => {
        let copied = "";
        Object.defineProperty(navigator, "clipboard", {
            configurable: true,
            value: {
                writeText: (text: string) => {
                    if (shouldFail) {
                        return Promise.reject(
                            new DOMException("Denied", "NotAllowedError"),
                        );
                    }
                    copied = text;
                    return Promise.resolve();
                },
                readText: () => Promise.resolve(copied),
            },
        });
    }, fail);
}

async function setupPortfolioPage(
    page: Page,
    {
        language = "en",
        role = "admin",
        supportVisit = false,
        sites = "approved",
        viewport = { width: 1440, height: 900 },
    }: {
        language?: "en" | "tr";
        role?: "admin" | "viewer";
        supportVisit?: boolean;
        sites?: "approved" | "empty";
        viewport?: { width: number; height: number };
    } = {},
) {
    await page.setViewportSize(viewport);
    await page.clock.setFixedTime(new Date(NOW_ISO));
    const account = await mockApi(page);
    account.current = accountWith({
        language_preference: language,
        is_platform_account: supportVisit,
        can_admin: supportVisit,
    });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: {
                ...sessionIdentity(account.current),
                language,
                ...(supportVisit
                    ? {
                          support: {
                              visit_id: 9,
                              tenant_id: 1,
                              workspace: "Sunfield Energy",
                              editing: false,
                              ends_at: "2099-01-01T00:00:00Z",
                          },
                      }
                    : {}),
            },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([tenantRow({ id: 1, name: "Sunfield Energy", role })]),
        }),
    );
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged(
                sites === "empty"
                    ? [
                          {
                              ...region,
                              id: 11,
                              name: "Pending Site",
                              status: "pending",
                              plant: null,
                          },
                      ]
                    : [
                          {
                              ...region,
                              id: 11,
                              name: "Antalya GES",
                              status: "approved",
                              plant: {
                                  ...plant,
                                  id: 21,
                                  name: "Antalya GES 1",
                              },
                          },
                          {
                              ...region,
                              id: 12,
                              name: "Konya GES",
                              status: "approved",
                              plant: {
                                  ...plant,
                                  id: 22,
                                  name: "Konya GES 2",
                              },
                          },
                      ],
            ),
        }),
    );
    return account;
}

async function openPortfolioPanel(page: Page) {
    const toggle = page.locator("[data-portfolio-exports-toggle]");
    await expect(toggle).toBeVisible();
    await toggle.click();
    const panel = page.locator("[data-portfolio-export-panel]");
    await expect(panel).toBeVisible();
    return panel;
}

function makeToken(overrides: Partial<FeedToken> = {}): FeedToken {
    return {
        id: 101,
        name: "Desk Excel",
        generation: 1,
        created_at: "2027-01-01T08:00:00Z",
        rotated_at: null,
        expires_at: "2027-04-01T08:00:00Z",
        last_used_at: "2027-01-05T06:45:00Z",
        revoked_at: null,
        ...overrides,
    };
}

test("lazy-loads export panel, downloads .xlsx and .csv with date picker, disables in-flight, and validates date bounds", async ({
    page,
}) => {
    const checkHygiene = await watchCspAndConsole(page);
    await setupPortfolioPage(page, { language: "en" });

    let feedTokenFetches = 0;
    await page.route("**/api/tenants/1/feed-tokens/", (route) => {
        feedTokenFetches += 1;
        return route.fulfill({ json: { tokens: [] } });
    });

    const requestedUrls: string[] = [];
    let releaseXlsx!: () => void;
    const xlsxGate = new Promise<void>((resolve) => {
        releaseXlsx = resolve;
    });

    await page.route("**/api/tenants/1/portfolio.xlsx**", async (route) => {
        requestedUrls.push(route.request().url());
        await xlsxGate;
        await route.fulfill({
            status: 200,
            headers: {
                "Content-Type": XLSX_MIME,
                "Content-Disposition":
                    'attachment; filename="pyracast-w1-sunfield-2027-01-06-portfolio-forecast.xlsx"',
            },
            body: Buffer.from("PK\x03\x04fake-xlsx-content"),
        });
    });

    await page.route("**/api/tenants/1/portfolio.csv**", async (route) => {
        requestedUrls.push(route.request().url());
        await route.fulfill({
            status: 200,
            headers: {
                "Content-Type": "text/csv; charset=utf-8",
                "Content-Disposition":
                    'attachment; filename="pyracast-w1-sunfield-2027-01-07-portfolio.csv"',
            },
            body: Buffer.from(
                "\ufeffdelivery_date,start_time\r\n2027-01-07,09:00\r\n",
            ),
        });
    });

    await page.goto("/app/w/1/");
    await expect(
        page.getByRole("heading", { name: "Plants", level: 1 }),
    ).toBeVisible();
    // Panel is lazy-loaded: feed tokens are NOT fetched until opened.
    expect(feedTokenFetches).toBe(0);

    const panel = await openPortfolioPanel(page);
    await expect.poll(() => feedTokenFetches).toBe(1);

    const dateInput = panel.getByLabel("Delivery day", { exact: true });
    await expect(dateInput).toHaveValue(TOMORROW);
    const fontVariant = await dateInput.evaluate(
        (el) => getComputedStyle(el).fontVariantNumeric,
    );
    expect(fontVariant).toContain("tabular-nums");

    // Download .xlsx and verify in-flight disabled state + aria-busy.
    const xlsxBtn = panel.locator('[data-portfolio-download="xlsx"]');
    const csvBtn = panel.locator('[data-portfolio-download="csv"]');
    const xlsxDownload = page.waitForEvent("download");
    await xlsxBtn.click();

    await expect(xlsxBtn).toBeDisabled();
    await expect(xlsxBtn).toHaveAttribute("aria-busy", "true");
    await expect(csvBtn).toBeDisabled();

    releaseXlsx();
    const xlsxFile = await xlsxDownload;
    expect(xlsxFile.suggestedFilename()).toBe(
        "pyracast-w1-sunfield-2027-01-06-portfolio-forecast.xlsx",
    );
    await expect(xlsxBtn).toBeEnabled();

    // Change date to 2027-01-07 and download .csv.
    await dateInput.fill("2027-01-07");
    const csvDownload = page.waitForEvent("download");
    await csvBtn.click();
    const csvFile = await csvDownload;
    expect(csvFile.suggestedFilename()).toBe(
        "pyracast-w1-sunfield-2027-01-07-portfolio.csv",
    );

    // Out-of-range date shows inline error without hitting backend.
    await dateInput.fill("2028-01-01");
    await xlsxBtn.click();
    await expect(dateInput).toHaveAttribute("aria-invalid", "true");
    await expect(dateInput).toBeFocused();
    expect(requestedUrls).toHaveLength(2);
    expect(requestedUrls[0]).toContain("date=2027-01-06");
    expect(requestedUrls[1]).toContain("date=2027-01-07");
    for (const url of requestedUrls) {
        expect(url).not.toContain("pyr_feed_");
    }

    const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth - window.innerWidth,
    );
    expect(overflow).toBeLessThanOrEqual(0);
    expect(await accessibilityViolations(page)).toEqual([]);
    const hygiene = await checkHygiene();
    expect(hygiene.csp).toEqual([]);
    expect(hygiene.consoleErrors).toEqual([]);
});

test("handles empty portfolio and download 403, 404, 429, 500 errors cleanly", async ({
    page,
}) => {
    await setupPortfolioPage(page, { language: "en", sites: "empty" });
    await page.route("**/api/tenants/1/feed-tokens/", (route) =>
        route.fulfill({ json: { tokens: [] } }),
    );

    await page.goto("/app/w/1/");
    const emptyPanel = await openPortfolioPanel(page);
    await expect(emptyPanel.locator("[data-portfolio-empty]")).toBeVisible();
    await expect(
        emptyPanel.locator('[data-portfolio-download="xlsx"]'),
    ).toBeDisabled();
    await expect(
        emptyPanel.locator('[data-portfolio-download="csv"]'),
    ).toBeDisabled();

    // Now test error responses with approved plants.
    await setupPortfolioPage(page, { language: "en", sites: "approved" });
    await page.route("**/api/tenants/1/feed-tokens/", (route) =>
        route.fulfill({ json: { tokens: [] } }),
    );
    let nextError: { status: number; body: Record<string, unknown> } = {
        status: 429,
        body: {
            ...errorBody("throttled", "Too many requests."),
            retry_after: 15,
        },
    };
    await page.route("**/api/tenants/1/portfolio.xlsx**", (route) =>
        route.fulfill({ status: nextError.status, json: nextError.body }),
    );
    await page.route("**/api/tenants/1/portfolio.csv**", (route) =>
        route.fulfill({ status: nextError.status, json: nextError.body }),
    );

    await page.goto("/app/w/1/");
    const panel = await openPortfolioPanel(page);
    const errorBox = panel.locator("[data-portfolio-download-error]");

    // 429 with retry_after
    await panel.locator('[data-portfolio-download="xlsx"]').click();
    await expect(errorBox).toContainText(
        "Too many requests. Try again in 15 s.",
    );

    // 403 forbidden
    nextError = {
        status: 403,
        body: errorBody("permission_denied", "Workspace access denied."),
    };
    await panel.locator('[data-portfolio-download="csv"]').click();
    await expect(errorBox).toContainText("Workspace access denied.");

    // 404 not found
    nextError = {
        status: 404,
        body: errorBody("not_found", "Workspace not found."),
    };
    await panel.locator('[data-portfolio-download="xlsx"]').click();
    await expect(errorBox).toContainText("Workspace not found.");

    // 500 server error
    nextError = {
        status: 500,
        body: errorBody("server_error", "Server busy."),
    };
    await panel.locator('[data-portfolio-download="csv"]').click();
    await expect(errorBox).toContainText("Server busy.");
});

test("lists tokens, validates blank/duplicate labels, mints one-time secret with Power Query setup, scrubs secret on close, and checks mobile 390px + axe + CSP", async ({
    page,
}) => {
    const checkHygiene = await watchCspAndConsole(page);
    await installMockClipboard(page, false);
    await setupPortfolioPage(page, {
        language: "tr",
        viewport: { width: 390, height: 844 },
    });

    const tokens: FeedToken[] = [
        makeToken({ id: 101, name: "Masa Excel" }),
        makeToken({
            id: 102,
            name: "Eski Anahtar",
            revoked_at: "2027-01-03T10:00:00Z",
            last_used_at: null,
        }),
        makeToken({
            id: 103,
            name: "Süresi Dolan",
            expires_at: "2026-12-31T08:00:00Z",
            last_used_at: null,
        }),
    ];

    await page.route("**/api/tenants/1/feed-tokens/", (route) => {
        if (route.request().method() === "GET") {
            return route.fulfill({ json: { tokens } });
        }
        const body = route.request().postDataJSON() as { name: string };
        const created: Schemas["FeedTokenSecretOutput"] = {
            id: 104,
            name: body.name,
            generation: 1,
            created_at: NOW_ISO,
            rotated_at: null,
            expires_at: "2027-04-05T07:20:00Z",
            last_used_at: null,
            revoked_at: null,
            token: SAMPLE_SECRET,
        };
        tokens.unshift({
            id: created.id,
            name: created.name,
            generation: created.generation,
            created_at: created.created_at,
            rotated_at: created.rotated_at,
            expires_at: created.expires_at,
            last_used_at: created.last_used_at,
            revoked_at: created.revoked_at,
        });
        return route.fulfill({ status: 201, json: created });
    });

    await page.goto("/app/w/1/");
    const panel = await openPortfolioPanel(page);

    await expect(panel.locator('[data-feed-token="101"]')).toHaveAttribute(
        "data-token-status",
        "active",
    );
    await expect(panel.locator('[data-feed-token="102"]')).toHaveAttribute(
        "data-token-status",
        "revoked",
    );
    await expect(panel.locator('[data-feed-token="103"]')).toHaveAttribute(
        "data-token-status",
        "expired",
    );
    // Revoked token has no Rotate/Revoke buttons.
    await expect(
        panel.locator('[data-feed-token="102"]').getByRole("button"),
    ).toHaveCount(0);

    // Touch target >= 44px on mobile 390px.
    const createBtn = panel.locator("[data-feed-create-btn]");
    expect(
        await createBtn.evaluate((el) => (el as HTMLElement).offsetHeight),
    ).toBeGreaterThanOrEqual(44);

    // Blank label rejected client-side.
    const nameInput = panel.getByLabel("Anahtar adı", { exact: true });
    await nameInput.fill("   ");
    await createBtn.click();
    await expect(panel.locator("[data-token-name-error]")).toContainText(
        "Anahtar için bir ad girin.",
    );
    await expect(nameInput).toBeFocused();

    // Duplicate active label rejected client-side.
    await nameInput.fill("masa   excel");
    await createBtn.click();
    await expect(panel.locator("[data-token-name-error]")).toContainText(
        "Bu adla etkin bir anahtar zaten var.",
    );

    // Reusing a revoked token name succeeds and opens one-time secret dialog.
    await nameInput.fill("Eski Anahtar");
    await createBtn.click();

    const secretDialog = page.locator("dialog[data-feed-secret-dialog]");
    await expect(secretDialog).toBeVisible();
    await expect(secretDialog.locator("[data-feed-secret-value]")).toHaveText(
        SAMPLE_SECRET,
    );
    await expect(
        secretDialog.locator("[data-feed-dialog-username]"),
    ).toHaveText("pyracast");
    await expect(secretDialog.locator("[data-feed-dialog-url]")).toContainText(
        "/api/feeds/1/portfolio.csv",
    );
    await expect(secretDialog).toContainText("Yalnızca bir kez gösterilir");
    await expect(secretDialog).toContainText("/api/feeds/1/portfolio.xlsx");

    // Copy token succeeds and updates status live region.
    await secretDialog.locator('[data-copy-control="secret"]').click();
    await expect(
        secretDialog.locator('[data-copy-status="secret"]'),
    ).toContainText("Kopyalandı");
    const clipboardText = await page.evaluate(() =>
        navigator.clipboard.readText(),
    );
    expect(clipboardText).toBe(SAMPLE_SECRET);

    // Zero overflow at 390px, zero axe violations WHILE dialog is open, zero CSP errors.
    const mobileOverflow = await page.evaluate(
        () => document.documentElement.scrollWidth - window.innerWidth,
    );
    expect(mobileOverflow).toBeLessThanOrEqual(0);
    expect(await accessibilityViolations(page)).toEqual([]);

    // Closing via Escape immediately clears secret from DOM and restores focus.
    await page.keyboard.press("Escape");
    await expect(secretDialog).toBeHidden();
    const domHtml = await page.evaluate(
        () => document.documentElement.innerHTML,
    );
    expect(domHtml).not.toContain(SAMPLE_SECRET);
    expect(page.url()).not.toContain(SAMPLE_SECRET);

    const hygiene = await checkHygiene();
    expect(hygiene.csp).toEqual([]);
    expect(hygiene.consoleErrors).toEqual([]);
});

test("reports copy failure clearly when clipboard permission is denied", async ({
    page,
}) => {
    await installMockClipboard(page, true);
    await setupPortfolioPage(page, { language: "en" });
    await page.route("**/api/tenants/1/feed-tokens/", (route) =>
        route.fulfill({ json: { tokens: [] } }),
    );

    await page.goto("/app/w/1/");
    const panel = await openPortfolioPanel(page);
    await panel.locator('[data-copy-control="panel-url"]').click();
    await expect(panel.locator('[data-copy-status="panel-url"]')).toContainText(
        "Copy failed",
    );
});

test("confirms rotate and revoke via native dialogs, handles 404/409/429 errors, and enforces active token limit", async ({
    page,
}) => {
    await installMockClipboard(page, false);
    await setupPortfolioPage(page, { language: "en" });

    let tokens: FeedToken[] = [
        makeToken({ id: 101, name: "Desk Excel", generation: 1 }),
    ];
    let rotateMode: "ok" | "409" | "429" = "ok";
    let revokeMode: "ok" | "404" = "ok";
    let rotatedGenSent: number | null = null;

    await page.route("**/api/tenants/1/feed-tokens/", (route) =>
        route.fulfill({ json: { tokens } }),
    );
    await page.route("**/api/tenants/1/feed-tokens/101/rotate/", (route) => {
        const body = route.request().postDataJSON() as {
            expected_generation: number;
        };
        rotatedGenSent = body.expected_generation;
        if (rotateMode === "409") {
            tokens = [
                makeToken({ id: 101, name: "Desk Excel", generation: 3 }),
            ];
            return route.fulfill({
                status: 409,
                json: errorBody("feed_token_changed", "Token changed."),
            });
        }
        if (rotateMode === "429") {
            return route.fulfill({
                status: 429,
                json: {
                    ...errorBody("throttled", "Too many requests."),
                    retry_after: 45,
                },
            });
        }
        const next: Schemas["FeedTokenSecretOutput"] = {
            ...tokens[0]!,
            generation: tokens[0]!.generation + 1,
            rotated_at: NOW_ISO,
            expires_at: "2027-04-05T07:20:00Z",
            token: ROTATED_SECRET,
        };
        tokens = [{ ...next, token: undefined } as unknown as FeedToken];
        return route.fulfill({ status: 200, json: next });
    });
    await page.route("**/api/tenants/1/feed-tokens/101/", (route) => {
        if (revokeMode === "404") {
            tokens = [];
            return route.fulfill({
                status: 404,
                json: errorBody("not_found", "Not found."),
            });
        }
        tokens = [
            {
                ...tokens[0]!,
                revoked_at: NOW_ISO,
            },
        ];
        return route.fulfill({ status: 204 });
    });

    await page.goto("/app/w/1/");
    const panel = await openPortfolioPanel(page);

    // 1) Rotate confirmation -> Escape cancels and restores focus.
    const rotateBtn = panel.getByRole("button", { name: "Rotate Desk Excel" });
    await rotateBtn.click();
    const rotateDialog = page.locator(
        'dialog[data-feed-confirm-dialog="rotate"]',
    );
    await expect(rotateDialog).toBeVisible();
    await expect(
        rotateDialog.getByRole("button", { name: "Cancel", exact: true }),
    ).toBeFocused();
    await page.keyboard.press("Escape");
    await expect(rotateDialog).toBeHidden();
    await expect(rotateBtn).toBeFocused();

    // 2) Confirm rotate -> sends expected_generation=1 -> shows rotated secret -> Done scrubs DOM.
    await rotateBtn.click();
    await rotateDialog
        .getByRole("button", { name: "Rotate", exact: true })
        .click();
    await expect.poll(() => rotatedGenSent).toBe(1);
    const secretDialog = page.locator("dialog[data-feed-secret-dialog]");
    await expect(secretDialog).toBeVisible();
    await expect(secretDialog.locator("[data-feed-secret-value]")).toHaveText(
        ROTATED_SECRET,
    );
    // The browser queues the close event after hiding the dialog.
    await secretDialog.evaluate((dialog) => {
        dialog.addEventListener(
            "close",
            (event) => event.stopImmediatePropagation(),
            {
                capture: true,
                once: true,
            },
        );
    });
    await secretDialog
        .getByRole("button", { name: "Done", exact: true })
        .click();
    await expect(secretDialog).toBeHidden();
    expect(
        await page.evaluate(() => document.documentElement.innerHTML),
    ).not.toContain(ROTATED_SECRET);
    await expect(panel.locator('[data-feed-token="101"]')).toContainText("v2");

    // 3) 409 conflict refreshes list to v3 and next rotate uses refreshed generation 3.
    rotateMode = "409";
    await rotateBtn.click();
    await page
        .locator('dialog[data-feed-confirm-dialog="rotate"]')
        .getByRole("button", { name: "Rotate", exact: true })
        .click();
    await expect(panel.locator("[data-feed-action-error]")).toContainText(
        "This token changed elsewhere. Check the updated list and try again.",
    );
    await expect(panel.locator('[data-feed-token="101"]')).toContainText("v3");

    // 4) 429 rate limit shows retry seconds and sends refreshed expected_generation=3.
    rotateMode = "429";
    await rotateBtn.click();
    await page
        .locator('dialog[data-feed-confirm-dialog="rotate"]')
        .getByRole("button", { name: "Rotate", exact: true })
        .click();
    await expect.poll(() => rotatedGenSent).toBe(3);
    await expect(panel.locator("[data-feed-action-error]")).toContainText(
        "Too many requests. Try again in 45 s.",
    );

    // 5) Revoke 404 refreshes list and shows not-found message.
    revokeMode = "404";
    await panel.getByRole("button", { name: "Revoke Desk Excel" }).click();
    await page
        .locator('dialog[data-feed-confirm-dialog="revoke"]')
        .getByRole("button", { name: "Revoke", exact: true })
        .click();
    await expect(panel.locator("[data-feed-action-error]")).toContainText(
        "This token no longer exists.",
    );
    await expect(panel.locator("[data-feed-empty]")).toBeVisible();

    // 6) Successful revoke updates row to Revoked, moves focus to section heading, and 10 active disables create.
    tokens = Array.from({ length: 10 }, (_, idx) =>
        makeToken({ id: 200 + idx, name: `Feed ${idx + 1}` }),
    );
    await page.route("**/api/tenants/1/feed-tokens/200/", (route) => {
        tokens = tokens.map((item) =>
            item.id === 200 ? { ...item, revoked_at: NOW_ISO } : item,
        );
        return route.fulfill({ status: 204 });
    });
    await page.reload();
    const fullPanel = await openPortfolioPanel(page);
    await expect(fullPanel.locator("[data-feed-active-count]")).toContainText(
        "10 / 10 active",
    );
    await expect(fullPanel.locator("[data-feed-limit-notice]")).toBeVisible();
    await expect(fullPanel.locator("[data-feed-create-btn]")).toBeDisabled();

    await fullPanel
        .getByRole("button", { name: "Revoke Feed 1", exact: true })
        .click();
    await page
        .locator('dialog[data-feed-confirm-dialog="revoke"]')
        .getByRole("button", { name: "Revoke", exact: true })
        .click();
    await expect(fullPanel.locator("[data-feed-revoked-notice]")).toContainText(
        "Token Feed 1 was revoked.",
    );
    await expect(fullPanel.locator('[data-feed-token="200"]')).toHaveAttribute(
        "data-token-status",
        "revoked",
    );
    await expect(
        fullPanel.getByRole("heading", { name: "Excel Power Query tokens" }),
    ).toBeFocused();
});

test("handles step-up reauthentication on token creation and resumes automatically", async ({
    page,
}) => {
    await setupPortfolioPage(page, { language: "en" });

    let reauthenticated = false;
    const tokens: FeedToken[] = [];

    await page.route("**/api/tenants/1/feed-tokens/", (route) => {
        if (route.request().method() === "GET") {
            return route.fulfill({ json: { tokens } });
        }
        if (!reauthenticated) {
            return route.fulfill({
                status: 401,
                json: {
                    status: 401,
                    data: { flows: [{ id: "reauthenticate" }] },
                    meta: { is_authenticated: true },
                    errors: [
                        {
                            code: "reauthentication_required",
                            message: "Confirm your password to continue.",
                        },
                    ],
                },
            });
        }
        const body = route.request().postDataJSON() as { name: string };
        const created: Schemas["FeedTokenSecretOutput"] = {
            id: 301,
            name: body.name,
            generation: 1,
            created_at: NOW_ISO,
            rotated_at: null,
            expires_at: "2027-04-05T07:20:00Z",
            last_used_at: null,
            revoked_at: null,
            token: SAMPLE_SECRET,
        };
        tokens.unshift({
            id: created.id,
            name: created.name,
            generation: created.generation,
            created_at: created.created_at,
            rotated_at: created.rotated_at,
            expires_at: created.expires_at,
            last_used_at: created.last_used_at,
            revoked_at: created.revoked_at,
        });
        return route.fulfill({ status: 201, json: created });
    });

    await page.route("**/api/auth/browser/v1/auth/reauthenticate", (route) => {
        reauthenticated = true;
        return route.fulfill({
            status: 200,
            json: { status: 200, meta: { is_authenticated: true }, data: {} },
        });
    });

    await page.goto("/app/w/1/");
    const panel = await openPortfolioPanel(page);
    await panel
        .getByLabel("Token name", { exact: true })
        .fill("Morning Desk Feed");
    await panel.locator("[data-feed-create-btn]").click();

    const stepUpRegion = panel.locator("[data-feed-step-up]");
    await expect(stepUpRegion).toBeVisible();
    await stepUpRegion
        .getByLabel("Current password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await stepUpRegion
        .getByRole("button", { name: "Confirm password", exact: true })
        .click();

    const secretDialog = page.locator("dialog[data-feed-secret-dialog]");
    await expect(secretDialog).toBeVisible();
    await expect(secretDialog.locator("[data-feed-secret-value]")).toHaveText(
        SAMPLE_SECRET,
    );
    await secretDialog
        .getByRole("button", { name: "Done", exact: true })
        .click();
    await expect(secretDialog).toBeHidden();
    await expect(panel.locator('[data-feed-token="301"]')).toContainText(
        "Morning Desk Feed",
    );
});

test("gates feed tokens for viewers and support visits while keeping portfolio downloads available", async ({
    page,
}) => {
    // 1) Viewer can download files, never queries feed-tokens, and sees admin-only notice.
    await setupPortfolioPage(page, { language: "en", role: "viewer" });
    let tokenReads = 0;
    await page.route("**/api/tenants/1/feed-tokens/**", (route) => {
        tokenReads += 1;
        return route.fulfill({
            status: 403,
            json: errorBody("workspace_admin_required", "Admin required."),
        });
    });
    await page.route("**/api/tenants/1/portfolio.csv**", (route) =>
        route.fulfill({
            status: 200,
            headers: {
                "Content-Type": "text/csv; charset=utf-8",
                "Content-Disposition":
                    'attachment; filename="pyracast-w1-sunfield-2027-01-06-portfolio.csv"',
            },
            body: Buffer.from("\ufeffdelivery_date,start_time\r\n"),
        }),
    );

    await page.goto("/app/w/1/");
    const viewerPanel = await openPortfolioPanel(page);
    await expect(
        viewerPanel.locator("[data-feed-tokens-restricted]"),
    ).toContainText(
        "Only workspace admins can manage Power Query feed tokens.",
    );
    expect(tokenReads).toBe(0);

    const download = page.waitForEvent("download");
    await viewerPanel.locator('[data-portfolio-download="csv"]').click();
    expect((await download).suggestedFilename()).toBe(
        "pyracast-w1-sunfield-2027-01-06-portfolio.csv",
    );

    // 2) Support visit also does not query feed-tokens and explains support restriction.
    await setupPortfolioPage(page, {
        language: "en",
        role: "admin",
        supportVisit: true,
    });
    await page.goto("/app/w/1/");
    const supportPanel = await openPortfolioPanel(page);
    await expect(
        supportPanel.locator("[data-feed-tokens-restricted]"),
    ).toContainText(
        "Feed tokens cannot be viewed or changed during a support visit.",
    );
    expect(tokenReads).toBe(0);
});

test("blocks closing export panel during delayed mint and cancels stale GET so created token is never overwritten", async ({
    page,
}) => {
    await page.clock.install({ time: new Date(NOW_ISO) });
    const account = await mockApi(page);
    account.current = accountWith({ language_preference: "en" });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "en" },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Sunfield Energy", role: "admin" }),
            ]),
        }),
    );
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    id: 11,
                    name: "Antalya GES",
                    status: "approved",
                    plant: { ...plant, id: 21, name: "Antalya GES 1" },
                },
            ]),
        }),
    );

    let getCount = 0;
    let releaseStaleGet!: () => void;
    const staleGetGate = new Promise<void>((resolve) => {
        releaseStaleGet = resolve;
    });
    let releaseMint!: () => void;
    const mintGate = new Promise<void>((resolve) => {
        releaseMint = resolve;
    });

    const initialTokens = [makeToken({ id: 101, name: "Existing Feed" })];

    await page.route("**/api/tenants/1/feed-tokens/", async (route) => {
        if (route.request().method() === "GET") {
            getCount += 1;
            if (getCount === 1) {
                return route.fulfill({ json: { tokens: initialTokens } });
            }
            // Hold second GET (triggered on visibilitychange after staleTime) so it resolves AFTER mint completes.
            await staleGetGate;
            return route.fulfill({ json: { tokens: initialTokens } });
        }
        await mintGate;
        const body = route.request().postDataJSON() as { name: string };
        return route.fulfill({
            status: 201,
            json: {
                id: 501,
                name: body.name,
                generation: 1,
                created_at: NOW_ISO,
                rotated_at: null,
                expires_at: "2027-04-05T07:20:00Z",
                last_used_at: null,
                revoked_at: null,
                token: SAMPLE_SECRET,
            },
        });
    });

    await page.goto("/app/w/1/");
    const panel = await openPortfolioPanel(page);
    await expect(panel.locator('[data-feed-token="101"]')).toBeVisible();

    // Close and reopen past staleTime (2s) so React Query starts background GET #2 while showing cached data.
    await page.locator("[data-portfolio-exports-toggle]").click();
    await expect(panel).toBeHidden();
    await page.clock.fastForward(3_000);
    await openPortfolioPanel(page);
    await expect.poll(() => getCount).toBe(2);

    // Start minting a new token while GET #2 is still in flight.
    await panel.getByLabel("Token name", { exact: true }).fill("New Desk Feed");
    await panel.locator("[data-feed-create-btn]").click();

    // While mint is in flight, both the panel toggle and Add plant button are disabled.
    await expect(
        page.locator("[data-portfolio-exports-toggle]"),
    ).toBeDisabled();
    await expect(
        page.getByRole("button", { name: "Add plant", exact: true }),
    ).toBeDisabled();

    // Complete mint -> secret dialog opens and toggle/Add plant re-enable.
    releaseMint();
    const secretDialog = page.locator("dialog[data-feed-secret-dialog]");
    await expect(secretDialog).toBeVisible();
    await expect(secretDialog.locator("[data-feed-secret-value]")).toHaveText(
        SAMPLE_SECRET,
    );

    // Now release the stale GET #2 (which only had token 101).
    releaseStaleGet();
    await secretDialog
        .getByRole("button", { name: "Done", exact: true })
        .click();
    await expect(secretDialog).toBeHidden();

    // Newly minted token 501 MUST remain in the list (stale GET was cancelled).
    await expect(panel.locator('[data-feed-token="501"]')).toBeVisible();
    await expect(panel.locator("[data-feed-active-count]")).toContainText(
        "2 / 10 active",
    );
});

test("verifies server list after unconfirmed write and blocks duplicate retry if verification fails", async ({
    page,
}) => {
    await setupPortfolioPage(page, { language: "en" });

    let tokens: FeedToken[] = [];
    let failGet = false;

    await page.route("**/api/tenants/1/feed-tokens/", (route) => {
        if (route.request().method() === "GET") {
            if (failGet) {
                return route.fulfill({
                    status: 503,
                    json: errorBody("busy", "Unavailable"),
                });
            }
            return route.fulfill({ json: { tokens } });
        }
        // Simulate server committing token 601 before network drops.
        tokens = [makeToken({ id: 601, name: "Dropped Reply Feed" })];
        return route.abort("failed");
    });

    await page.goto("/app/w/1/");
    const panel = await openPortfolioPanel(page);
    await expect(panel.locator("[data-feed-empty]")).toBeVisible();

    // 1) Network drops on POST, verification GET succeeds -> token 601 appears with honest guidance.
    await panel
        .getByLabel("Token name", { exact: true })
        .fill("Dropped Reply Feed");
    await panel.locator("[data-feed-create-btn]").click();

    await expect(panel.locator("[data-feed-action-error]")).toContainText(
        "Connection dropped before the server replied.",
    );
    await expect(panel.locator('[data-feed-token="601"]')).toBeVisible();

    // 2) If verification GET also fails, create stays disabled until reload succeeds.
    failGet = true;
    await panel
        .getByLabel("Token name", { exact: true })
        .fill("Second Dropped Feed");
    await panel.locator("[data-feed-create-btn]").click();
    await expect(panel.locator("[data-feed-action-error]")).toContainText(
        "list could not be checked",
    );
    await expect(panel.locator("[data-feed-create-btn]")).toBeDisabled();

    failGet = false;
    await panel.getByRole("button", { name: "Try again", exact: true }).click();
    await expect(panel.locator("[data-feed-create-btn]")).toBeEnabled();
});

test("updates Istanbul date bounds across midnight and flips expired tokens live", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2027-01-05T20:59:30Z") }); // 23:59:30 Europe/Istanbul
    const account = await mockApi(page);
    account.current = accountWith({ language_preference: "en" });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "en" },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Sunfield Energy", role: "admin" }),
            ]),
        }),
    );
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    id: 11,
                    name: "Antalya GES",
                    status: "approved",
                    plant: { ...plant, id: 21, name: "Antalya GES 1" },
                },
            ]),
        }),
    );
    await page.route("**/api/tenants/1/feed-tokens/", (route) =>
        route.fulfill({
            json: {
                tokens: [
                    makeToken({
                        id: 701,
                        name: "Expiring Soon",
                        expires_at: "2027-01-05T21:00:00Z", // expires at midnight Istanbul
                    }),
                ],
            },
        }),
    );
    await page.route("**/api/tenants/1/portfolio.csv**", (route) =>
        route.fulfill({
            status: 200,
            headers: {
                "Content-Type": "text/csv; charset=utf-8",
                "Content-Disposition":
                    'attachment; filename="pyracast-w1-sunfield-2027-01-08-portfolio.csv"',
            },
            body: Buffer.from("\ufeffdelivery_date,start_time\r\n"),
        }),
    );

    await page.goto("/app/w/1/");
    const panel = await openPortfolioPanel(page);
    const dateInput = panel.getByLabel("Delivery day", { exact: true });
    await expect(dateInput).toHaveAttribute("max", "2027-01-07");
    await expect(panel.locator('[data-feed-token="701"]')).toHaveAttribute(
        "data-token-status",
        "active",
    );
    await expect(panel.locator("[data-feed-active-count]")).toContainText(
        "1 / 10 active",
    );

    // Advance 90 seconds across Europe/Istanbul midnight (past 21:00:00Z).
    await page.clock.fastForward(90_000);
    await expect(dateInput).toHaveAttribute("max", "2027-01-08");
    await expect(panel.locator('[data-feed-token="701"]')).toHaveAttribute(
        "data-token-status",
        "expired",
    );
    await expect(panel.locator("[data-feed-active-count]")).toContainText(
        "0 / 10 active",
    );

    // Newly valid 2027-01-08 downloads cleanly.
    await dateInput.fill("2027-01-08");
    const download = page.waitForEvent("download");
    await panel.locator('[data-portfolio-download="csv"]').click();
    expect((await download).suggestedFilename()).toBe(
        "pyracast-w1-sunfield-2027-01-08-portfolio.csv",
    );
});

test("decodes UTF-8 Content-Disposition filenames, handles missing clipboard API, and clears copy feedback after timeout", async ({
    page,
}) => {
    await page.clock.install({ time: new Date(NOW_ISO) });
    await installMockClipboard(page, false);
    const account = await mockApi(page);
    account.current = accountWith({ language_preference: "en" });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "en" },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Güneş Enerji", role: "admin" }),
            ]),
        }),
    );
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    id: 11,
                    name: "Antalya GES",
                    status: "approved",
                    plant: { ...plant, id: 21, name: "Antalya GES 1" },
                },
            ]),
        }),
    );
    await page.route("**/api/tenants/1/feed-tokens/", (route) =>
        route.fulfill({ json: { tokens: [] } }),
    );
    await page.route("**/api/tenants/1/portfolio.csv**", (route) =>
        route.fulfill({
            status: 200,
            headers: {
                "Content-Type": "text/csv; charset=utf-8",
                "Content-Disposition":
                    "attachment; filename*=UTF-8''pyracast-w1-g%C3%BCne%C5%9F-2027-01-06-portfolio.csv",
            },
            body: Buffer.from("\ufeffdelivery_date,start_time\r\n"),
        }),
    );
    await page.route("**/api/tenants/1/portfolio.xlsx**", (route) =>
        route.fulfill({
            status: 200,
            headers: { "Content-Type": XLSX_MIME },
            body: Buffer.from("PK\x03\x04fake-xlsx-content"),
        }),
    );

    await page.goto("/app/w/1/");
    const panel = await openPortfolioPanel(page);

    // RFC 5987 UTF-8 filename* decoded cleanly.
    const csvDownload = page.waitForEvent("download");
    await panel.locator('[data-portfolio-download="csv"]').click();
    expect((await csvDownload).suggestedFilename()).toBe(
        "pyracast-w1-güneş-2027-01-06-portfolio.csv",
    );

    // Missing Content-Disposition falls back cleanly.
    const xlsxDownload = page.waitForEvent("download");
    await panel.locator('[data-portfolio-download="xlsx"]').click();
    expect((await xlsxDownload).suggestedFilename()).toBe(
        `pyracast-w1-${TOMORROW}-portfolio.xlsx`,
    );

    // Repeated copy triggers deduplicated announcement and clears after 2.5s timeout.
    const copyBtn = panel.locator('[data-copy-control="panel-url"]');
    const copyStatus = panel.locator('[data-copy-status="panel-url"]');
    await copyBtn.click();
    await expect(copyStatus).toHaveText("Copied");
    await copyBtn.click();
    await expect(copyStatus).toContainText("Copied");
    await page.clock.fastForward(3_000);
    await expect(copyStatus).toHaveText("");

    // Missing navigator.clipboard API reports copy failure cleanly.
    await page.evaluate(() => {
        Object.defineProperty(navigator, "clipboard", {
            configurable: true,
            value: undefined,
        });
    });
    await copyBtn.click();
    await expect(copyStatus).toHaveText("Copy failed");
});

test("handles token field errors, Retry-After header, feed_token_revoked, Cancel button, step-up on rotate/revoke, and session_ended 401", async ({
    page,
}) => {
    const account = await setupPortfolioPage(page, { language: "en" });

    let tokens: FeedToken[] = [
        makeToken({ id: 801, name: "Desk Alpha", generation: 1 }),
        makeToken({ id: 802, name: "Desk Beta", generation: 1 }),
    ];
    let postMode: "field_error" | "header_429" | "session_ended" =
        "field_error";
    let rotate801Mode: "revoked_400" | "step_up" = "revoked_400";
    let revoke802Mode: "error_500" | "step_up" = "error_500";
    let reauthenticated = false;
    let sessionReads = 0;

    await page.route("**/api/session/", (route) => {
        sessionReads += 1;
        return route.fulfill({
            json: { ...sessionIdentity(account.current), language: "en" },
        });
    });

    await page.route("**/api/tenants/1/feed-tokens/", (route) => {
        if (route.request().method() === "GET") {
            return route.fulfill({ json: { tokens } });
        }
        if (postMode === "field_error") {
            return route.fulfill({
                status: 400,
                json: errorBody("invalid_request", "Fix the name.", {
                    fields: {
                        name: "Name contains unsupported characters.",
                    },
                }),
            });
        }
        if (postMode === "header_429") {
            return route.fulfill({
                status: 429,
                headers: { "Retry-After": "25" },
                json: errorBody("throttled", "Too many requests."),
            });
        }
        return route.fulfill({
            status: 401,
            json: errorBody("session_ended", "Your session ended."),
        });
    });

    await page.route("**/api/tenants/1/feed-tokens/801/rotate/", (route) => {
        if (rotate801Mode === "revoked_400") {
            tokens = tokens.map((item) =>
                item.id === 801 ? { ...item, revoked_at: NOW_ISO } : item,
            );
            return route.fulfill({
                status: 400,
                json: errorBody(
                    "feed_token_revoked",
                    "This token is already revoked.",
                ),
            });
        }
        return route.fulfill({
            status: 404,
            json: errorBody("not_found", "Missing"),
        });
    });

    await page.route("**/api/tenants/1/feed-tokens/802/rotate/", (route) => {
        if (!reauthenticated) {
            return route.fulfill({
                status: 401,
                json: {
                    status: 401,
                    data: { flows: [{ id: "reauthenticate" }] },
                    meta: { is_authenticated: true },
                    errors: [
                        {
                            code: "reauthentication_required",
                            message: "Confirm your password to continue.",
                        },
                    ],
                },
            });
        }
        const rotated: Schemas["FeedTokenSecretOutput"] = {
            ...tokens.find((item) => item.id === 802)!,
            generation: 2,
            rotated_at: NOW_ISO,
            token: ROTATED_SECRET,
        };
        tokens = tokens.map((item) =>
            item.id === 802
                ? ({ ...rotated, token: undefined } as unknown as FeedToken)
                : item,
        );
        return route.fulfill({ status: 200, json: rotated });
    });

    await page.route("**/api/tenants/1/feed-tokens/802/", (route) => {
        if (revoke802Mode === "error_500") {
            return route.fulfill({
                status: 500,
                json: errorBody("server_error", "Temporary database error."),
            });
        }
        if (!reauthenticated) {
            return route.fulfill({
                status: 401,
                json: {
                    status: 401,
                    data: { flows: [{ id: "reauthenticate" }] },
                    meta: { is_authenticated: true },
                    errors: [
                        {
                            code: "reauthentication_required",
                            message: "Confirm your password to continue.",
                        },
                    ],
                },
            });
        }
        tokens = tokens.map((item) =>
            item.id === 802 ? { ...item, revoked_at: NOW_ISO } : item,
        );
        return route.fulfill({ status: 204 });
    });

    await page.route("**/api/auth/browser/v1/auth/reauthenticate", (route) => {
        reauthenticated = true;
        return route.fulfill({
            status: 200,
            json: { status: 200, meta: { is_authenticated: true }, data: {} },
        });
    });

    await page.goto("/app/w/1/");
    const panel = await openPortfolioPanel(page);
    const nameInput = panel.getByLabel("Token name", { exact: true });

    // 1) Server field error on name focuses input and shows inline error.
    await nameInput.fill("Bad Name");
    await panel.locator("[data-feed-create-btn]").click();
    await expect(panel.locator("[data-token-name-error]")).toContainText(
        "Name contains unsupported characters.",
    );
    await expect(nameInput).toBeFocused();

    // 2) HTTP Retry-After header (without JSON retry_after) displays retry seconds.
    postMode = "header_429";
    await nameInput.fill("Desk Gamma");
    await panel.locator("[data-feed-create-btn]").click();
    await expect(panel.locator("[data-feed-action-error]")).toContainText(
        "Too many requests. Try again in 25 s.",
    );

    // 3) Clicking Cancel button in ConfirmTokenDialog closes dialog and restores focus.
    const rotateAlpha = panel.getByRole("button", {
        name: "Rotate Desk Alpha",
        exact: true,
    });
    await rotateAlpha.click();
    const rotateDialog = page.locator(
        'dialog[data-feed-confirm-dialog="rotate"]',
    );
    await rotateDialog
        .getByRole("button", { name: "Cancel", exact: true })
        .click();
    await expect(rotateDialog).toBeHidden();
    await expect(rotateAlpha).toBeFocused();

    // 4) 400 feed_token_revoked refreshes token list to Revoked and shows server message.
    await rotateAlpha.click();
    await rotateDialog
        .getByRole("button", { name: "Rotate", exact: true })
        .click();
    await expect(panel.locator("[data-feed-action-error]")).toContainText(
        "This token is already revoked.",
    );
    await expect(panel.locator('[data-feed-token="801"]')).toHaveAttribute(
        "data-token-status",
        "revoked",
    );

    // 5) Step-up 401 on Rotate resumes automatically after password confirmation.
    rotate801Mode = "step_up";
    await panel
        .getByRole("button", { name: "Rotate Desk Beta", exact: true })
        .click();
    await page
        .locator('dialog[data-feed-confirm-dialog="rotate"]')
        .getByRole("button", { name: "Rotate", exact: true })
        .click();
    const stepUpRegion = panel.locator("[data-feed-step-up]");
    await expect(stepUpRegion).toBeVisible();
    await stepUpRegion
        .getByLabel("Current password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await stepUpRegion
        .getByRole("button", { name: "Confirm password", exact: true })
        .click();
    const secretDialog = page.locator("dialog[data-feed-secret-dialog]");
    await expect(secretDialog).toBeVisible();
    await secretDialog
        .getByRole("button", { name: "Done", exact: true })
        .click();
    await expect(secretDialog).toBeHidden();

    // 6) 500 error on Revoke shows server message cleanly.
    await panel
        .getByRole("button", { name: "Revoke Desk Beta", exact: true })
        .click();
    await page
        .locator('dialog[data-feed-confirm-dialog="revoke"]')
        .getByRole("button", { name: "Revoke", exact: true })
        .click();
    await expect(panel.locator("[data-feed-action-error]")).toContainText(
        "Temporary database error.",
    );

    // 7) Step-up 401 on Revoke resumes automatically after password confirmation.
    revoke802Mode = "step_up";
    reauthenticated = false;
    await panel
        .getByRole("button", { name: "Revoke Desk Beta", exact: true })
        .click();
    await page
        .locator('dialog[data-feed-confirm-dialog="revoke"]')
        .getByRole("button", { name: "Revoke", exact: true })
        .click();
    await expect(stepUpRegion).toBeVisible();
    await stepUpRegion
        .getByLabel("Current password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await stepUpRegion
        .getByRole("button", { name: "Confirm password", exact: true })
        .click();
    await expect(panel.locator("[data-feed-revoked-notice]")).toContainText(
        "Token Desk Beta was revoked.",
    );

    // 8) Non-step-up 401 session_ended triggers a fresh /api/session/ read.
    const readsBefore = sessionReads;
    postMode = "session_ended";
    await nameInput.fill("Desk Delta");
    await panel.locator("[data-feed-create-btn]").click();
    await expect.poll(() => sessionReads).toBeGreaterThan(readsBefore);
    await expect(panel.locator("[data-feed-action-error]")).toContainText(
        "Your session ended.",
    );
});

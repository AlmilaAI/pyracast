import { expect, test } from "@playwright/test";
import {
    checkPage,
    recordCspViolations,
    signInToConsole,
} from "./support/console";

test("an MFA administrator reviews plants and operations on desktop and mobile under CSP", async ({
    page,
}, testInfo) => {
    test.setTimeout(160_000);
    const violations = await recordCspViolations(page);
    await page.setViewportSize({ width: 1440, height: 1000 });
    await signInToConsole(
        page,
        process.env.BROWSER_ADMIN_EMAIL!,
        process.env.BROWSER_ADMIN_PASSWORD!,
        process.env.BROWSER_ADMIN_RECOVERY_CODES!,
    );
    const session = await page.request.get("/api/session/");
    expect((await session.json()).user.can_admin).toBe(true);
    const response = await page.goto("/admin/");
    expect(response?.status()).toBe(200);
    expect(response?.headers()["content-security-policy"]).toContain(
        "script-src",
    );
    await expect(
        page.getByRole("heading", { name: "Overview", exact: true }),
    ).toBeVisible();
    await expect(page.getByText("Review solar plant").first()).toBeVisible();
    const stylesheet = page.locator('link[rel="stylesheet"]').first();
    await expect(stylesheet).toBeAttached();
    expect(
        await stylesheet.evaluate(
            (element) => !!(element as HTMLLinkElement).sheet,
        ),
    ).toBe(true);
    await checkPage(page, testInfo, "admin-overview-desktop");

    await page
        .getByRole("link", {
            name: "Review forecast emails · Forecast email outcomes needing review",
            exact: true,
        })
        .click();
    await expect(page).toHaveURL(
        "/admin/operations/?issue=failed_notifications#deliveries-title",
    );
    await expect(
        page.locator(
            'section[aria-labelledby="deliveries-title"] td[data-label="Recipients"]',
        ),
    ).toHaveText("1");
    await expect(
        page.getByText("operations-recipient@example.test"),
    ).toHaveCount(0);
    await expect(page.locator("#collections-title")).toHaveCount(0);
    await checkPage(page, testInfo, "admin-filtered-health-desktop");
    await page.setViewportSize({ width: 320, height: 812 });
    await checkPage(page, testInfo, "admin-filtered-health-mobile");
    await page.setViewportSize({ width: 1440, height: 1000 });

    await page.getByRole("link", { name: "Plants", exact: true }).click();
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).toBeVisible();
    await checkPage(page, testInfo, "admin-plants-desktop");
    await page
        .getByLabel("Plant, location or workspace")
        .fill("No matching plant");
    await page.getByRole("button", { name: "Search", exact: true }).click();
    await expect(
        page.getByText("No plants match these filters."),
    ).toBeVisible();
    await page.getByRole("link", { name: "Clear", exact: true }).click();
    await page.getByLabel("Plant, location or workspace").fill("Review solar");
    await page
        .getByLabel("Review status", { exact: true })
        .selectOption("pending");
    await page.getByRole("button", { name: "Search", exact: true }).click();
    await expect(page.locator("tbody tr")).toHaveCount(1);
    await page
        .getByRole("link", { name: "Review solar plant", exact: true })
        .click();
    await expect(page).toHaveURL(
        `/admin/plants/${process.env.BROWSER_REVIEW_REGION!}/`,
    );
    await expect(
        page.getByRole("heading", { name: /Review solar plant/ }).first(),
    ).toBeVisible();
    await expect(
        page.getByText("Confirm the revised survey coordinates."),
    ).toBeVisible();
    const production = page.getByRole("region", { name: "Production data" });
    await expect(
        production.getByText("Not connected", { exact: true }),
    ).toBeVisible();
    await expect(production.getByRole("button")).toHaveText([
        "Propose code (EF1)",
    ]);
    await expect(page.getByLabel("EPİAŞ plant ID")).toHaveCount(0);
    await checkPage(page, testInfo, "admin-plant-desktop");

    await test.step("check again is reachable at phone and desktop widths in both languages", async () => {
        const recovery = `/admin/plants/${process.env.BROWSER_PRODUCTION_REGION!}/`;
        await page.goto(recovery);
        for (const labels of [
            {
                row: "Production data",
                connection: "EPİAŞ production connection",
                state: "Disconnected",
                action: "Check again",
                switchTo: "Türkçe",
            },
            {
                row: "Üretim verisi",
                connection: "EPİAŞ üretim bağlantısı",
                state: "Bağlantı kesildi",
                action: "Yeniden kontrol et",
                switchTo: "English",
            },
        ]) {
            const row = page.getByRole("region", { name: labels.row });
            const connection = page.getByRole("region", {
                name: labels.connection,
            });
            const state = row.getByText(labels.state, { exact: true });
            const action = connection.getByRole("button", {
                name: labels.action,
                exact: true,
            });
            for (const width of [320, 390, 1440]) {
                await page.setViewportSize({ width, height: 850 });
                await expect(state).toBeVisible();
                await expect(action).toHaveCount(1);
                await expect(action).toBeEnabled();
                await expect(
                    page.getByText(
                        process.env.BROWSER_PRODUCTION_DIRECTORY_NAME!,
                        { exact: false },
                    ),
                ).toBeVisible();
                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth,
                    ),
                ).toBeLessThanOrEqual(width);
                expect(
                    (await action.boundingBox())?.height,
                ).toBeGreaterThanOrEqual(44);
                expect(
                    await state.evaluate(
                        (element, button) =>
                            Boolean(
                                element.compareDocumentPosition(button) &
                                Node.DOCUMENT_POSITION_FOLLOWING,
                            ),
                        await action.elementHandle(),
                    ),
                ).toBe(true);
            }
            await action.focus();
            await page.keyboard.press("Tab");
            await page.keyboard.press("Shift+Tab");
            await expect(action).toBeFocused();
            await expect(
                connection.locator("button:focus-visible"),
            ).toHaveCount(1);
            await page
                .getByRole("button", { name: labels.switchTo, exact: true })
                .click();
        }
        await page.setViewportSize({ width: 390, height: 850 });
        const row = page.getByRole("region", { name: "Production data" });
        const connection = page.getByRole("region", {
            name: "EPİAŞ production connection",
        });
        await connection
            .getByRole("button", { name: "Check again", exact: true })
            .click();
        await expect(page).toHaveURL(`${recovery}#production-data-title`);
        await expect(
            row.getByRole("heading", { name: "Production data" }),
        ).toBeFocused();
        await expect(
            row.getByText("Checking EIC", { exact: true }),
        ).toBeInViewport();
        await expect(
            connection.getByRole("button", {
                name: "Check again",
                exact: true,
            }),
        ).toHaveCount(0);
        await page.goto(`/admin/plants/${process.env.BROWSER_REVIEW_REGION!}/`);
        await page.setViewportSize({ width: 1440, height: 1000 });
    });

    await page
        .locator("summary")
        .filter({ hasText: "Replace connection" })
        .click();
    const accountMode = page.getByLabel("Solcast account for this plant");
    const quota = page.getByLabel("New account daily request limit");
    const apiKey = page.getByLabel("Solcast API key");
    await accountMode.selectOption("new");
    await expect(quota).toBeVisible();
    await quota.fill("");
    expect(
        await quota.evaluate(
            (element) => (element as HTMLInputElement).validity.valueMissing,
        ),
    ).toBe(true);
    await quota.fill("10");
    await page
        .getByLabel("New Solcast account identity")
        .fill("browser-review-account");
    await page
        .getByLabel("New account service authorization reference")
        .fill("Browser fixture authorization");
    await apiKey.fill("browser-only-private-key");
    await page.getByLabel("Installation date").fill("2020-01-01");
    await page.getByLabel("I verified a horizontal reference").check();
    const referenceSettings = page
        .locator("summary")
        .filter({ hasText: "Advanced reference settings" });
    await referenceSettings.click();
    const azimuth = page.getByLabel("Azimuth (degrees):", { exact: true });
    await azimuth.fill("-1");
    await referenceSettings.click();
    await page
        .getByRole("button", { name: "Save private setup", exact: true })
        .click();
    await expect(azimuth).toBeVisible();
    await expect(azimuth).toBeFocused();
    await azimuth.fill("0");
    await accountMode.selectOption("existing");
    await expect(quota).not.toBeVisible();
    expect(
        await quota.evaluate(
            (element) => (element as HTMLInputElement).willValidate,
        ),
    ).toBe(false);
    await expect(apiKey).toBeDisabled();
    await page
        .locator("summary")
        .filter({ hasText: "Replace connection" })
        .click();

    await page.setViewportSize({ width: 375, height: 812 });
    await checkPage(page, testInfo, "admin-plant-mobile");
    await page
        .getByRole("button", { name: "Reject location change", exact: true })
        .click();
    await expect(
        page.getByText("Confirm the revised survey coordinates."),
    ).not.toBeVisible();
    await page
        .getByRole("button", { name: "Approve plant", exact: true })
        .click();
    await expect(
        page.getByRole("status").filter({ hasText: "Plant approved." }),
    ).toBeVisible();
    await expect(
        production.getByText("Not connected", { exact: true }),
    ).toBeVisible();
    await expect(production.getByRole("button")).toHaveText([
        "Propose code (EF1)",
    ]);
    await expect(
        page.getByRole("region", {
            name: "EPİAŞ production connection",
            exact: true,
        }),
    ).toHaveCount(0);
    await checkPage(page, testInfo, "admin-epias-mobile");
    await page.setViewportSize({ width: 1440, height: 1000 });
    await checkPage(page, testInfo, "admin-epias-desktop");
    await page.setViewportSize({ width: 375, height: 812 });

    await page.goto("/admin/");
    await checkPage(page, testInfo, "admin-overview-mobile");
    const navigation = page.locator("summary").filter({ hasText: "Menu" });
    await navigation.focus();
    await page.keyboard.press("Enter");
    await expect(
        page.getByRole("link", { name: "Plants", exact: true }),
    ).toBeVisible();
    await page.getByRole("link", { name: "Plants", exact: true }).click();
    await checkPage(page, testInfo, "admin-plants-mobile");

    await page.setViewportSize({ width: 1440, height: 1000 });
    await page.getByRole("link", { name: "Operations", exact: true }).click();
    await expect(
        page.getByRole("heading", { name: "Operations", exact: true }),
    ).toBeVisible();
    await expect(
        page.locator(
            'section[aria-labelledby="deliveries-title"] td[data-label="Recipients"]',
        ),
    ).toHaveText("1");
    await expect(
        page.getByText("operations-recipient@example.test"),
    ).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: /retry|resend/i }),
    ).toHaveCount(0);
    await checkPage(page, testInfo, "admin-operations-desktop");
    await page
        .getByRole("link", { name: "Provider accounts", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "Provider accounts", level: 1 }),
    ).toBeVisible();
    await checkPage(page, testInfo, "admin-provider-accounts-desktop");
    await page.getByRole("link", { name: "Settings", exact: true }).click();
    await expect(
        page.getByRole("heading", { name: "Settings", exact: true }),
    ).toBeVisible();
    const missingCsrf = await page.request.post("/admin/settings/", {
        form: { max_recipients: "6", expected_max_recipients: "5" },
    });
    expect(missingCsrf.status()).toBe(403);
    await page.locator('[name="max_recipients"]').fill("6");
    await page.getByRole("button", { name: "Save limit", exact: true }).click();
    await expect(page.locator('[name="max_recipients"]')).toHaveValue("6");
    await checkPage(page, testInfo, "admin-settings-desktop");
    await page.setViewportSize({ width: 375, height: 812 });
    await checkPage(page, testInfo, "admin-settings-mobile");

    await page.setViewportSize({ width: 1440, height: 1000 });
    await page.goto("/admin/");
    await page.getByRole("button", { name: "Türkçe", exact: true }).click();
    try {
        await expect(page.locator("html")).toHaveAttribute("lang", "tr");
        await expect(
            page.getByRole("heading", { name: "Genel bakış", exact: true }),
        ).toBeVisible();
        await checkPage(page, testInfo, "admin-turkish-desktop");
        await page.setViewportSize({ width: 375, height: 812 });
        await checkPage(page, testInfo, "admin-turkish-mobile");
    } finally {
        await page.setViewportSize({ width: 1440, height: 1000 });
        await page
            .getByRole("button", { name: "English", exact: true })
            .click();
        await expect(page.locator("html")).toHaveAttribute("lang", "en");
    }
    await page.setViewportSize({ width: 375, height: 812 });
    await page.goto("/app/w/");
    await expect(
        page.getByRole("link", { name: "Pyracast console" }),
    ).toBeVisible();
    await page.getByRole("link", { name: "Pyracast console" }).click();
    await expect(page).toHaveURL("/admin/");
    await page.locator("summary").filter({ hasText: "Menu" }).click();
    const signedOutSession = page.waitForResponse(
        (response) =>
            response.request().method() === "GET" &&
            new URL(response.url()).pathname === "/api/session/",
    );
    await page.getByRole("button", { name: "Sign out", exact: true }).click();
    const sessionResponse = await signedOutSession;
    expect(sessionResponse.status()).toBe(200);
    expect((await sessionResponse.json()).user).toBeNull();
    await expect(page.getByLabel("Email", { exact: true })).toBeVisible();
    expect(violations).toEqual([]);
});

import { expect, test } from "@playwright/test";
import {
    checkPage,
    recordCspViolations,
    signInToConsole,
} from "./support/console";

test("a platform operator fetches plant schedule history after manual or automatic verification", async ({
    page,
}, testInfo) => {
    test.setTimeout(70_000);
    const violations = await recordCspViolations(page);
    await page.setViewportSize({ width: 360, height: 800 });
    await signInToConsole(
        page,
        process.env.BROWSER_CONSOLE_EMAIL!,
        process.env.BROWSER_ADMIN_PASSWORD!,
        process.env.BROWSER_CONSOLE_RECOVERY_CODES!,
    );
    const first = process.env.BROWSER_KGUP_FIRST!;
    const last = process.env.BROWSER_KGUP_LAST!;
    const history = page.getByRole("region", { name: "Past plans" });
    const fetch = page.getByRole("button", { name: "Fetch missing days" });
    const range = page.locator("form").filter({ has: fetch });
    const start = range.getByLabel(/^From:?$/);
    const end = range.getByLabel(/^Through:?$/);
    const progress = page.getByRole("region", { name: "Collection progress" });

    await test.step("open the waiting basis step from the Turkish overview by keyboard", async () => {
        await page.goto("/admin/");
        await page.getByRole("button", { name: "Türkçe" }).click();
        const panel = page.getByRole("region", {
            name: "Santral planı (KGÜP)",
        });
        const plant = {
            name: "Basis solar plant",
            exact: true,
        };
        const row = panel.getByRole("listitem").filter({
            has: page.getByRole("link", plant),
        });
        const basis = row.getByRole("link", {
            name: "Ölçüm esasını doğrula Basis solar plant",
            exact: true,
        });
        await expect(row).toBeVisible();
        await page.evaluate(() => {
            const sizes = Array.from(document.querySelectorAll("body, body *"))
                .filter((element) => element instanceof HTMLElement)
                .map((element) => ({
                    element,
                    size: Number.parseFloat(getComputedStyle(element).fontSize),
                }));
            for (const { element, size } of sizes) {
                element.style.fontSize = `${size * 2}px`;
            }
        });
        expect(
            await page.evaluate(
                () =>
                    document.documentElement.scrollWidth <=
                    document.documentElement.clientWidth,
            ),
        ).toBe(true);
        await row.getByRole("link", plant).focus();
        await page.keyboard.press("Tab");
        await expect(basis).toBeFocused();
        await page.keyboard.press("Enter");
        await expect(page).toHaveURL(
            `/admin/plants/${process.env.BROWSER_KGUP_BASIS_REGION!}/official-schedules/#basis-title`,
        );
        await expect(page.locator("h3#basis-title:target")).toHaveText(
            "Planın neyi ölçtüğünü doğrulayın",
        );
        await page.getByRole("button", { name: "English" }).click();
    });

    await test.step("recover catalog access and use the selected unit", async () => {
        await page.goto(`/admin/plants/${process.env.BROWSER_KGUP_REGION!}/`);
        await page.getByRole("link", { name: "Plant schedule (KGÜP)" }).click();
        await expect(fetch).toBeHidden();
        await page
            .getByRole("link", { name: "Advanced options" })
            .press("Enter");
        const find = page.getByRole("button", { name: "Find market units" });
        await page.getByLabel(/^EPİAŞ organization ID:?$/).fill("31");
        await page.getByLabel(/^Catalog date:?$/).fill(first);
        await find.press("Enter");
        const error = page.getByRole("alert");
        await expect(error).toContainText(
            "EPİAŞ access is unavailable. Check the platform provider credentials.",
        );
        await expect(error).toBeFocused();
        await page.evaluate(() =>
            window.scrollTo({ top: 0, behavior: "instant" }),
        );
        await page.screenshot({
            path: testInfo.outputPath(
                "plant-schedule-catalog-error-mobile.png",
            ),
            fullPage: true,
        });
        await find.press("Enter");
        await page
            .getByRole("radio", { name: /Other market unit/ })
            .press("Space");
        await page
            .getByRole("radio", { name: /Other market unit/ })
            .press("ArrowLeft");
        await expect(
            page.getByRole("radio", { name: /Verified solar block/ }),
        ).toBeChecked();
        await page
            .getByRole("button", { name: "Use selected unit" })
            .press("Enter");
        await expect(page.getByLabel("First effective date")).toHaveValue(
            first,
        );
        await expect(
            page.getByText("40W000000000841Z", { exact: true }),
        ).toBeVisible();
        await expect(page.getByLabel(/^Organization ID:?$/)).toBeHidden();
        await expect(page.getByLabel(/^UEVÇB ID:?$/)).toBeHidden();
        await page
            .getByRole("button", { name: "Verify and save mapping" })
            .press("Enter");
        await expect(page.getByText(/Verified solar block.*841/)).toBeVisible();
        await page
            .getByRole("link", { name: "Back to plan history" })
            .press("Enter");
        await expect(
            history.getByRole("heading", { name: "Past plans" }),
        ).toBeFocused();
        await page
            .getByRole("link", { name: "Advanced options" })
            .press("Enter");
        await start.fill(first);
        await end.fill(last);
        await fetch.press("Enter");
        await expect(page).toHaveURL(
            /\?advanced=1&first=.*&last=.*#history-result$/,
        );
        await expect(progress.getByRole("status")).toContainText(
            /Queued or running\s*2/,
        );
        await expect(
            progress.getByRole("heading", { name: "Collection progress" }),
        ).toBeFocused();
        await page.evaluate(() =>
            window.scrollTo({ top: 0, behavior: "instant" }),
        );
        await checkPage(page, testInfo, "official-schedule-history-mobile");
    });

    await test.step("fetch history directly from a verified EPİAŞ connection", async () => {
        await page.goto(
            `/admin/plants/${process.env.BROWSER_KGUP_VERIFIED_REGION!}/`,
        );
        await page.getByRole("link", { name: "Plant schedule (KGÜP)" }).click();
        await expect(
            history.getByText(
                "Plans are collected automatically from your EPİAŞ connection.",
            ),
        ).toBeVisible();
        await expect(history.getByRole("button")).toHaveCount(0);
        await expect(fetch).toBeHidden();
        await expect(
            page.getByRole("button", { name: "Find market units" }),
        ).toBeHidden();
        await expect(
            page.getByLabel("Verified measurement basis"),
        ).toBeHidden();

        await page.getByRole("button", { name: "Türkçe" }).click();
        await expect(
            page.getByRole("heading", {
                name: "Santral planı (KGÜP)",
                level: 1,
            }),
        ).toBeVisible();
        await expect(
            page
                .getByRole("region", { name: "Geçmiş planlar" })
                .getByText("Planlar EPİAŞ bağlantınızdan otomatik alınıyor."),
        ).toBeVisible();
        await checkPage(page, testInfo, "plant-schedule-verified-tr-mobile");
        await page.setViewportSize({ width: 1440, height: 900 });
        await checkPage(page, testInfo, "plant-schedule-verified-tr-desktop");
        await page.setViewportSize({ width: 360, height: 800 });
        await page.getByRole("button", { name: "English" }).click();

        await page
            .getByRole("link", { name: "Advanced options" })
            .press("Enter");
        await expect(start).toBeVisible();
        await expect(end).toBeVisible();
        await expect(fetch).toBeEnabled();
        await start.fill(last);
        await end.fill(first);
        await fetch.press("Enter");
        const rangeError = range.getByRole("alert");
        await expect(rangeError).toContainText(
            "Choose up to 366 days through today.",
        );
        await expect(rangeError).toBeFocused();
        await expect(start).toHaveValue(last);
        await expect(end).toHaveValue(first);

        await start.fill(first);
        await end.fill(last);
        await fetch.press("Enter");
        await expect(progress.getByRole("status")).toContainText(
            /Queued or running\s*2/,
        );
        for (let attempt = 0; attempt < 2; attempt++) {
            const [refreshed] = await Promise.all([
                page.waitForResponse(
                    (response) =>
                        response.request().isNavigationRequest() &&
                        response.request().method() === "GET" &&
                        new URL(response.url()).searchParams.get("first") ===
                            first,
                    { timeout: 10_000 },
                ),
                progress
                    .getByRole("button", { name: "Refresh progress" })
                    .press("Enter"),
            ]);
            expect(refreshed.ok()).toBe(true);
            expect(new URL(refreshed.url()).searchParams.get("advanced")).toBe(
                "1",
            );
            await expect(progress.getByRole("status")).toContainText(
                /Queued or running\s*2/,
            );
            await expect(
                progress.getByRole("heading", { name: "Collection progress" }),
            ).toBeFocused();
        }
    });
    await test.step("confirm the stored basis and retry a missed day", async () => {
        await page.goto(
            `/admin/plants/${process.env.BROWSER_KGUP_BASIS_REGION!}/`,
        );
        await page.getByRole("link", { name: "Plant schedule (KGÜP)" }).click();
        const action = page.getByRole("region", { name: "Action needed" });
        const basis = action.getByRole("heading", {
            name: "Confirm what the plan measures",
        });
        await expect(basis).toBeVisible();
        await expect(action).toContainText(
            "2 stored plan days are not compared",
        );
        expect(
            await action.evaluate((element) =>
                Boolean(
                    element.compareDocumentPosition(
                        document.querySelector(
                            '[aria-labelledby="history-title"]',
                        )!,
                    ) & Node.DOCUMENT_POSITION_FOLLOWING,
                ),
            ),
        ).toBe(true);
        await checkPage(page, testInfo, "plant-schedule-action-en-mobile");
        await page.setViewportSize({ width: 1440, height: 900 });
        await checkPage(page, testInfo, "plant-schedule-action-en-desktop");
        await page.setViewportSize({ width: 360, height: 800 });
        await page.getByRole("button", { name: "Türkçe" }).click();
        await expect(
            page.getByRole("heading", { name: "İşlem gerekiyor" }),
        ).toBeVisible();
        await checkPage(page, testInfo, "plant-schedule-action-tr-mobile");
        await page.setViewportSize({ width: 1440, height: 900 });
        await checkPage(page, testInfo, "plant-schedule-action-tr-desktop");
        await page.setViewportSize({ width: 360, height: 800 });
        await page.getByRole("button", { name: "English" }).click();
        const inverter = action.getByRole("radio", { name: "Inverter output" });
        const grid = action.getByRole("radio", {
            name: "Energy delivered to the grid",
        });
        await inverter.focus();
        await inverter.press("Space");
        await inverter.press("ArrowLeft");
        await expect(grid).toBeChecked();
        const confirm = action.getByRole("button", { name: "Confirm basis" });
        await page.keyboard.press("Tab");
        await expect(confirm).toBeFocused();
        await page.keyboard.press("Enter");
        await expect(
            page.getByText(
                /Measurement basis confirmed from .* for 2 stored plan days\./,
            ),
        ).toBeVisible();
        await expect(basis).toHaveCount(0);
        await action
            .getByRole("button", { name: "Try 1 day again" })
            .press("Enter");
        await expect(
            page.getByText("1 day will be tried again."),
        ).toBeVisible();
    });
    expect(violations).toEqual([]);
});

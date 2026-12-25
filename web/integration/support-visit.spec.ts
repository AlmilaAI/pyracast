import { expect, test, type Page } from "@playwright/test";
import {
    confirmWithCode,
    recordCspViolations,
    signInToConsole,
} from "./support/console";

const readOnly = "Editing is off. Turn it on, then try again.";

async function addPasskey(page: Page, code: string) {
    await page.goto("/admin/passkeys/");
    await page.getByRole("link", { name: "Add a passkey" }).first().click();
    await confirmWithCode(page, code);
    await page.getByLabel("Name (optional)").fill("Console key");
    await page.waitForLoadState();
    await page.getByRole("button", { name: "Create passkey" }).click();
    await page.getByRole("button", { name: "Use passkey" }).click();
    await expect(
        page.getByText("Passkey added.", { exact: true }),
    ).toBeVisible();
}

test("the console opens one visit and leave returns to the workspace", async ({
    page,
    context,
}) => {
    const violations = await recordCspViolations(page);
    const cdp = await context.newCDPSession(page);
    await cdp.send("WebAuthn.enable");
    await cdp.send("WebAuthn.addVirtualAuthenticator", {
        options: {
            protocol: "ctap2",
            transport: "internal",
            hasResidentKey: true,
            hasUserVerification: true,
            isUserVerified: true,
            automaticPresenceSimulation: true,
        },
    });
    const first = `/admin/workspaces/${process.env.BROWSER_SUPPORT_TENANT}/`;
    const second = `/admin/workspaces/${process.env.BROWSER_SUPPORT_OTHER}/`;
    const codes = process.env.BROWSER_CONSOLE_RECOVERY_CODES!;
    await signInToConsole(
        page,
        process.env.BROWSER_CONSOLE_EMAIL!,
        process.env.BROWSER_ADMIN_PASSWORD!,
        codes,
    );

    await page.goto(first);
    await page.getByLabel(/^Reason/).fill("Check the forecast");
    await page.getByRole("button", { name: "Start support visit" }).click();
    await expect(
        page.getByRole("region", { name: "Support visit" }),
    ).toBeVisible();
    await page.getByRole("link", { name: /Visit forecast plant/ }).click();
    await expect(page).toHaveURL(/\/forecast\//);
    await expect(page.getByLabel("Day", { exact: true })).toHaveValue(
        process.env.BROWSER_DATE!,
    );
    await expect(page.locator(".day-total strong")).toHaveText(
        process.env.BROWSER_FORECAST_TOTAL!,
    );
    const status = page.waitForResponse(
        (response) =>
            response.request().method() === "GET" &&
            new URL(response.url()).pathname.endsWith("/production-source/"),
    );
    await page.getByRole("button", { name: "Production", exact: true }).click();
    expect(await (await status).json()).toEqual({
        update_failed: false,
    });
    await expect(
        page.getByText("No production values for this day.", { exact: true }),
    ).toBeVisible();
    await expect(page.locator(".production-source")).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Upload production file" }),
    ).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Download Excel" }),
    ).toHaveCount(0);

    const other = await context.newPage();
    await other.goto(second);
    await other.getByLabel(/^Reason/).fill("Review another workspace");
    await other.getByRole("button", { name: "Start support visit" }).click();
    await expect(
        other.getByRole("region", { name: "Support visit" }),
    ).toBeVisible();

    await page.bringToFront();
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(
        page.getByText("Support visit ended.", { exact: true }),
    ).toBeVisible();
    await other.getByRole("button", { name: "Leave" }).click();
    await expect(other).toHaveURL(second);

    await other.close();

    await addPasskey(page, codes.split(",")[1]!);
    await page.goto(first);
    await page.getByLabel(/^Reason/).fill("Correct the technical details");
    await page.getByRole("button", { name: "Start support visit" }).click();
    const strip = page.getByRole("region", { name: "Support visit" });
    const editing = strip.getByRole("switch", { name: "Editing" });
    await expect(editing).toHaveAttribute("aria-checked", "false");
    await page.getByRole("link", { name: /Visit forecast plant/ }).click();
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    const capacity = page.getByLabel("Inverter capacity (MW AC, optional)");
    await capacity.fill("131");
    const save = page.getByRole("button", { name: "Save technical details" });
    await save.click();
    await expect(page.locator("main").getByText(readOnly)).toBeVisible();
    await expect(strip.getByText(readOnly)).toBeVisible();
    await expect(editing).toBeFocused();
    await expect(capacity).toHaveValue("131");
    await editing.click();
    await expect(editing).toHaveAttribute("aria-checked", "true");
    const saved = page.waitForResponse(
        (response) =>
            response.request().method() === "PUT" &&
            response.url().includes("/plants/"),
    );
    await save.click();
    expect((await saved).status()).toBe(200);
    await expect(page.locator("main").getByText(readOnly)).toHaveCount(0);
    await editing.click();
    await expect(editing).toHaveAttribute("aria-checked", "false");
    await strip.getByRole("button", { name: "Leave" }).click();
    await expect(page).toHaveURL(first);
    expect(violations).toEqual([]);
});

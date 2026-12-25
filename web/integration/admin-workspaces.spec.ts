import { expect, test } from "@playwright/test";
import { paste } from "../tests/support/coordinate-pastes";
import {
    checkPage,
    recordCspViolations,
    signInToConsole,
} from "./support/console";

test("a platform administrator creates a workspace, adds a plant and manages members", async ({
    page,
}, testInfo) => {
    test.setTimeout(130_000);
    const violations = await recordCspViolations(page);
    await page.setViewportSize({ width: 1440, height: 1000 });
    await signInToConsole(
        page,
        process.env.BROWSER_CONSOLE_EMAIL!,
        process.env.BROWSER_ADMIN_PASSWORD!,
        process.env.BROWSER_CONSOLE_RECOVERY_CODES!,
    );

    await page.goto("/admin/workspaces/");
    await checkPage(page, testInfo, "console-workspaces-desktop");
    await page.getByRole("link", { name: "New workspace" }).first().click();
    await expect(
        page.getByRole("heading", { name: "New workspace", exact: true }),
    ).toBeVisible();
    await page.getByRole("button", { name: "Create workspace" }).click();
    await expect(page.getByLabel(/^Workspace name/)).toBeFocused();
    await page.getByLabel(/^Workspace name/).fill("Browser console customer");
    await page
        .getByLabel(/^Workspace administrator email/)
        .fill("browser-owner@example.test");
    await page.getByRole("button", { name: "Create workspace" }).click();
    await expect(
        page.getByRole("heading", {
            level: 1,
            name: "Browser console customer",
        }),
    ).toBeVisible();
    await expect(
        page.getByRole("status").filter({
            hasText:
                "The invitation to browser-owner@example.test is being sent; its state appears in the list.",
        }),
    ).toBeVisible();
    await checkPage(page, testInfo, "console-workspace-desktop");
    await page.setViewportSize({ width: 320, height: 800 });
    await checkPage(page, testInfo, "console-workspace-mobile");

    await page.getByRole("link", { name: "Add plant" }).first().click();
    await page.getByLabel(/^Plant name/).fill("Browser console plant");
    await expect(
        page.getByText(
            "Paste a pair such as 41.0082, 28.9784 into either field.",
        ),
    ).toBeVisible();
    const latitude = page.getByLabel(/^Latitude/);
    const longitude = page.getByLabel(/^Longitude/);
    await expect(latitude).toHaveAttribute("inputmode", "decimal");
    await expect(longitude).toHaveAttribute("inputmode", "decimal");
    for (const [field, text, expectedLatitude, expectedLongitude] of [
        [latitude, " -41.5 ; 28.9 ", "-41.5", "28.9"],
        [longitude, "41.5\t-28.9", "41.5", "-28.9"],
        [latitude, "41.0082, 28.9784", "41.0082", "28.9784"],
        [longitude, "41,0082; 28,9784", "41.0082", "28.9784"],
    ] as const) {
        await field.focus();
        expect(await paste(field, text)).toBe(true);
        await expect(latitude).toHaveValue(expectedLatitude);
        await expect(longitude).toHaveValue(expectedLongitude);
    }
    for (const text of ["41,,29", "41 29 30", "41. 29", "NaN,29"]) {
        expect(await paste(longitude, text)).toBe(true);
        await expect(longitude).toHaveAccessibleDescription(
            /Enter a longitude/,
        );
    }
    await expect(latitude).toHaveValue("41.0082");
    await expect(longitude).toHaveValue("28.9784");
    expect(await paste(longitude, "41.0082, 28.9784")).toBe(true);
    const mount = page.getByLabel(/^How is the plant built/);
    await expect(mount).toHaveValue("");
    await mount.selectOption("ground_fixed");
    await page
        .getByLabel(/^Which way do the panels face/)
        .selectOption("not_sure");
    await page
        .getByLabel(/^Does the plant hold a generation licence/)
        .selectOption("licensed");
    await page
        .getByLabel(/^Who sells the energy it gives to the grid/)
        .selectOption("self");
    await page.getByLabel(/^Total panel power/).fill("12");
    await page
        .getByLabel(/^Power in licence or connection agreement/)
        .fill("10");
    await page
        .getByLabel(/^When did the plant start producing/)
        .fill("2025-10-23");
    await page.getByLabel(/^EIC code/).fill("40W0000000000014");
    await expect(
        page.getByLabel(/^Panel tilt|^Panel azimuth|^Time zone/),
    ).toHaveCount(0);
    await checkPage(page, testInfo, "console-plant-form-mobile");
    await page.getByRole("button", { name: "Add plant" }).click();
    await expect(page).toHaveURL(/\/admin\/plants\/\d+\/$/);
    await expect(
        page
            .getByRole("status")
            .filter({ hasText: /^Plant Browser console plant created\.$/ }),
    ).toBeVisible();

    const reviewUrl = page.url();
    const approve = page
        .getByRole("region", { name: "Decision", exact: true })
        .getByRole("button", { name: "Approve plant", exact: true });
    await page.setViewportSize({ width: 390, height: 844 });
    await expect(approve).toBeDisabled();
    await expect(page.locator("#approve-hint")).toContainText(
        "Record the licence or connection evidence",
    );
    await page.getByText("Record evidence", { exact: true }).click();
    await page.getByLabel(/^Evidence type/).selectOption("epdk_licence");
    await page
        .getByLabel(/^Document or registry reference/)
        .fill("EÜ/12345-6/09876");
    await page
        .getByRole("button", { name: "Save evidence", exact: true })
        .click();
    await expect(page.getByText("Evidence recorded.")).toBeVisible();
    await expect(approve).toBeEnabled();
    await expect(
        page.getByText(
            "Fixed array direction is assumed. Declare the direction the panels face.",
        ),
    ).toBeVisible();
    expect((await approve.boundingBox())?.height).toBeGreaterThanOrEqual(44);
    await checkPage(page, testInfo, "console-plant-review-mobile");

    await page.goto("/admin/plants/");
    const plantRow = page
        .getByRole("row")
        .filter({ hasText: "Browser console plant" });
    await expect(plantRow.getByText("No forecast yet.")).toBeVisible();
    await expect(plantRow.locator('td[data-label="Connection"]')).toHaveCount(
        0,
    );

    await page.goto(reviewUrl);
    await page.setViewportSize({ width: 1440, height: 1000 });
    await checkPage(page, testInfo, "console-plant-review-desktop");

    await page.getByRole("button", { name: "Türkçe", exact: true }).click();
    await expect(page.locator("html")).toHaveAttribute("lang", "tr");
    await page.setViewportSize({ width: 320, height: 800 });
    await expect(
        page.getByRole("button", { name: "Santrali onayla", exact: true }),
    ).toBeVisible();
    await checkPage(page, testInfo, "console-plant-review-turkish-mobile");
    await page.setViewportSize({ width: 1440, height: 1000 });
    await page.getByRole("button", { name: "English", exact: true }).click();
    await expect(page.locator("html")).toHaveAttribute("lang", "en");

    await page.getByRole("link", { name: "Edit plant" }).click();
    await expect(
        page.getByRole("heading", { name: "Edit plant", exact: true }),
    ).toBeVisible();
    await checkPage(page, testInfo, "console-plant-details-desktop");

    await page.goto(`/admin/workspaces/${process.env.BROWSER_OTHER_TENANT!}/`);
    await page.getByRole("link", { name: /^Off for \d+ of \d+$/ }).click();
    await page.setViewportSize({ width: 320, height: 800 });
    await expect(
        page.getByRole("group", { name: "Who gets the emails" }),
    ).toBeVisible();
    await checkPage(page, testInfo, "console-forecast-emails-mobile");
    await page.setViewportSize({ width: 1440, height: 1000 });
    await page.getByRole("link", { name: "Cancel", exact: true }).click();
    await page.getByRole("link", { name: "Invite member" }).click();
    await page.getByLabel(/^Email address/).fill("browser-viewer@example.test");
    await page.getByRole("button", { name: "Send invitation" }).click();
    await expect(
        page.getByRole("status").filter({
            hasText:
                "The invitation to browser-viewer@example.test is being sent; its state appears in the list.",
        }),
    ).toBeVisible();
    const member = process.env.BROWSER_REMOVABLE_MEMBER!;
    await page.getByRole("link", { name: `Remove ${member}` }).click();
    await page.setViewportSize({ width: 320, height: 800 });
    await checkPage(page, testInfo, "console-member-removal-mobile");
    await page.getByRole("button", { name: "Remove from workspace" }).click();
    await expect(
        page
            .getByRole("status")
            .filter({ hasText: `${member} was removed from the workspace.` }),
    ).toBeVisible();
    await checkPage(page, testInfo, "console-members-mobile");
    expect(violations).toEqual([]);
});

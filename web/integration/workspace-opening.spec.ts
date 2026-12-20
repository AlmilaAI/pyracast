import { expect, test } from "@playwright/test";

test("a customer opens workspaces in English and Turkish and hits the guard", async ({
    page,
}) => {
    test.setTimeout(60_000);
    await page.goto("/app/");
    await expect(page.getByLabel("Email", { exact: true })).toBeVisible();
    await page
        .getByLabel("Email", { exact: true })
        .fill(process.env.BROWSER_EMAIL!);
    await page.getByLabel("Password").fill(process.env.BROWSER_PASSWORD!);
    await page
        .locator("form")
        .getByRole("button", { name: "Sign in", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).toBeVisible();

    const firstUrl = page.url();

    await page
        .locator("aside.sidebar")
        .getByRole("button", { name: "New workspace" })
        .click();
    let dialog = page.getByRole("dialog", { name: "New workspace" });
    await dialog.getByLabel("Workspace name").fill("North Solar");
    await dialog.getByRole("button", { name: "Create workspace" }).click();

    await expect(page.locator(".topbar-label")).toHaveText("North Solar");
    await expect(
        page.getByRole("heading", { name: "Start with your first plant" }),
    ).toBeVisible();
    const northUrl = page.url();
    expect(northUrl).not.toBe(firstUrl);

    const switcher = page.getByRole("combobox", { name: "Workspace" });
    const firstOptionValue = await switcher
        .locator("option")
        .first()
        .getAttribute("value");
    expect(firstOptionValue).toBeTruthy();
    await switcher.selectOption(firstOptionValue ?? "");
    await expect(page).toHaveURL(firstUrl);
    await switcher.selectOption({ label: "North Solar" });
    await expect(page).toHaveURL(northUrl);

    await page
        .locator("aside.sidebar")
        .getByRole("button", { name: "New workspace" })
        .click();
    dialog = page.getByRole("dialog", { name: "New workspace" });
    await dialog.getByLabel("Workspace name").fill("East Solar");
    await dialog.getByRole("button", { name: "Create workspace" }).click();
    await expect(page.locator(".topbar-label")).toHaveText("East Solar");
    await expect(
        page.getByRole("heading", { name: "Start with your first plant" }),
    ).toBeVisible();

    await page
        .locator("aside.sidebar")
        .getByLabel("Language")
        .selectOption("tr");
    await expect(
        page
            .locator("aside.sidebar")
            .getByRole("button", { name: "Yeni çalışma alanı" }),
    ).toBeVisible();
    await page
        .locator("aside.sidebar")
        .getByRole("button", { name: "Yeni çalışma alanı" })
        .click();
    dialog = page.getByRole("dialog", { name: "Yeni çalışma alanı" });
    await dialog.getByLabel("Çalışma alanı adı").fill("Güney Enerji");
    await dialog.getByRole("button", { name: "Çalışma alanı oluştur" }).click();
    await expect(page.locator(".topbar-label")).toHaveText("Güney Enerji");
    await expect(
        page.getByRole("heading", { name: "İlk santralinizi ekleyin" }),
    ).toBeVisible();

    await page
        .locator("aside.sidebar")
        .getByRole("button", { name: "Yeni çalışma alanı" })
        .click();
    dialog = page.getByRole("dialog", { name: "Yeni çalışma alanı" });
    await dialog.getByLabel("Çalışma alanı adı").fill("Dördüncü Alan");
    await dialog.getByRole("button", { name: "Çalışma alanı oluştur" }).click();
    await expect(dialog).toBeVisible();
    await expect(dialog.getByRole("alert")).toContainText(
        "Onaylı santrali olmayan en fazla 3 çalışma alanı açabilirsiniz. Bunlardan birinin kurulumunu tamamlayıp onay bekleyin veya Pyracast'e yazın: info@pyracast.app",
    );
    await expect(
        dialog.getByRole("button", { name: "Çalışma alanı oluştur" }),
    ).toHaveCount(0);
    await dialog.getByRole("button", { name: "Kapat" }).click();

    await page.locator("aside.sidebar").getByLabel("Dil").selectOption("en");
    await expect(
        page
            .locator("aside.sidebar")
            .getByRole("button", { name: "New workspace" }),
    ).toBeVisible();
    await page
        .locator("aside.sidebar")
        .getByRole("button", { name: "New workspace" })
        .click();
    dialog = page.getByRole("dialog", { name: "New workspace" });
    await dialog.getByLabel("Workspace name").fill("Fourth Solar");
    await dialog.getByRole("button", { name: "Create workspace" }).click();
    await expect(dialog).toBeVisible();
    await expect(dialog.getByRole("alert")).toContainText(
        "You can open at most 3 workspaces without an approved plant. Finish setting up one of them and wait for approval, or write to Pyracast: info@pyracast.app",
    );
    await expect(
        dialog.getByRole("button", { name: "Create workspace" }),
    ).toHaveCount(0);
    await dialog.getByRole("button", { name: "Close" }).click();
});

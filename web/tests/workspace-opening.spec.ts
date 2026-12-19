import type { Tenant } from "../src/lib/api";
import { expect, test } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import { errorBody } from "./support/errors";
import {
    accountWith,
    adminUser,
    answer,
    mockApi,
    paged,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";

async function expectNoHorizontalOverflow(page: Parameters<typeof mockApi>[0]) {
    const fits = await page.evaluate(
        () =>
            document.documentElement.scrollWidth <=
            document.documentElement.clientWidth,
    );
    expect(fits).toBe(true);
}

test("customer with zero workspaces opens a first workspace from the empty state", async ({
    page,
}) => {
    await mockApi(page);
    const tenants: Tenant[] = [];
    await page.route("**/api/tenants/", async (route) => {
        if (route.request().method() === "POST") {
            const body = route.request().postDataJSON() as { name: string };
            const created = tenantRow({
                id: 10,
                name: body.name.trim(),
                role: "admin",
            });
            tenants.push(created);
            await route.fulfill({
                status: 201,
                json: answer("TenantOutput", created),
            });
            return;
        }
        await route.fulfill({
            json: answer("PaginatedTenantOutputList", paged(tenants)),
        });
    });
    await page.route("**/api/tenants/10/sites/", async (route) => {
        await route.fulfill({
            json: answer("PaginatedSiteOutputList", paged([])),
        });
    });

    await page.goto("/app/w/");
    await expect(
        page.getByRole("heading", { name: "No workspace yet", level: 1 }),
    ).toBeVisible();
    await expect(
        page.locator("main").getByRole("button", { name: "New workspace" }),
    ).toBeVisible();
    await expect(
        page
            .locator("aside.sidebar")
            .getByRole("button", { name: "New workspace" }),
    ).toBeVisible();

    await page
        .locator("main")
        .getByRole("button", { name: "New workspace" })
        .click();
    const dialog = page.getByRole("dialog", { name: "New workspace" });
    await expect(dialog).toBeVisible();
    await dialog.getByLabel("Workspace name").fill("First Solar");
    await dialog.getByRole("button", { name: "Create workspace" }).click();

    await expect(page).toHaveURL(/\/app\/w\/10\/?$/);
    await expect(
        page.getByRole("heading", { name: "Start with your first plant" }),
    ).toBeVisible();
});

for (const language of ["en", "tr"] as const) {
    for (const width of [320, 390, 1280] as const) {
        test(`customer with one workspace opens a second (${language}, ${width}px)`, async ({
            page,
        }) => {
            await page.setViewportSize({ width, height: 844 });
            const account = await mockApi(page, { empty: true });
            await page.route("**/api/session/", (route) =>
                route.fulfill({
                    json: { ...sessionIdentity(account.current), language },
                }),
            );
            const tenants: Tenant[] = [
                tenantRow({ id: 1, name: "Sunfield Energy", role: "admin" }),
            ];
            await page.route("**/api/tenants/", async (route) => {
                if (route.request().method() === "POST") {
                    const body = route.request().postDataJSON() as {
                        name: string;
                    };
                    const created = tenantRow({
                        id: tenants.length + 1,
                        name: body.name.trim(),
                        role: "admin",
                    });
                    tenants.push(created);
                    await route.fulfill({
                        status: 201,
                        json: answer("TenantOutput", created),
                    });
                    return;
                }
                await route.fulfill({
                    json: answer("PaginatedTenantOutputList", paged(tenants)),
                });
            });
            await page.route("**/api/tenants/2/sites/", async (route) => {
                await route.fulfill({
                    json: answer("PaginatedSiteOutputList", paged([])),
                });
            });

            const labels =
                language === "tr"
                    ? {
                          newWorkspace: "Yeni çalışma alanı",
                          name: "Çalışma alanı adı",
                          create: "Çalışma alanı oluştur",
                          workspace: "Çalışma alanı",
                          firstPlant: "İlk santralinizi ekleyin",
                          navigation: "Ana menü",
                      }
                    : {
                          newWorkspace: "New workspace",
                          name: "Workspace name",
                          create: "Create workspace",
                          workspace: "Workspace",
                          firstPlant: "Start with your first plant",
                          navigation: "Main navigation",
                      };

            await page.goto("/app/w/1/");
            const button = page
                .locator("aside.sidebar")
                .getByRole("button", { name: labels.newWorkspace });
            await expect(button).toBeVisible();
            await expectNoHorizontalOverflow(page);

            await button.click();
            const dialog = page.getByRole("dialog", {
                name: labels.newWorkspace,
            });
            await expect(dialog).toBeVisible();
            await dialog.getByLabel(labels.name).fill("North Solar");
            await dialog.getByRole("button", { name: labels.create }).click();

            await expect(page).toHaveURL(/\/app\/w\/2\/?$/);
            await expect(
                page.getByRole("heading", { name: labels.firstPlant }),
            ).toBeVisible();
            const switcher = page.getByRole("combobox", {
                name: labels.workspace,
            });
            await expect(switcher).toBeVisible();
            await expect(switcher.locator("option")).toHaveCount(2);
            await expect(
                page
                    .getByRole("navigation", {
                        name: labels.navigation,
                        exact: true,
                    })
                    .getByRole("button"),
            ).toHaveCount(4);
            await expectNoHorizontalOverflow(page);
            expect(await accessibilityViolations(page)).toEqual([]);
        });
    }
}

test("customer with thirty workspaces opens a thirty-first without overflow", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await mockApi(page, { empty: true });
    const tenants: Tenant[] = Array.from({ length: 30 }, (_, index) =>
        tenantRow({
            id: index + 1,
            name: `Solar Company ${index + 1}`,
            role: "admin",
        }),
    );
    await page.route("**/api/tenants/", async (route) => {
        if (route.request().method() === "POST") {
            const body = route.request().postDataJSON() as { name: string };
            const created = tenantRow({
                id: 31,
                name: body.name.trim(),
                role: "admin",
            });
            tenants.push(created);
            await route.fulfill({
                status: 201,
                json: answer("TenantOutput", created),
            });
            return;
        }
        await route.fulfill({
            json: answer("PaginatedTenantOutputList", paged(tenants)),
        });
    });
    await page.route("**/api/tenants/31/sites/", async (route) => {
        await route.fulfill({
            json: answer("PaginatedSiteOutputList", paged([])),
        });
    });

    await page.goto("/app/w/1/");
    await expectNoHorizontalOverflow(page);
    await page
        .locator("aside.sidebar")
        .getByRole("button", { name: "New workspace" })
        .click();
    const dialog = page.getByRole("dialog", { name: "New workspace" });
    await dialog.getByLabel("Workspace name").fill("Solar Company 31");
    await dialog.getByRole("button", { name: "Create workspace" }).click();

    await expect(page).toHaveURL(/\/app\/w\/31\/?$/);
    await expect(
        page.getByRole("combobox", { name: "Workspace" }).locator("option"),
    ).toHaveCount(31);
    await expectNoHorizontalOverflow(page);
});

test("duplicate workspace names are disambiguated with ids and can be switched", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1280, height: 800 });
    await mockApi(page, { empty: true });
    const tenants: Tenant[] = [
        tenantRow({ id: 1, name: "Solar", role: "admin" }),
    ];
    await page.route("**/api/tenants/", async (route) => {
        if (route.request().method() === "POST") {
            const body = route.request().postDataJSON() as { name: string };
            const created = tenantRow({
                id: 2,
                name: body.name.trim(),
                role: "admin",
            });
            tenants.push(created);
            await route.fulfill({
                status: 201,
                json: answer("TenantOutput", created),
            });
            return;
        }
        await route.fulfill({
            json: answer("PaginatedTenantOutputList", paged(tenants)),
        });
    });
    await page.route("**/api/tenants/2/sites/", async (route) => {
        await route.fulfill({
            json: answer("PaginatedSiteOutputList", paged([])),
        });
    });

    await page.goto("/app/w/1/");
    await page
        .locator("aside.sidebar")
        .getByRole("button", { name: "New workspace" })
        .click();
    const dialog = page.getByRole("dialog", { name: "New workspace" });
    await dialog.getByLabel("Workspace name").fill("Solar");
    await dialog.getByRole("button", { name: "Create workspace" }).click();

    await expect(page).toHaveURL(/\/app\/w\/2\/?$/);
    const switcher = page.getByRole("combobox", { name: "Workspace" });
    await expect(switcher.locator("option")).toHaveText([
        "Solar (#1)",
        "Solar (#2)",
    ]);
    await expect(page.locator(".topbar-label")).toHaveText("Solar (#2)");
    await expect(page.locator(".page-heading .eyebrow")).toHaveText(
        "Solar (#2)",
    );

    await switcher.selectOption("1");
    await expect(page).toHaveURL(/\/app\/w\/1\/?$/);
    await expect(page.locator(".topbar-label")).toHaveText("Solar (#1)");
    await expect(page.locator(".page-heading .eyebrow")).toHaveText(
        "Solar (#1)",
    );
});

test("viewer opens a new workspace and lands in it as administrator", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    const tenants: Tenant[] = [
        tenantRow({
            id: 1,
            name: "Observed Solar",
            role: "viewer",
        }),
    ];
    await page.route("**/api/tenants/", async (route) => {
        if (route.request().method() === "POST") {
            const body = route.request().postDataJSON() as { name: string };
            const created = tenantRow({
                id: 2,
                name: body.name.trim(),
                role: "admin",
            });
            tenants.push(created);
            await route.fulfill({
                status: 201,
                json: answer("TenantOutput", created),
            });
            return;
        }
        await route.fulfill({
            json: answer("PaginatedTenantOutputList", paged(tenants)),
        });
    });
    await page.route("**/api/tenants/2/sites/", async (route) => {
        await route.fulfill({
            json: answer("PaginatedSiteOutputList", paged([])),
        });
    });

    await page.goto("/app/w/1/");
    await expect(page.getByRole("button", { name: "Add plant" })).toHaveCount(
        0,
    );
    await page
        .locator("aside.sidebar")
        .getByRole("button", { name: "New workspace" })
        .click();
    const dialog = page.getByRole("dialog", { name: "New workspace" });
    await dialog.getByLabel("Workspace name").fill("My Own Solar");
    await dialog.getByRole("button", { name: "Create workspace" }).click();

    await expect(page).toHaveURL(/\/app\/w\/2\/?$/);
    await expect(page.getByRole("button", { name: "Add plant" })).toBeVisible();
});

for (const language of ["en", "tr"] as const) {
    test(`guard refusal renders verbatim in the dialog (${language})`, async ({
        page,
    }) => {
        const account = await mockApi(page, { empty: true });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language },
            }),
        );
        const message =
            language === "tr"
                ? "Onaylı santrali olmayan en fazla 3 çalışma alanı açabilirsiniz. Birinin kurulumunu tamamlayıp onay bekleyin veya Pyracast destek ekibine yazın."
                : "You can open at most 3 workspaces without an approved plant. Finish setting up one of them and wait for approval, or write to Pyracast support.";
        await page.route("**/api/tenants/", async (route) => {
            if (route.request().method() === "POST") {
                await route.fulfill({
                    status: 409,
                    json: errorBody("unapproved_workspace_limit", message),
                });
                return;
            }
            return route.fallback();
        });

        await page.goto("/app/w/1/");
        const labels =
            language === "tr"
                ? {
                      newWorkspace: "Yeni çalışma alanı",
                      name: "Çalışma alanı adı",
                      create: "Çalışma alanı oluştur",
                  }
                : {
                      newWorkspace: "New workspace",
                      name: "Workspace name",
                      create: "Create workspace",
                  };
        await page
            .locator("aside.sidebar")
            .getByRole("button", { name: labels.newWorkspace })
            .click();
        const dialog = page.getByRole("dialog", { name: labels.newWorkspace });
        await dialog.getByLabel(labels.name).fill("Fourth Solar");
        await dialog.getByRole("button", { name: labels.create }).click();

        await expect(dialog).toBeVisible();
        await expect(dialog.getByRole("alert")).toContainText(message);
        await expect(page).toHaveURL(/\/app\/w\/1\/?$/);
    });
}

test("lost creation response refreshes workspaces and prevents duplicate creation", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    const tenants: Tenant[] = [
        tenantRow({ id: 1, name: "Sunfield Energy", role: "admin" }),
    ];
    let postCount = 0;
    let releasePost!: () => void;
    const postArrived = new Promise<void>((resolve) => {
        releasePost = resolve;
    });
    let allowAbort!: () => void;
    const gate = new Promise<void>((resolve) => {
        allowAbort = resolve;
    });

    await page.route("**/api/tenants/", async (route) => {
        if (route.request().method() === "POST") {
            postCount++;
            const body = route.request().postDataJSON() as { name: string };
            tenants.push(
                tenantRow({ id: 2, name: body.name.trim(), role: "admin" }),
            );
            releasePost();
            await gate;
            await route.abort("failed");
            return;
        }
        await route.fulfill({
            json: answer("PaginatedTenantOutputList", paged(tenants)),
        });
    });
    await page.route("**/api/tenants/2/sites/", async (route) => {
        await route.fulfill({
            json: answer("PaginatedSiteOutputList", paged([])),
        });
    });

    await page.goto("/app/w/1/");
    await page
        .locator("aside.sidebar")
        .getByRole("button", { name: "New workspace" })
        .click();
    const dialog = page.getByRole("dialog", { name: "New workspace" });
    await dialog.getByLabel("Workspace name").fill("Dropped Response Co");
    const submit = dialog.getByRole("button", { name: "Create workspace" });
    await submit.click();
    await postArrived;

    // While pending, Escape and Cancel cannot close and submit is disabled
    await page.keyboard.press("Escape");
    await expect(dialog).toBeVisible();
    await expect(dialog.getByRole("button", { name: "Cancel" })).toBeDisabled();
    await expect(
        dialog.getByRole("button", { name: "Saving…" }),
    ).toBeDisabled();

    allowAbort();

    await expect(dialog.getByRole("alert")).toContainText(
        "A new workspace appeared in your list",
    );
    await expect(dialog.getByLabel("Workspace name")).toHaveValue(
        "Dropped Response Co",
    );
    await expect(
        dialog.getByRole("button", { name: "Create workspace" }),
    ).toHaveCount(0);
    await expect(dialog.getByText("Dropped Response Co")).toBeVisible();

    await dialog.getByRole("button", { name: "Open workspace" }).click();
    await expect(page).toHaveURL(/\/app\/w\/2\/?$/);
    expect(postCount).toBe(1);
});

test("lost creation response handles missing workspace and failed recheck", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    const tenants: Tenant[] = [
        tenantRow({ id: 1, name: "Sunfield Energy", role: "admin" }),
    ];
    let failRefresh = true;
    let postCount = 0;

    await page.route("**/api/tenants/", async (route) => {
        if (route.request().method() === "POST") {
            postCount++;
            if (postCount === 1) {
                await route.abort("failed");
                return;
            }
            const body = route.request().postDataJSON() as { name: string };
            const created = tenantRow({
                id: 2,
                name: body.name.trim(),
                role: "admin",
            });
            tenants.push(created);
            await route.fulfill({
                status: 201,
                json: answer("TenantOutput", created),
            });
            return;
        }
        if (postCount >= 1 && failRefresh) {
            await route.abort("failed");
            return;
        }
        await route.fulfill({
            json: answer("PaginatedTenantOutputList", paged(tenants)),
        });
    });
    await page.route("**/api/tenants/2/sites/", async (route) => {
        await route.fulfill({
            json: answer("PaginatedSiteOutputList", paged([])),
        });
    });

    await page.goto("/app/w/1/");
    await page
        .locator("aside.sidebar")
        .getByRole("button", { name: "New workspace" })
        .click();
    const dialog = page.getByRole("dialog", { name: "New workspace" });
    await dialog.getByLabel("Workspace name").fill("Retry Solar");
    await dialog.getByRole("button", { name: "Create workspace" }).click();

    // First refresh failed -> check_failed state without Create workspace button
    await expect(dialog.getByRole("alert")).toContainText(
        "workspace list could not be checked yet",
    );
    await expect(
        dialog.getByRole("button", { name: "Create workspace" }),
    ).toHaveCount(0);

    // Second refresh succeeds with empty diff -> not_found state allowing retry
    failRefresh = false;
    await dialog.getByRole("button", { name: "Check again" }).click();
    await expect(dialog.getByRole("alert")).toContainText(
        "no new workspace appeared in your list yet",
    );
    await expect(dialog.getByLabel("Workspace name")).toHaveValue(
        "Retry Solar",
    );

    // Explicit resubmit now succeeds
    await dialog.getByRole("button", { name: "Create workspace" }).click();
    await expect(page).toHaveURL(/\/app\/w\/2\/?$/);
    expect(postCount).toBe(2);
});

// Green control: platform administrator and support visit never see "New workspace".
test("platform administrator and support visit never see New workspace", async ({
    page,
}) => {
    await mockApi(page, { admin: true });
    await page.goto("/app/account/");
    await expect(
        page.getByRole("button", { name: "New workspace" }),
    ).toHaveCount(0);

    await page.route("**/api/session/", async (route) => {
        await route.fulfill({
            json: answer("SessionOutput", {
                ...sessionIdentity(accountWith(adminUser)),
                support: {
                    visit_id: 7,
                    tenant_id: 1,
                    workspace: "Sunfield Energy",
                    editing: true,
                    ends_at: "2099-01-01T00:00:00Z",
                },
            }),
        });
    });
    await page.route("**/api/tenants/", async (route) => {
        await route.fulfill({
            json: answer(
                "PaginatedTenantOutputList",
                paged([
                    tenantRow({
                        id: 1,
                        name: "Sunfield Energy",
                        role: "admin",
                    }),
                ]),
            ),
        });
    });
    await page.goto("/app/w/1/");
    await expect(
        page.getByRole("button", { name: "New workspace" }),
    ).toHaveCount(0);
});

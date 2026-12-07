import { errorBody } from "./support/errors";
import { expect, test, type Page } from "./support/test";
import { accountWith, mockApi, sessionIdentity } from "./support/workspace";

const words = {
    en: {
        add: "Add plant",
        plantName: "Plant name",
        latitude: "Latitude",
        longitude: "Longitude",
        next: "Continue",
        fixed: "Fixed",
        panels: "Panel capacity (MWp)",
        limit: "Grid export limit (MW)",
        start: "Production start date",
        submit: "Send for approval",
        warning: "Export limit exceeds panel capacity. Check both values.",
    },
    tr: {
        add: "Santral ekle",
        plantName: "Santral adı",
        latitude: "Enlem",
        longitude: "Boylam",
        next: "Devam et",
        fixed: "Sabit",
        panels: "Panel kurulu gücü (MWp)",
        limit: "Şebekeye veriş sınırı (MW)",
        start: "Üretime başlama tarihi",
        submit: "Onaya gönder",
        warning: "Veriş sınırı panel gücünü aşıyor. İki değeri kontrol edin.",
    },
} as const;

async function declaration(page: Page, language: keyof typeof words = "en") {
    const account = await mockApi(page, { empty: true });
    account.current = accountWith({ language_preference: language });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language },
        }),
    );
    await page.route("**/sites/location-check/", (route) =>
        route.fulfill({ status: 204 }),
    );
    const bodies: unknown[] = [];
    let refused: Record<string, string> = {};
    await page.route("**/api/tenants/1/sites/", (route) => {
        if (route.request().method() !== "POST") return route.fallback();
        bodies.push(route.request().postDataJSON());
        return route.fulfill({
            status: 400,
            json: errorBody(
                "invalid_request",
                "Check the highlighted values and try again.",
                {
                    fields: refused,
                },
            ),
        });
    });
    const labels = words[language];
    await page.goto("/app/");
    await page.getByRole("button", { name: labels.add, exact: true }).click();
    await page.getByLabel(labels.plantName, { exact: true }).fill("West plant");
    await page.getByLabel(new RegExp(`^${labels.latitude}`)).fill("37");
    await page.getByLabel(new RegExp(`^${labels.longitude}`)).fill("31");
    await page.getByRole("button", { name: labels.next, exact: true }).click();
    return {
        bodies,
        refuse: (fields: Record<string, string>) => (refused = fields),
        fixed: page.getByRole("radio", { name: labels.fixed, exact: true }),
        panels: page.getByLabel(labels.panels, { exact: true }),
        limit: page.getByLabel(labels.limit, { exact: true }),
        start: page.getByLabel(labels.start, { exact: true }),
        send: page.getByRole("button", { name: labels.submit, exact: true }),
    };
}

test("mounting starts unselected and fixed panels can be sent with a forecast notice", async ({
    page,
}) => {
    const form = await declaration(page);
    const tracking = page.getByRole("radio", { name: "Single-axis tracking" });
    const notice = page.getByText(
        "Forecasts are not yet available for fixed panels.",
    );
    await expect(
        page.getByRole("group", { name: "Panel mounting" }).getByRole("radio"),
    ).toHaveCount(2);
    await expect(form.fixed).not.toBeChecked();
    await expect(tracking).not.toBeChecked();
    await form.fixed.check();
    await expect(notice).toHaveClass(/\bfield-warning\b/);
    await expect(notice).toBeVisible();
    await expect(form.send).toBeEnabled();
    await tracking.check();
    await expect(notice).toHaveCount(0);
});

test("production start and a declared change date are sent without a device-day limit", async ({
    page,
}) => {
    const form = await declaration(page);
    await expect(form.start).toBeVisible();
    await expect(form.start).toHaveValue("");
    expect(await form.start.getAttribute("max")).toBeNull();
    await form.fixed.check();
    await form.panels.fill("130.48");
    await form.limit.fill("100");
    await form.start.fill("2025-10-01");
    const from = page.getByLabel("These values apply from");
    await expect(from).toHaveCount(0);
    await form.send.click();
    await expect
        .poll(() => form.bodies)
        .toEqual([
            {
                name: "West plant",
                latitude: 37,
                longitude: 31,
                mounting_type: "fixed",
                dc_capacity_mw: 130.48,
                export_limit_mw: 100,
                production_start: "2025-10-01",
            },
        ]);
    await page
        .getByRole("checkbox", {
            name: "Capacity or export limit changed after production started",
        })
        .check();
    await expect(from).toHaveAttribute("required", "");
    await expect(from).toHaveAttribute("min", "2025-10-01");
    expect(await from.getAttribute("max")).toBeNull();
    await from.fill("2026-03-08");
    form.refuse({ production_start: "Choose today or an earlier day." });
    await form.send.click();
    await expect(form.start).toBeFocused();
    await expect(
        page.getByText("Choose today or an earlier day."),
    ).toBeVisible();
    expect(form.bodies[1]).toEqual({
        ...(form.bodies[0] as object),
        capacities_from: "2026-03-08",
    });
});

for (const language of ["en", "tr"] as const) {
    test(`decimal capacity, missing values and the export limit warning preserve the submitted figures (${language})`, async ({
        page,
    }) => {
        const form = await declaration(page, language);
        await expect(form.panels).toHaveAttribute("inputmode", "decimal");
        await expect(form.limit).toHaveAttribute("inputmode", "decimal");
        await form.panels.fill(language === "tr" ? "130,48" : "130.48");
        await form.fixed.check();
        await form.start.fill("2025-10-01");
        await form.send.click();
        await expect
            .poll(() => form.bodies[0])
            .toMatchObject({ dc_capacity_mw: 130.48 });
        expect(form.bodies[0]).not.toHaveProperty("export_limit_mw");
        await form.panels.fill("50");
        await form.limit.fill("60");
        const warning = page.getByText(words[language].warning, {
            exact: true,
        });
        await expect.soft(warning).toHaveClass(/\bfield-warning\b/);
        await expect(warning).toBeVisible();
        await form.send.click();
        await expect
            .poll(() => form.bodies[1])
            .toMatchObject({ dc_capacity_mw: 50, export_limit_mw: 60 });
        await form.limit.fill("40");
        await expect(warning).toHaveCount(0);
        await form.send.click();
        await expect
            .poll(() => form.bodies[2])
            .toMatchObject({ dc_capacity_mw: 50, export_limit_mw: 40 });
    });
}

test("the market code keeps its full length and shows the server's field refusals", async ({
    page,
}) => {
    const form = await declaration(page);
    const eic = page.getByLabel("EIC code (optional)");
    await expect(eic).toBeVisible();
    await expect(eic).toHaveAttribute("autocapitalize", "characters");
    await expect(eic).toHaveAttribute("spellcheck", "false");
    await form.fixed.check();
    await form.panels.fill("50");
    await form.limit.fill("40");
    await form.start.fill("2025-10-01");
    await eic.fill("48w0000000001234");
    await form.send.click();
    await expect
        .poll(() => form.bodies[0])
        .toMatchObject({ eic: "48W0000000001234" });
    for (const [index, value, message] of [
        [1, "48W00000000012345", "Enter 16 characters."],
        [2, "48W000000000123!", "Use only letters A-Z, digits or hyphens."],
    ] as const) {
        form.refuse({ eic: message });
        await eic.fill(value);
        await form.send.click();
        await expect(eic).toBeFocused();
        await expect(page.getByText(message)).toBeVisible();
        expect(form.bodies[index]).toMatchObject({ eic: value });
    }
});

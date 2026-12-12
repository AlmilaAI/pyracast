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
        licensed: "Licensed",
        selfSeller: "The plant's own company",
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
        licensed: "Lisanslı",
        selfSeller: "Santralin kendi şirketi",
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
        selectRegime: async () => {
            await page
                .getByRole("radio", { name: labels.licensed, exact: true })
                .check();
            await page
                .getByRole("radio", { name: labels.selfSeller, exact: true })
                .check();
        },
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
        "Forecasts start once Pyracast records the direction your fixed panels face.",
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
    await form.selectRegime();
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
                licence_kind: "licensed",
                seller: "self",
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
        await form.selectRegime();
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

const codeTexts = {
    en: {
        label: "EIC code (optional)",
        hint: "16 characters: letters, digits and hyphens. It is in your plant's market registration.",
        length: "Enter 16 characters.",
        mistyped:
            "This code looks mistyped. Check each character. If it matches your documents, write to Pyracast: info@pyracast.app",
        outside:
            "This code does not start with 40W. Compare it with the code in your plant's market registration.",
    },
    tr: {
        label: "EIC kodu (isteğe bağlı)",
        hint: "16 karakter: harf, rakam ve kısa çizgi. Santralinizin piyasa kaydında yazar.",
        length: "16 karakter girin.",
        mistyped:
            "Bu kod hatalı yazılmış görünüyor. Her karakteri kontrol edin. Belgelerinizdekiyle aynıysa Pyracast'e yazın: info@pyracast.app",
        outside:
            "Bu kod 40W ile başlamıyor. Santralinizin piyasa kaydındaki kodla karşılaştırın.",
    },
} as const;

test("the plant code is checked when it is left and its error clears at the keystroke that fixes it", async ({
    page,
}) => {
    await declaration(page);
    const texts = codeTexts.en;
    const eic = page.getByLabel(texts.label);
    const length = page.getByText(texts.length, { exact: true });
    for (const [name, value] of [
        ["autocapitalize", "characters"],
        ["autocorrect", "off"],
        ["spellcheck", "false"],
        ["autocomplete", "off"],
    ] as const)
        await expect(eic).toHaveAttribute(name, value);
    expect(await eic.getAttribute("maxlength")).toBeNull();
    await expect(eic).toHaveAccessibleDescription(texts.hint);
    await eic.fill("40W00000000000");
    await expect(length).toHaveCount(0);
    await expect(eic).not.toHaveAttribute("aria-invalid", "true");
    await eic.blur();
    await expect(length).toBeVisible();
    await expect(eic).toHaveAttribute("aria-invalid", "true");
    await expect(eic).toHaveAccessibleDescription(/^Enter 16 characters\./);
    await eic.press("End");
    await eic.pressSequentially("1");
    await expect(length).toBeVisible();
    await eic.pressSequentially("4");
    await expect(length).toHaveCount(0);
    await expect(eic).not.toHaveAttribute("aria-invalid", "true");
    await eic.fill("40W0000000000015");
    await eic.blur();
    await expect(page.getByText(texts.mistyped, { exact: true })).toBeVisible();
    await eic.fill(" 40w 0000 0000 0001 4 ");
    await expect(page.getByText(texts.mistyped, { exact: true })).toHaveCount(
        0,
    );
    await eic.blur();
    await expect(eic).toHaveValue("40W0000000000014");
    await eic.fill("40W00000000000014");
    await expect(eic).toHaveValue("40W00000000000014");
    await eic.blur();
    await expect(length).toBeVisible();
});

test("a plant code of only spaces and invisible characters is emptied when it is left", async ({
    page,
}) => {
    await declaration(page);
    const eic = page.getByLabel(codeTexts.en.label);
    await eic.fill(" \u200b\u00a0 ");
    await eic.blur();
    await expect(eic).toHaveValue("");
    await expect(eic).not.toHaveAttribute("aria-invalid", "true");
    await eic.fill("40W0000000000015");
    await expect(
        page.getByText(codeTexts.en.mistyped, { exact: true }),
    ).toHaveCount(0);
});

test("nothing is sent while the plant code is refused and a code outside 40W is sent with a warning", async ({
    page,
}) => {
    const form = await declaration(page);
    const texts = codeTexts.en;
    const eic = page.getByLabel(texts.label);
    const mistyped = page.getByText(texts.mistyped, { exact: true });
    await form.selectRegime();
    await form.fixed.check();
    await form.panels.fill("50");
    await form.limit.fill("40");
    await form.start.fill("2025-10-01");
    await eic.fill("40W0000000000015");
    await expect(mistyped).toHaveCount(0);
    await form.send.click();
    await expect(eic).toBeFocused();
    await expect(mistyped).toBeVisible();
    await eic.press("Enter");
    await expect(mistyped).toBeVisible();
    await eic.fill("40x000000000001r");
    await expect(mistyped).toHaveCount(0);
    await eic.blur();
    await expect(page.getByText(texts.outside, { exact: true })).toHaveClass(
        /\bfield-warning\b/,
    );
    await expect(page.getByText(texts.hint, { exact: true })).toHaveCount(0);
    await form.send.click();
    await expect.poll(() => form.bodies.length).toBe(1);
    expect(form.bodies[0]).toMatchObject({ eic: "40X000000000001R" });
    const refusal = "This code looks mistyped. Check each character.";
    form.refuse({ eic: refusal });
    await eic.fill("40W0000000000014");
    await form.send.click();
    await expect(eic).toBeFocused();
    await expect(page.getByText(refusal, { exact: true })).toBeVisible();
    expect(form.bodies).toHaveLength(2);
    expect(form.bodies[1]).toMatchObject({ eic: "40W0000000000014" });
});

test("the plant code field speaks Turkish", async ({ page }) => {
    await declaration(page, "tr");
    const texts = codeTexts.tr;
    const eic = page.getByLabel(texts.label);
    await expect(eic).toHaveAccessibleDescription(texts.hint);
    await eic.fill("40W0000000000015");
    await eic.blur();
    await expect(page.getByText(texts.mistyped, { exact: true })).toBeVisible();
    await eic.fill("40W00");
    await expect(page.getByText(texts.length, { exact: true })).toBeVisible();
    await eic.fill("40X000000000001R");
    await expect(page.getByText(texts.outside, { exact: true })).toBeVisible();
});

for (const [language, expectedHint] of [
    [
        "en",
        "Forecasts start once Pyracast records the direction your fixed panels face.",
    ],
    [
        "tr",
        "Sabit panellerinizin baktığı yön Pyracast tarafından kaydedildiğinde tahminler başlar.",
    ],
] as const) {
    test(`choosing fixed mounting during onboarding shows the direction notice (${language})`, async ({
        page,
    }) => {
        const form = await declaration(page, language);
        const hint = page.getByText(expectedHint, { exact: true });
        await form.fixed.check();
        await expect(hint).toHaveClass(/\bfield-warning\b/);
        await expect(hint).toBeVisible();
        await expect(
            page.getByText("Forecasts are not yet available for fixed panels."),
        ).toHaveCount(0);
        await expect(form.send).toBeEnabled();
    });
}

import { reasonFor, previewDirections } from "./support/workspace";
import { accessibilityViolations } from "./support/accessibility";
import { errorBody } from "./support/errors";
import { expect, test, type Page } from "./support/test";
import { accountWith, mockApi, sessionIdentity } from "./support/workspace";

const words = {
    en: {
        add: "Add plant",
        manual: "My plant is not listed or has no licence",
        plantName: "Plant name",
        latitude: "Latitude",
        longitude: "Longitude",
        next: "Continue",
        roof: /On a roof/,
        groundFixed: /On land, fixed/,
        tracker: /Single-axis tracker/,
        notSure: /^Not sure$/,
        south: /^South$/,
        licensed: /^Licensed/,
        selfSeller: "The plant's own company",
        panels: "Panel power (DC)",
        enterPowerMw: "Enter power (MW)",
        start: "When did the plant start producing?",
        submit: "Send for approval",
        warning:
            "The power in the licence is above the panel power. Check both values.",
    },
    tr: {
        add: "Santral ekle",
        manual: "Santralim listede yok veya lisanssız",
        plantName: "Santral adı",
        latitude: "Enlem",
        longitude: "Boylam",
        next: "Devam et",
        roof: /Çatıda/,
        groundFixed: /Arazide, sabit/,
        tracker: /Tek eksenli takip/,
        notSure: /^Bilmiyorum$/,
        south: /^Güney$/,
        licensed: /^Lisanslı/,
        selfSeller: "Santralin kendi şirketi",
        panels: "Panel gücü (DC)",
        enterPowerMw: "Güç girin (MW)",
        start: "Santral ne zaman üretime başladı?",
        submit: "Onaya gönder",
        warning:
            "Lisanstaki güç panel gücünden büyük. İki değeri kontrol edin.",
    },
} as const;

async function startRegistration(
    page: Page,
    language: keyof typeof words = "en",
) {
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
    await page
        .getByRole("button", { name: labels.manual, exact: true })
        .click();
    await page.getByLabel(labels.plantName, { exact: true }).fill("West plant");
    await page.getByLabel(new RegExp(`^${labels.latitude}`)).fill("37");
    await page.getByLabel(new RegExp(`^${labels.longitude}`)).fill("31");
    await page.getByRole("button", { name: labels.next, exact: true }).click();
    return {
        labels,
        bodies,
        refuse: (fields: Record<string, string>) => (refused = fields),
        continueStep: () =>
            page
                .getByRole("button", { name: labels.next, exact: true })
                .click(),
        chooseMount: async (
            kind: "fixed_south" | "fixed_not_sure" | "tracker",
        ) => {
            if (kind === "tracker") {
                await page.getByLabel(labels.tracker).check();
            } else {
                await page.getByLabel(labels.groundFixed).check();
                await page
                    .getByLabel(
                        kind === "fixed_south" ? labels.south : labels.notSure,
                    )
                    .check();
            }
            await page
                .getByRole("button", { name: labels.next, exact: true })
                .click();
        },
        chooseLicensedSelf: async () => {
            await page.getByLabel(labels.licensed).check();
            await page
                .getByRole("radio", { name: labels.selfSeller, exact: true })
                .check();
        },
        panels: page.getByLabel(labels.panels, { exact: true }),
        enterPower: page.getByLabel(labels.enterPowerMw, { exact: true }),
        permittedInput: page.locator('input[name="permitted_power_text"]'),
        start: page.getByLabel(labels.start, { exact: true }),
        send: page.getByRole("button", { name: labels.submit, exact: true }),
    };
}

test("mounting starts unselected and fixed panels with unknown direction show a direction notice on review", async ({
    page,
}) => {
    const form = await startRegistration(page);
    const mountRadios = page.locator('input[name="mount_card"]');
    await expect(mountRadios).toHaveCount(5);
    for (const radio of await mountRadios.all()) {
        await expect(radio).not.toBeChecked();
    }
    await form.chooseMount("fixed_not_sure");
    await form.chooseLicensedSelf();
    await form.continueStep();
    await form.panels.fill("130.48");
    await form.enterPower.check();
    await form.permittedInput.fill("100");
    await form.start.fill("2025-10-01");
    await page.route("**/api/tenants/1/sites/preview/", (route) =>
        route.fulfill({
            json: {
                timezone: "Europe/Istanbul",
                measurement_basis: "net_export",
                measurement_basis_source: "assumed",
                directions: previewDirections,
                arrays: [
                    {
                        position: 1,
                        dc_share: "1.000000",
                        placement: "ground",
                        mount: "fixed",
                        tilt: 30,
                        azimuth: 180,
                        axis_azimuth: null,
                        gcr: null,
                        max_angle: null,
                        backtrack: null,
                        other_description: "",
                        bifacial: null,
                        bifaciality: null,
                        gamma_pdc: -0.0035,
                        thermal_class: "freestanding",
                        field_sources: {
                            tilt: "assumed",
                            azimuth: "assumed",
                            gamma_pdc: "assumed",
                            thermal_class: "assumed",
                        },
                    },
                ],
                inverter_capacity_mw: null,
                inverter_capacity_source: null,
                assumed_inverter_capacity_mw: null,
                export_limit_mw: 100,
                seller: "self",
                seller_source: "declared",
                grid_level: null,
                grid_level_source: null,
                forecast_reasons: [
                    reasonFor("undeclared_array_direction", "2025-10-01"),
                ],

                not_known: ["market_code"],
                warnings: [],
            },
        }),
    );
    await form.continueStep();
    await expect(
        page.getByText(
            "Choose the panel direction below so forecasts do not wait for it.",
        ),
    ).toBeVisible();
    await expect(form.send).toBeEnabled();
});

test("production start is sent and server refusal routes back to the size step", async ({
    page,
}) => {
    const form = await startRegistration(page);
    await form.chooseMount("fixed_south");
    await form.chooseLicensedSelf();
    await form.continueStep();
    await expect(form.start).toBeVisible();
    await expect(form.start).toHaveValue("");
    await form.panels.fill("130.48");
    await form.enterPower.check();
    await form.permittedInput.fill("100");
    await form.start.fill("2025-10-01");
    await form.continueStep();
    form.refuse({ production_start: "Choose today or an earlier day." });
    await form.send.click();
    await expect(form.start).toBeFocused();
    await expect(
        page.getByText("Choose today or an earlier day."),
    ).toBeVisible();
    expect(form.bodies[0]).toEqual({
        name: "West plant",
        latitude: 37,
        longitude: 31,
        mount_card: "ground_fixed",
        direction: "south",
        licence_choice: "licensed",
        seller: "self",
        dc_capacity_mw: 130.48,
        permitted_power_mw: 100,
        production_start: "2025-10-01",
        site_equipment: "none",
    });
});

for (const language of ["en", "tr"] as const) {
    test(`decimal capacity, unknown power and the permitted-power warning preserve the submitted figures (${language})`, async ({
        page,
    }) => {
        const form = await startRegistration(page, language);
        await form.chooseMount("fixed_south");
        await form.chooseLicensedSelf();
        await form.continueStep();
        await expect(form.panels).toHaveAttribute("inputmode", "decimal");
        await form.panels.fill(language === "tr" ? "130,48" : "130.48");
        await page.getByLabel(form.labels.notSure).check();
        await form.start.fill("2025-10-01");
        await form.continueStep();
        await form.send.click();
        await expect
            .poll(() => form.bodies[0])
            .toMatchObject({
                dc_capacity_mw: 130.48,
                permitted_power_mw: null,
            });
        await page
            .getByRole("button", {
                name: language === "tr" ? "Geri" : "Back",
                exact: true,
            })
            .click();
        await form.panels.fill("50");
        await form.enterPower.check();
        await expect(form.permittedInput).toHaveAttribute(
            "inputmode",
            "decimal",
        );
        await form.permittedInput.fill("60");
        const warning = page.getByText(words[language].warning, {
            exact: true,
        });
        await expect.soft(warning).toHaveClass(/\bfield-warning\b/);
        await expect(warning).toBeVisible();
        await form.continueStep();
        await form.send.click();
        await expect
            .poll(() => form.bodies[1])
            .toMatchObject({ dc_capacity_mw: 50, permitted_power_mw: 60 });
        await page
            .getByRole("button", {
                name: language === "tr" ? "Geri" : "Back",
                exact: true,
            })
            .click();
        await form.permittedInput.fill("40");
        await expect(warning).toHaveCount(0);
        await form.continueStep();
        await form.send.click();
        await expect
            .poll(() => form.bodies[2])
            .toMatchObject({ dc_capacity_mw: 50, permitted_power_mw: 40 });
    });
}

const codeTexts = {
    en: {
        label: "EIC code",
        hint: "With this code we fetch your production from the market meter ourselves. It starts with 40W; if you do not know it, you can add it later.",
        length: "Enter 16 characters.",
        mistyped:
            "This code looks mistyped. Check each character. If it matches your documents, write to Pyracast: info@pyracast.app",
        outside:
            "This code does not start with 40W. Compare it with the code in your plant's market registration.",
    },
    tr: {
        label: "EIC kodu",
        hint: "Üretiminizi bu kodla piyasa sayacınızdan kendimiz alırız. 40W ile başlar; bilmiyorsanız sonra ekleyebilirsiniz.",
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
    const form = await startRegistration(page);
    await form.chooseMount("tracker");
    await form.chooseLicensedSelf();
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
    const form = await startRegistration(page);
    await form.chooseMount("tracker");
    await form.chooseLicensedSelf();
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
    const form = await startRegistration(page);
    await form.chooseMount("tracker");
    await form.chooseLicensedSelf();
    const texts = codeTexts.en;
    const eic = page.getByLabel(texts.label);
    const mistyped = page.getByText(texts.mistyped, { exact: true });
    await eic.fill("40W0000000000015");
    await expect(mistyped).toHaveCount(0);
    await form.continueStep();
    await expect(eic).toBeFocused();
    await expect(mistyped).toBeVisible();
    await eic.press("Enter");
    await expect(mistyped).toBeVisible();
    expect(form.bodies).toHaveLength(0);
    await eic.fill("40x000000000001r");
    await expect(mistyped).toHaveCount(0);
    await eic.blur();
    await expect(page.getByText(texts.outside, { exact: true })).toHaveClass(
        /\bfield-warning\b/,
    );
    await expect(page.getByText(texts.hint, { exact: true })).toHaveCount(0);
    await form.continueStep();
    await form.panels.fill("50");
    await form.enterPower.check();
    await form.permittedInput.fill("40");
    await form.start.fill("2025-10-01");
    await form.continueStep();
    const refusal = "This code looks mistyped. Check each character.";
    form.refuse({ eic: refusal });
    await form.send.click();
    await expect.poll(() => form.bodies.length).toBe(1);
    expect(form.bodies[0]).toMatchObject({ eic: "40X000000000001R" });
    await expect(eic).toBeFocused();
    await expect(page.getByText(refusal, { exact: true })).toBeVisible();
    await eic.fill("40W0000000000014");
    await form.continueStep();
    await form.continueStep();
    await form.send.click();
    await expect.poll(() => form.bodies.length).toBe(2);
    expect(form.bodies).toHaveLength(2);
    expect(form.bodies[1]).toMatchObject({ eic: "40W0000000000014" });
});

test("the plant code field speaks Turkish", async ({ page }) => {
    const form = await startRegistration(page, "tr");
    await form.chooseMount("tracker");
    await form.chooseLicensedSelf();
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

const ISIK = { name: "IŞIK GES", code: "40W0000000000014" };
const ISIKLAR = { name: "IŞIKLAR GES", code: "40W000000000123R" };
const SEARCH = "**/api/tenants/1/registered-plants/?*";

function askedName(url: string) {
    return new URL(url).searchParams.get("name");
}

test("a licensed plant is chosen by its registered name with the keyboard and its code is sent", async ({
    page,
}) => {
    const form = await startRegistration(page, "tr");
    const asked: (string | null)[] = [];
    await page.route(SEARCH, (route) => {
        asked.push(askedName(route.request().url()));
        return route.fulfill({
            json: { plants: [ISIK, ISIKLAR], more: false, list_held: true },
        });
    });
    await form.chooseMount("tracker");
    const search = page.getByRole("searchbox", {
        name: "Santralinizi adıyla bulun",
    });
    await expect(search).toHaveCount(0);
    await form.chooseLicensedSelf();
    await search.pressSequentially("ış");
    await search.press("Enter");
    await search.pressSequentially("ık");
    await search.press("Enter");
    const results = page.getByRole("list", { name: "Bulunan santraller" });
    await expect(results.getByRole("button")).toHaveCount(2);
    await expect(
        page.getByText("2 santral bulundu. Sizinkini seçin."),
    ).toHaveRole("status");
    expect(asked).toEqual(["ışık"]);
    expect(await accessibilityViolations(page)).toEqual([]);

    await search.press("Tab");
    await page.keyboard.press("Tab");
    await expect(
        results.getByRole("button", {
            name: `${ISIKLAR.name} ${ISIKLAR.code}`,
        }),
    ).toBeFocused();
    await page.keyboard.press("Enter");
    const chosen = page.getByText(`Seçilen santral: ${ISIKLAR.name}`);
    await expect(chosen).toBeFocused();
    await expect(results).toHaveCount(0);
    const eic = page.getByLabel(codeTexts.tr.label);
    await expect(eic).toHaveValue(ISIKLAR.code);

    await eic.fill(ISIK.code);
    await expect(chosen).toHaveCount(0);
    await search.fill("ışıklar");
    await results.getByRole("button").nth(1).click();
    await expect(eic).toHaveValue(ISIKLAR.code);

    await form.continueStep();
    await form.panels.fill("50");
    await form.enterPower.check();
    await form.permittedInput.fill("40");
    await form.start.fill("2025-10-01");
    await form.continueStep();
    await form.send.click();
    await expect
        .poll(() => form.bodies[0])
        .toMatchObject({ licence_choice: "licensed", eic: ISIKLAR.code });
});

test("an answer is shown only under the name it was asked for", async ({
    page,
}) => {
    const form = await startRegistration(page);
    let answerFirst = () => {};
    const first = new Promise<void>((resolve) => (answerFirst = resolve));
    await page.route(SEARCH, async (route) => {
        const old = askedName(route.request().url()) === "ışık";
        if (old) await first;
        await route.fulfill({
            json: {
                plants: [old ? ISIK : ISIKLAR],
                more: false,
                list_held: true,
            },
        });
    });
    await form.chooseMount("tracker");
    await form.chooseLicensedSelf();
    const search = page.getByRole("searchbox");
    const sent = page.waitForRequest(SEARCH);
    await search.fill("ışık");
    await sent;
    await expect(page.getByText("Searching…")).toBeVisible();
    await search.fill("ışıklar");
    const results = page.getByRole("list", { name: "Plants found" });
    await expect(results).toContainText(ISIKLAR.name);
    const late = page.waitForResponse(
        (response) => askedName(response.url()) === "ışık",
    );
    answerFirst();
    await late;
    await expect(results.getByRole("button")).toHaveText([
        `${ISIKLAR.name} ${ISIKLAR.code}`,
    ]);

    await search.fill("ova");
    expect(await results.count()).toBe(0);
});

test("a search without a plant to choose says what to do and holds nothing up", async ({
    page,
}) => {
    const form = await startRegistration(page);
    const empty = { plants: [], more: false, list_held: true };
    let answer: { status?: number; json: object } = { json: empty };
    await page.route(SEARCH, (route) => route.fulfill(answer));
    await form.chooseMount("tracker");
    await form.chooseLicensedSelf();
    const search = page.getByRole("searchbox");
    const status = page.getByRole("status").filter({ hasText: /EIC code/ });
    await search.fill("nowhere");
    await expect(status).toHaveText(
        "No plant found with this name. Check the spelling, type the EIC code, or add it later.",
    );
    answer = { json: { ...empty, list_held: false } };
    await search.fill("nowhere else");
    await expect(status).toHaveText(
        "The plant list is not available right now. You can type the EIC code or add it later.",
    );
    answer = {
        status: 429,
        json: errorBody("throttled", "Too many attempts. Wait a moment."),
    };
    await search.fill("somewhere");
    await expect(status).toHaveText(
        "Too many attempts. Wait a moment. You can type the EIC code or add it later.",
    );
    const eight = Array.from({ length: 8 }, (_, index) => ({
        ...ISIK,
        name: `Ova ${index + 1}`,
    }));
    answer = { json: { ...empty, plants: eight, more: true } };
    await page.getByRole("button", { name: "Try again" }).click();
    await expect(
        page.getByText(
            "The closest 8 plants are shown. If yours is missing, type more of its name.",
        ),
    ).toBeVisible();
    await search.fill("ov");
    await expect(page.getByRole("list", { name: "Plants found" })).toHaveCount(
        0,
    );
    await form.continueStep();
    await expect(form.panels).toBeVisible();
});

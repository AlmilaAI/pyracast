import { signUpPath } from "../src/lib/chosen-plant";
import { accessibilityViolations } from "./support/accessibility";
import { paste } from "./support/coordinate-pastes";
import { expect, test, type Page } from "./support/test";
import {
    accountWith,
    firstAccount,
    licensed100MwUnits,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
    unlicensed800KwUnits,
    previewDirections,
} from "./support/workspace";

const HAMAL_EIC = "40W0000000123055";
const PARTIAL_EIC = "40W0000000137661";

type MockHit = {
    name: string;
    code: string;
    known_facts: {
        name: string | null;
        province: string | null;
        latitude: number | null;
        longitude: number | null;
        mount_card: string | null;
        direction: string | null;
        dc_capacity_mw: number | null;
        permitted_power_mw: number | null;
        production_start: string | null;
        site_equipment: string | null;
        seller: string | null;
        scheme: string | null;
        scheme_ends_on: string | null;
    } | null;
};

const HAMAL_HIT: MockHit = {
    name: "HAMAL GES",
    code: HAMAL_EIC,
    known_facts: {
        name: "Hamal GES",
        province: "Sivas",
        latitude: 39.0938,
        longitude: 37.3327,
        mount_card: "ground_fixed",
        direction: "south",
        dc_capacity_mw: 10.9,
        permitted_power_mw: 9.0,
        production_start: "2018-08-01",
        site_equipment: "none",
        seller: "aggregator",
        scheme: "yekdem",
        scheme_ends_on: "2028-12-31",
    },
};

const PARTIAL_HIT: MockHit = {
    name: "RA GÜNEŞ MARDİN GES",
    code: PARTIAL_EIC,
    known_facts: {
        name: "Mardin GES",
        province: "Mardin",
        latitude: 37.2699,
        longitude: 40.7519,
        mount_card: "ground_fixed",
        direction: null,
        dc_capacity_mw: null,
        permitted_power_mw: 8.974,
        production_start: "2019-10-18",
        site_equipment: "none",
        seller: "self",
        scheme: null,
        scheme_ends_on: null,
    },
};

function previewResponse(body: Record<string, unknown>) {
    const isLicensed = body.licence_choice === "licensed";
    const isOwnSite = body.licence_choice === "unlicensed_own_site";
    const dual = body.mount_card === "dual_axis";
    const isTracker = dual || body.mount_card === "tracker";
    const permitted =
        typeof body.permitted_power_mw === "number"
            ? body.permitted_power_mw
            : null;
    return {
        timezone: "Europe/Istanbul",
        measurement_basis: isOwnSite ? "ac_generation" : "net_export",
        measurement_basis_source: "assumed",
        directions: previewDirections,
        dual_axis_max_tilt: dual ? 60 : null,
        arrays: [
            isTracker
                ? {
                      position: 1,
                      dc_share: "1.000000",
                      placement: "ground",
                      mount: dual ? "dual_axis" : "single_axis",
                      tilt: null,
                      azimuth: null,
                      axis_azimuth: dual ? null : 180,
                      gcr: dual ? null : 0.45,
                      max_angle: dual ? null : 55,
                      backtrack: dual ? null : true,
                      other_description: "",
                      bifacial: null,
                      bifaciality: null,
                      gamma_pdc: -0.0035,
                      thermal_class: "freestanding",
                      field_sources: { placement: "assumed" },
                  }
                : {
                      position: 1,
                      dc_share: "1.000000",
                      placement: body.mount_card === "roof" ? "roof" : "ground",
                      mount: "fixed",
                      tilt: body.mount_card === "roof" ? 10 : 31,
                      azimuth: 180,
                      axis_azimuth: null,
                      gcr: null,
                      max_angle: null,
                      backtrack: null,
                      other_description: "",
                      bifacial: null,
                      bifaciality: null,
                      gamma_pdc: -0.0035,
                      thermal_class:
                          body.mount_card === "roof"
                              ? "semi_integrated"
                              : "freestanding",
                      field_sources: { tilt: "assumed" },
                  },
        ],
        inverter_capacity_mw: isOwnSite ? permitted : null,
        inverter_capacity_source: isOwnSite && permitted ? "assumed" : null,
        assumed_inverter_capacity_mw: isOwnSite ? permitted : null,
        export_limit_mw: isOwnSite ? null : permitted,
        seller: isLicensed ? (body.seller ?? "self") : "incumbent_supplier",
        seller_source: isLicensed && body.seller ? "declared" : "assumed",
        grid_level: isLicensed ? null : "distribution",
        grid_level_source: isLicensed ? null : "assumed",
        forecast_reasons:
            isLicensed && permitted === null
                ? [
                      {
                          code: "export_limit_not_known",
                          actor: "workspace_admin",
                          remedy: null,
                          first_day: null,
                          missing_field: "licence_power",
                          after_approval: false,
                          progress: null,
                          mean_level: null,
                      },
                  ]
                : [],
        not_known: [],
        warnings: [],
    };
}

async function openOnboarding(
    page: Page,
    {
        language = "en",
        hits = [HAMAL_HIT],
    }: { language?: "en" | "tr"; hits?: MockHit[] } = {},
) {
    const tr = language === "tr";
    const submitted: Array<Record<string, unknown>> = [];
    const account = await mockApi(page);
    account.current = accountWith({ language_preference: language });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: {
                ...sessionIdentity(account.current),
                language,
                session_tag: "eic3-tag-1",
            },
        }),
    );
    await page.route("**/api/tenants/1/sites/", (route) => {
        if (route.request().method() === "GET") {
            return route.fulfill({ json: paged([]) });
        }
        const body = route.request().postDataJSON() as Record<string, unknown>;
        submitted.push(body);
        const plantName = typeof body.name === "string" ? body.name : "Plant";
        return route.fulfill({
            status: 201,
            json: {
                ...region,
                id: 99,
                name: plantName,
                latitude: Number(body.latitude ?? 39),
                longitude: Number(body.longitude ?? 37),
                status: "pending",
                plant: {
                    ...plant,
                    id: 199,
                    region_id: 99,
                    name: plantName,
                    current_configuration: null,
                    display_units:
                        body.licence_choice === "licensed"
                            ? licensed100MwUnits
                            : unlicensed800KwUnits,
                },
            },
        });
    });
    await page.route("**/api/tenants/1/sites/location-check/", (route) =>
        route.fulfill({ status: 204 }),
    );
    await page.route("**/api/tenants/1/sites/preview/", (route) =>
        route.fulfill({
            json: previewResponse(
                route.request().postDataJSON() as Record<string, unknown>,
            ),
        }),
    );
    await page.route("**/api/tenants/1/registered-plants/?*", (route) => {
        const url = new URL(route.request().url());
        const q = (url.searchParams.get("name") ?? "").toLowerCase();
        const matching = hits.filter((hit) => {
            const code = hit.code.toLowerCase();
            const name = hit.name.toLowerCase();
            const friendly = (hit.known_facts?.name ?? "").toLowerCase();
            return (
                code.includes(q.replace(/\s+/g, "")) ||
                name.includes(q) ||
                friendly.includes(q)
            );
        });
        return route.fulfill({
            json: { plants: matching, more: false, list_held: true },
        });
    });
    await page.route("**/api/tenants/1/trash/regions/", (route) =>
        route.fulfill({ json: paged([]) }),
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: tr ? "Santral ekle" : "Add plant" })
        .click();
    await expect(
        page.getByRole("heading", {
            name: tr ? "Hangi santral?" : "Which plant?",
        }),
    ).toBeVisible();
    return { submitted };
}

async function continueWithRememberedPlant(page: Page) {
    await page.goto("/");
    await page.evaluate(
        (eic) => sessionStorage.setItem("pyracast.chosenPlant", eic),
        HAMAL_EIC,
    );
    await page.route("**/api/session/language/", (route) =>
        route.fulfill({ json: { authenticated: false, language: "en" } }),
    );
    await page.goto(signUpPath("en"));
}

test("email signup opens review for the remembered plant in the new workspace", async ({
    page,
}) => {
    const account = await mockApi(page, { anonymous: true, empty: true });
    const tenants: ReturnType<typeof tenantRow>[] = [];
    await page.route("**/api/auth/browser/v1/auth/signup", (route) => {
        expect(route.request().postDataJSON()).toMatchObject({
            company_name: "First Solar",
        });
        tenants.push(tenantRow({ id: 1, name: "First Solar", role: "admin" }));
        return route.fulfill({
            status: 401,
            json: {
                status: 401,
                data: { flows: [{ id: "verify_email", is_pending: true }] },
                meta: { is_authenticated: false },
            },
        });
    });
    await page.route("**/api/auth/browser/v1/auth/email/verify", (route) => {
        expect(route.request().postDataJSON()).toEqual({ key: "123456" });
        account.current = firstAccount;
        return route.fulfill({
            json: { status: 200, meta: { is_authenticated: true } },
        });
    });
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({ json: paged(tenants) }),
    );
    await page.route("**/api/tenants/1/registered-plants/?*", (route) => {
        expect(new URL(route.request().url()).searchParams.get("name")).toBe(
            HAMAL_EIC,
        );
        return route.fulfill({
            json: { plants: [HAMAL_HIT], more: false, list_held: true },
        });
    });
    await page.route("**/api/tenants/1/sites/preview/", (route) =>
        route.fulfill({
            json: previewResponse(
                route.request().postDataJSON() as Record<string, unknown>,
            ),
        }),
    );
    const submitted: unknown[] = [];
    await page.route("**/api/tenants/1/sites/", (route) => {
        if (route.request().method() === "POST")
            submitted.push(route.request().postDataJSON());
        return route.fallback();
    });

    await continueWithRememberedPlant(page);
    await expect(
        page.getByRole("heading", { name: "Create account" }),
    ).toBeVisible();
    await page.getByLabel("Company name").fill("First Solar");
    await page.getByLabel("Email", { exact: true }).fill("owner@example.test");
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await page
        .locator("form")
        .getByRole("button", { name: "Create account" })
        .click();
    await page.getByLabel("Email code").fill("123456");
    await page
        .getByRole("button", { name: "Verify email", exact: true })
        .click();
    await expect(page).toHaveURL(/\/app\/w\/1\/$/);
    await expect(
        page.getByRole("heading", { name: "We found your plant" }),
    ).toBeVisible();
    await expect(
        page.getByText(
            `By sending this plant, you confirm ${HAMAL_EIC} (HAMAL GES)`,
            { exact: false },
        ),
    ).toBeVisible();
    expect(submitted).toEqual([]);
    expect(
        await page.evaluate(() =>
            sessionStorage.getItem("pyracast.chosenPlant"),
        ),
    ).toBeNull();

    await page.getByRole("button", { name: "Back", exact: true }).click();
    await expect(
        page.getByRole("heading", { name: "Which plant?" }),
    ).toBeVisible();
    await expect(
        page.getByRole("searchbox", { name: "Plant name or EIC code" }),
    ).toHaveValue("");
});

for (const [address, opened] of [
    [HAMAL_EIC, true],
    ["", false],
] as const)
    test(`an account that is signed in ${opened ? "registers the plant" : "brings no plant when none"} of the sign-up address`, async ({
        page,
    }) => {
        await mockApi(page, { empty: true });
        const searches: (string | null)[] = [];
        await page.route("**/api/tenants/*/registered-plants/?*", (route) => {
            const { searchParams } = new URL(route.request().url());
            searches.push(searchParams.get("name"));
            return route.fulfill({
                json: { plants: [HAMAL_HIT], more: false, list_held: true },
            });
        });
        await page.goto("/");
        await page.evaluate(() => {
            sessionStorage.setItem("pyracast.chosenPlant", "40W0000000123047");
            sessionStorage.setItem("pyracast.chosenPlantName", "Old Plant");
        });
        await page.goto(signUpPath("en", address));
        await expect(page).toHaveURL(/\/app\/w\/\d+\/$/);
        const review = page.getByRole("heading", {
            name: "We found your plant",
        });
        const add = page.getByRole("button", { name: "Add plant" }).first();
        await expect(opened ? review : add).toBeVisible();
        await expect
            .poll(() =>
                page.evaluate(() =>
                    Object.keys(sessionStorage).filter((key) =>
                        key.startsWith("pyracast.chosenPlant"),
                    ),
                ),
            )
            .toEqual([]);
        await expect(review).toHaveCount(opened ? 1 : 0);
        expect(searches).toEqual(opened ? [HAMAL_EIC] : []);
    });

test("a viewer cannot open plant registration from a remembered plant", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "First Solar", role: "viewer" }),
            ]),
        }),
    );
    const searches: string[] = [];
    await page.route("**/api/tenants/1/registered-plants/?*", (route) => {
        searches.push(route.request().url());
        return route.fulfill({
            status: 403,
            json: {},
        });
    });

    await continueWithRememberedPlant(page);
    await expect(page).toHaveURL(/\/app\/w\/1\/$/);
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).toBeVisible();
    await expect
        .poll(() =>
            page.evaluate(() => sessionStorage.getItem("pyracast.chosenPlant")),
        )
        .toBeNull();
    await expect(
        page.getByRole("heading", { name: "Which plant?" }),
    ).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Add plant" })).toHaveCount(
        0,
    );
    expect(searches).toEqual([]);
});

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";

    test(`short way finds by EIC code, shows mounting visual, edits inline and submits with consent (${language})`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        const { submitted } = await openOnboarding(page, { language });

        await page
            .getByRole("searchbox", {
                name: tr
                    ? "Santral adı veya EIC kodu"
                    : "Plant name or EIC code",
            })
            .fill(HAMAL_EIC);
        const resultButton = page.getByRole("button", {
            name: /Hamal GES/,
        });
        await expect(resultButton).toBeVisible();
        await resultButton.click();

        await expect(
            page.getByRole("heading", {
                name: tr ? "Santralinizi bulduk" : "We found your plant",
            }),
        ).toBeVisible();
        // Three primary scan groups: place, mount, power.
        await expect(
            page.getByRole("heading", { name: tr ? "Konum" : "Place" }),
        ).toBeVisible();
        await expect(
            page.getByRole("heading", {
                name: tr ? "Paneller nasıl duruyor" : "How the panels stand",
            }),
        ).toBeVisible();
        await expect(
            page.getByRole("heading", { name: tr ? "Güç" : "Power" }),
        ).toBeVisible();
        // No repeated "Public record" / "Açık kayıt" tags on individual rows.
        await expect(
            page.getByText(tr ? "Açık kayıt" : "Public record", {
                exact: true,
            }),
        ).toHaveCount(0);
        // Place shows province + safe external map link + coordinates.
        const mapLink = page.getByRole("link", {
            name: tr ? "Haritada gör" : "See on the map",
        });
        await expect(mapLink).toBeVisible();
        await expect(mapLink).toHaveAttribute(
            "href",
            /^https:\/\/www\.openstreetmap\.org\/\?mlat=39\.0938&mlon=37\.3327#map=16\//,
        );
        await expect(mapLink).toHaveAttribute("target", "_blank");
        await expect(mapLink).toHaveAttribute("rel", "noopener noreferrer");
        // Engineer wording for seller, sales scheme, and production start.
        await expect(
            page.getByText(
                tr ? "Elektriği kim satıyor" : "Who sells the electricity",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(
            page.getByText(tr ? "Toplayıcı şirket" : "Aggregator company", {
                exact: true,
            }),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? "YEKDEM, 31 Aralık 2028 tarihine kadar"
                    : "YEKDEM, until 31 December 2028",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(
            page.getByText(tr ? "Üretim başlangıcı" : "Production start", {
                exact: true,
            }),
        ).toBeVisible();
        // Technical assumptions stay closed by default and hold meter point / inverter capacity.
        const assumptions = page.locator("details.review-technical-details");
        await expect(assumptions).not.toHaveAttribute("open", "");
        await expect(
            assumptions.getByText(tr ? "Ölçüm noktası" : "Meter point", {
                exact: true,
            }),
        ).toBeHidden();
        // Compact phone layout stays well below the original ~2,100 px height.
        const phoneHeight = await page.evaluate(
            () => document.documentElement.scrollHeight,
        );
        expect(phoneHeight).toBeLessThan(1500);
        await expect(
            page.getByText(
                tr
                    ? "Sabit paneller, Güney yönüne bakıyor; hareket etmez."
                    : "Fixed panels facing South; they do not move.",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                tr
                    ? `Bu santrali göndererek ${HAMAL_EIC} (HAMAL GES) kodunu onaylar ve Pyracast'in bu santralin üretim ile plan verilerini piyasadan okumasına izin verirsiniz.`
                    : `By sending this plant, you confirm ${HAMAL_EIC} (HAMAL GES) and allow Pyracast to read this plant's production and plans from the exchange.`,
            ),
        ).toBeVisible();

        // Tap a compact fact row to edit DC capacity inline.
        await page
            .getByRole("button", {
                name: tr ? /Panel gücü \(DC\)/ : /Panel power \(DC\)/,
            })
            .click();
        await page
            .getByLabel(tr ? "Panel gücü (DC)" : "Panel power (DC)")
            .fill(tr ? "11,2" : "11.2");
        await page.getByRole("button", { name: tr ? "Tamam" : "Done" }).click();

        // Change mounting in place from fixed south to tracker.
        await page
            .getByRole("button", {
                name: tr
                    ? "Değiştir: Paneller nasıl duruyor"
                    : "Change: How the panels stand",
            })
            .click();
        await page
            .getByRole("radio", {
                name: tr ? "Tek eksenli takip" : "Single-axis tracker",
            })
            .check();
        await page.getByRole("button", { name: tr ? "Tamam" : "Done" }).click();
        await expect(
            page.getByText(
                tr
                    ? "Sıralar kuzey–güney uzanır, gün boyu doğudan batıya döner."
                    : "Rows run north–south and turn east to west with the sun.",
            ),
        ).toBeVisible();

        await page
            .getByRole("button", {
                name: tr
                    ? "Değiştir: Paneller nasıl duruyor"
                    : "Change: How the panels stand",
            })
            .click();
        const dualLabel = tr ? "Çift eksenli takip" : "Dual-axis tracker";
        await page.getByRole("radio", { name: dualLabel }).check();
        await page.getByRole("button", { name: tr ? "Tamam" : "Done" }).click();
        await expect(
            page.getByText(dualLabel, { exact: true }).first(),
        ).toBeVisible();
        await expect(
            page.getByText(/Rows run north|Sıralar kuzey/),
        ).toHaveCount(0);

        // No horizontal overflow at 390 px and zero axe accessibility violations.
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= window.innerWidth,
            ),
        ).toBe(true);
        expect(await accessibilityViolations(page)).toEqual([]);

        await page
            .getByRole("button", {
                name: tr ? "Onaya gönder" : "Send for approval",
            })
            .click();
        await expect.poll(() => submitted.length).toBe(1);
        expect(submitted[0]).toMatchObject({
            name: "Hamal GES",
            mount_card: "dual_axis",
            licence_choice: "licensed",
            seller: "aggregator",
            eic: HAMAL_EIC,
            eic_registered_name: "HAMAL GES",
            scheme: "yekdem",
            scheme_ends_on: "2028-12-31",
            dc_capacity_mw: 11.2,
            permitted_power_mw: 9,
            production_start: "2018-08-01",
        });
    });
}

test("partial known facts highlights only missing fields with reasons and allows unknown scheme", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1280, height: 800 });
    const { submitted } = await openOnboarding(page, { hits: [PARTIAL_HIT] });

    await page
        .getByRole("searchbox", { name: "Plant name or EIC code" })
        .fill("Mardin");
    await page.getByRole("button", { name: /Mardin GES/ }).click();

    await expect(
        page.getByRole("heading", { name: "We found your plant" }),
    ).toBeVisible();
    await expect(
        page.getByRole("heading", { name: "Still needed" }),
    ).toBeVisible();
    await expect(
        page.getByText(
            "Sets the morning and evening production curve; a wrong direction causes large errors.",
        ),
    ).toBeVisible();
    await expect(
        page.getByText("Sets the plant's peak output on clear days."),
    ).toBeVisible();

    await page.getByRole("radio", { name: "South", exact: true }).check();
    await page.getByLabel("Panel power (DC)").fill("10.8");
    await page.getByRole("button", { name: "Send for approval" }).click();

    await expect.poll(() => submitted.length).toBe(1);
    expect(submitted[0]).toMatchObject({
        name: "Mardin GES",
        mount_card: "ground_fixed",
        direction: "south",
        dc_capacity_mw: 10.8,
        permitted_power_mw: 8.974,
        eic: PARTIAL_EIC,
        eic_registered_name: "RA GÜNEŞ MARDİN GES",
    });
    expect(submitted[0]).not.toHaveProperty("scheme");
});

const OZE_STORAGE_HIT: MockHit = {
    name: "OZE DEPOLAMALI GES",
    code: "40W000005013262Q",
    known_facts: {
        name: "Oze Depolamalı GES",
        province: "Eskişehir",
        latitude: 39.2038,
        longitude: 31.4198,
        mount_card: "ground_fixed",
        direction: "south",
        dc_capacity_mw: 49.184,
        permitted_power_mw: 40.0,
        production_start: "2025-11-30",
        site_equipment: null,
        seller: "self",
        scheme: "yekdem",
        scheme_ends_on: "2035-12-31",
    },
};

const INTEPE_WIND_HIT: MockHit = {
    name: "İNTEPE RES",
    code: "40W000000000502J",
    known_facts: {
        name: "İntepe RES",
        province: "Çanakkale",
        latitude: 40.0279,
        longitude: 26.4388,
        mount_card: "ground_fixed",
        direction: "south",
        dc_capacity_mw: 12.956,
        permitted_power_mw: 10.0,
        production_start: "2025-05-08",
        site_equipment: "other_generation",
        seller: "aggregator",
        scheme: "market",
        scheme_ends_on: null,
    },
};

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";

    test(`storage plant with absent site_equipment asks if battery is operating (${language})`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        const { submitted } = await openOnboarding(page, {
            language,
            hits: [OZE_STORAGE_HIT],
        });

        await page
            .getByRole("searchbox", {
                name: tr
                    ? "Santral adı veya EIC kodu"
                    : "Plant name or EIC code",
            })
            .fill("Oze");
        await page.getByRole("button", { name: /Oze Depolamalı GES/ }).click();

        await expect(
            page.getByText(
                tr ? "Batarya çalışıyor mu?" : "Is the battery in operation?",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(
            page.getByRole("radio", {
                name: tr
                    ? "Hayır, batarya yok ya da henüz çalışmıyor"
                    : "No, there is no battery or it is not operating yet",
                exact: true,
            }),
        ).toBeVisible();
        await page
            .getByRole("radio", {
                name: tr ? "Evet" : "Yes",
                exact: true,
            })
            .check();
        await page
            .getByRole("button", {
                name: tr ? "Onaya gönder" : "Send for approval",
            })
            .click();

        await expect.poll(() => submitted.length).toBe(1);
        expect(submitted[0]).toMatchObject({
            name: "Oze Depolamalı GES",
            site_equipment: "storage",
        });
    });

    test(`wind plant with solar panels pre-fills other_generation visibly (${language})`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 1280, height: 800 });
        const { submitted } = await openOnboarding(page, {
            language,
            hits: [INTEPE_WIND_HIT],
        });

        await page
            .getByRole("searchbox", {
                name: tr
                    ? "Santral adı veya EIC kodu"
                    : "Plant name or EIC code",
            })
            .fill("İntepe");
        await page.getByRole("button", { name: /İntepe RES/ }).click();

        await expect(
            page.getByText(tr ? "Başka üretim" : "Other generation", {
                exact: true,
            }),
        ).toBeVisible();
        await page
            .getByRole("button", {
                name: tr ? "Onaya gönder" : "Send for approval",
            })
            .click();

        await expect.poll(() => submitted.length).toBe(1);
        expect(submitted[0]).toMatchObject({
            name: "İntepe RES",
            site_equipment: "other_generation",
        });
    });

    test(`leaving found or unlisted never leaks fields, hides Start over where Back does the same, and keeps one-line empty copy (${language})`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        const missingLocationHit: MockHit = {
            ...PARTIAL_HIT,
            known_facts: {
                ...PARTIAL_HIT.known_facts!,
                latitude: null,
                longitude: null,
                province: null,
            },
        };
        const account = await mockApi(page);
        account.current = accountWith({ language_preference: language });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: {
                    ...sessionIdentity(account.current),
                    language,
                    session_tag: "eic3-tag-1",
                },
            }),
        );
        await page.route("**/api/tenants/1/sites/", (route) =>
            route.fulfill({ json: paged([]) }),
        );
        await page.route("**/api/tenants/1/sites/location-check/", (route) =>
            route.fulfill({ status: 204 }),
        );
        await page.route("**/api/tenants/1/sites/preview/", (route) =>
            route.fulfill({
                json: previewResponse(
                    route.request().postDataJSON() as Record<string, unknown>,
                ),
            }),
        );
        await page.route("**/api/tenants/1/registered-plants/?*", (route) =>
            route.fulfill({
                json: {
                    plants: [HAMAL_HIT, missingLocationHit],
                    more: false,
                    list_held: true,
                },
            }),
        );
        await page.route("**/api/tenants/1/trash/regions/", (route) =>
            route.fulfill({ json: paged([]) }),
        );

        await page.goto("/app/");
        // Ruling 4: empty workspace shows one-line search guidance, not 5 steps.
        await expect(
            page.getByText(
                tr
                    ? "Çoğu lisanslı santral için santral adı veya EIC kodu yeterlidir."
                    : "For most licensed plants, the plant name or EIC code is enough.",
                { exact: true },
            ),
        ).toBeVisible();
        await expect(
            page.getByText(tr ? /5 kısa adım/ : /5 short steps/),
        ).toHaveCount(0);

        await page
            .getByRole("button", { name: tr ? "Santral ekle" : "Add plant" })
            .click();
        await expect(
            page.getByText(
                tr
                    ? "5 kısa adım. Konumu, panel gücünü ve lisansı ya da bağlantı anlaşmasını hazır bulundurun."
                    : "5 short steps. Have the location, the panel power and the licence or connection agreement at hand.",
                { exact: true },
            ),
        ).toBeVisible();

        // Pick a found plant -> Ruling 6: only Cancel at top and Back at bottom (no Start over).
        await page
            .getByRole("searchbox", {
                name: tr
                    ? "Santral adı veya EIC kodu"
                    : "Plant name or EIC code",
            })
            .fill("Hamal");
        await page.getByRole("button", { name: /Hamal GES/ }).click();
        await expect(
            page.getByRole("heading", {
                name: tr ? "Santralinizi bulduk" : "We found your plant",
            }),
        ).toBeVisible();
        await expect(
            page.getByRole("button", {
                name: tr ? "Baştan başla" : "Start over",
                exact: true,
            }),
        ).toHaveCount(0);
        await expect(
            page.getByRole("button", {
                name: tr ? "Vazgeç" : "Cancel",
                exact: true,
            }),
        ).toBeVisible();
        await expect(
            page.getByRole("button", {
                name: tr ? "Geri" : "Back",
                exact: true,
            }),
        ).toBeVisible();

        // Ruling 3 (found -> unlisted): Back then manual starts empty (no Hamal name or coords).
        await page
            .getByRole("button", { name: tr ? "Geri" : "Back", exact: true })
            .click();
        await page
            .getByRole("button", {
                name: tr
                    ? "Santralim listede yok veya lisanssız"
                    : "My plant is not listed or has no licence",
                exact: true,
            })
            .click();
        await expect(
            page.getByRole("button", {
                name: tr ? "Baştan başla" : "Start over",
                exact: true,
            }),
        ).toHaveCount(0);
        await expect(
            page.getByLabel(tr ? "Enlem (°)" : "Latitude (°)"),
        ).toHaveValue("");
        await expect(
            page.getByLabel(tr ? "Boylam (°)" : "Longitude (°)"),
        ).toHaveValue("");
        await expect(
            page.getByLabel(tr ? "Santral adı" : "Plant name", { exact: true }),
        ).toHaveValue("");

        // Ruling 3 (unlisted -> found): type manual name/place, Back, pick a found plant missing location -> stays blank.
        await page
            .getByLabel(tr ? "Enlem (°)" : "Latitude (°)")
            .fill(tr ? "38,5" : "38.5");
        await page
            .getByLabel(tr ? "Boylam (°)" : "Longitude (°)")
            .fill(tr ? "32,5" : "32.5");
        await page
            .getByLabel(tr ? "Santral adı" : "Plant name", { exact: true })
            .fill("Unlisted Roof");
        await page
            .getByRole("button", { name: tr ? "Geri" : "Back", exact: true })
            .click();
        await page
            .getByRole("searchbox", {
                name: tr
                    ? "Santral adı veya EIC kodu"
                    : "Plant name or EIC code",
            })
            .fill("Mardin");
        await page.getByRole("button", { name: /Mardin GES/ }).click();
        await expect(
            page.getByLabel(tr ? "Enlem (°)" : "Latitude (°)"),
        ).toHaveValue("");
        await expect(
            page.getByLabel(tr ? "Boylam (°)" : "Longitude (°)"),
        ).toHaveValue("");
        await expect(page.getByText("Unlisted Roof")).toHaveCount(0);
    });

    test(`same labels on found review and submitted record, and Not sure power consequence sits beside the answer (${language})`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        const missingPowerHit: MockHit = {
            ...HAMAL_HIT,
            known_facts: {
                ...HAMAL_HIT.known_facts!,
                permitted_power_mw: null,
            },
        };
        await openOnboarding(page, { language, hits: [missingPowerHit] });

        await page
            .getByRole("searchbox", {
                name: tr
                    ? "Santral adı veya EIC kodu"
                    : "Plant name or EIC code",
            })
            .fill("Hamal");
        await page.getByRole("button", { name: /Hamal GES/ }).click();

        // Ruling 7: unified labels on found plant review ("Lisans gücü" / "Licensed power", "Toplayıcı şirket" / "Aggregator company").
        const powerFieldset = page.getByRole("group", {
            name: tr ? "Lisans gücü" : "Licensed power",
            exact: true,
        });
        await expect(powerFieldset).toBeVisible();
        await expect(
            page.getByText(tr ? "Toplayıcı şirket" : "Aggregator company", {
                exact: true,
            }),
        ).toBeVisible();

        // Ruling 8: choosing Not sure shows the consequence immediately inside the power fieldset, not duplicated at the foot.
        await powerFieldset
            .getByRole("radio", {
                name: tr ? "Bilmiyorum" : "Not sure",
                exact: true,
            })
            .check();
        const consequencePattern = tr
            ? /Lisans gücü \(şebekeye veriş sınırı\) bilinmeden tahmin yapılamaz\./
            : /No forecasts until we know the licensed power \(grid export limit\)\./;
        await expect(powerFieldset.getByText(consequencePattern)).toBeVisible();
        await expect(page.getByText(consequencePattern)).toHaveCount(1);

        // Check submitted record screen uses the exact same labels ("Lisans gücü" and "Toplayıcı şirket").
        const pendingSite = {
            ...region,
            id: 11,
            name: "Hamal GES",
            status: "pending",
            plant: {
                ...plant,
                id: 101,
                region_id: 11,
                name: "Hamal GES",
                current_configuration: null,
                display_units: licensed100MwUnits,
                capacity: {
                    rows: [
                        {
                            state: "current",
                            dc_capacity_mw: 10.9,
                            export_limit_mw: 9.0,
                            inverter_capacity_mw: null,
                            storage: { present: false },
                            other_generation: { present: false },
                            arrays: [
                                {
                                    position: 1,
                                    dc_share: "1.000000",
                                    placement: "ground",
                                    mount: "fixed",
                                    tilt: 31,
                                    azimuth: 180,
                                    other_description: "",
                                    field_sources: { tilt: "assumed" },
                                },
                            ],
                            field_sources: {},
                        },
                    ],
                },
                regime: {
                    rows: [
                        {
                            state: "current",
                            licence_kind: "licensed",
                            feeds_consumer_at_connection_point: false,
                            connection_power_mw: null,
                            seller: "aggregator",
                            seller_other: "",
                            grid_level: null,
                            field_sources: { seller: "declared" },
                        },
                    ],
                },
                parameters: {
                    measurement_basis: "net_export",
                    production_start: "2018-08-01",
                    forecast_reasons: [
                        {
                            code: "in_review",
                            actor: "platform_admin",
                            remedy: null,
                            first_day: null,
                            missing_field: null,
                            after_approval: false,
                            progress: null,
                            mean_level: null,
                        },
                    ],
                },
                parameters_revision: 1,
            },
        };
        await page.route("**/api/tenants/1/sites/", (route) =>
            route.fulfill({ json: paged([pendingSite]) }),
        );
        await page.route("**/api/tenants/1/sites/11/", (route) =>
            route.fulfill({ json: pendingSite }),
        );
        await page.goto("/app/w/1/plants/11/forecast/");
        await expect(
            page.getByText(tr ? "Gönderilen kayıt" : "Submitted record", {
                exact: true,
            }),
        ).toBeVisible();
        await expect(
            page.locator("dt", {
                hasText: tr ? /^Lisans gücü$/ : /^Licensed power$/,
            }),
        ).toBeVisible();
        await expect(
            page.locator("dd", {
                hasText: tr ? /^Toplayıcı şirket$/ : /^Aggregator company$/,
            }),
        ).toBeVisible();
    });
}

test("unlisted or unlicensed roof plant completes today's 5-step flow at 390 px", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const { submitted } = await openOnboarding(page);

    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();

    // Step 1: Where
    await expect(page.getByText("Step 1 of 5")).toBeVisible();
    await page.getByLabel("Latitude (°)").fill("40.2");
    await page.getByLabel("Longitude (°)").fill("29.1");
    await page.getByLabel("Plant name", { exact: true }).fill("Bursa Roof");
    await page.getByRole("button", { name: "Continue" }).click();

    // Step 2: Mount
    await expect(page.getByText("Step 2 of 5")).toBeVisible();
    await page.getByRole("radio", { name: "On a roof" }).check();
    await page.getByRole("radio", { name: "South", exact: true }).check();
    await page.getByRole("button", { name: "Continue" }).click();

    // Step 3: Licence
    await expect(page.getByText("Step 3 of 5")).toBeVisible();
    await page
        .getByRole("radio", {
            name: /Unlicensed, its own site uses the energy first/,
        })
        .check();
    await page.getByRole("button", { name: "Continue" }).click();

    // Step 4: Size
    await expect(page.getByText("Step 4 of 5")).toBeVisible();
    await page.getByLabel("Panel power (DC)").fill("800");
    await page.getByRole("radio", { name: "Enter power (kW)" }).check();
    await page.getByLabel("Power in the connection agreement").fill("750");
    await page.getByRole("radio", { name: "No", exact: true }).first().check();
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2024-05-01");
    await page.getByRole("button", { name: "Continue" }).click();

    // Step 5: Review
    await expect(page.getByText("Step 5 of 5")).toBeVisible();
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        ),
    ).toBe(true);
    await page.getByRole("button", { name: "Send for approval" }).click();

    await expect.poll(() => submitted.length).toBe(1);
    expect(submitted[0]).toMatchObject({
        name: "Bursa Roof",
        mount_card: "roof",
        direction: "south",
        licence_choice: "unlicensed_own_site",
        dc_capacity_mw: 0.8,
        permitted_power_mw: 0.75,
        zero_export_device: "no",
        production_start: "2024-05-01",
    });
});

test("found-plant review shows refresh failure with retry while keeping older assumptions", async ({
    page,
}) => {
    await openOnboarding(page);
    let previewCalls = 0;
    await page.route("**/api/tenants/1/sites/preview/", (route) => {
        previewCalls += 1;
        if (previewCalls === 2) {
            return route.fulfill({
                status: 500,
                json: {
                    code: "server_error",
                    message: "Temporary preview error.",
                },
            });
        }
        return route.fulfill({
            json: previewResponse(
                route.request().postDataJSON() as Record<string, unknown>,
            ),
        });
    });

    await page
        .getByRole("searchbox", { name: "Plant name or EIC code" })
        .fill(HAMAL_EIC);
    await page.getByRole("button", { name: /Hamal GES/ }).click();
    const assumptions = page.locator("details.review-technical-details");
    await expect(assumptions).toBeVisible();

    await page.getByRole("button", { name: /Panel power \(DC\)/ }).click();
    await page.getByLabel("Panel power (DC)").fill("11.2");
    await page.getByRole("button", { name: "Done" }).click();

    const errorBlock = page.locator(".review-error");
    await expect(errorBlock).toContainText(
        "Temporary preview error. Your change is kept.",
    );
    await expect(assumptions).toBeVisible();

    await errorBlock.getByRole("button", { name: "Try again" }).click();
    await expect(errorBlock).toHaveCount(0);
    await expect(assumptions).toBeVisible();
    expect(previewCalls).toBe(3);
});

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";

    test(`found-plant review corrects, keeps and clears the inverter capacity it sends (${language})`, async ({
        page,
    }) => {
        const { submitted } = await openOnboarding(page, { language });
        const previewed: unknown[] = [];
        await page.route("**/api/tenants/1/sites/preview/", (route) => {
            const body = route.request().postDataJSON() as Record<
                string,
                unknown
            >;
            const inverter = body.inverter_capacity_mw ?? null;
            previewed.push(inverter);
            return route.fulfill({
                json: {
                    ...previewResponse(body),
                    inverter_capacity_mw: inverter,
                },
            });
        });
        await page
            .getByRole("searchbox", {
                name: tr
                    ? "Santral adı veya EIC kodu"
                    : "Plant name or EIC code",
            })
            .fill(HAMAL_EIC);
        await page.getByRole("button", { name: /Hamal GES/ }).click();

        const assumptions = page.locator("details.review-technical-details");
        await assumptions.locator("summary").click();
        const field = assumptions.getByRole("textbox", {
            name: tr ? "İnverter gücü" : "Inverter capacity",
        });
        const button = (name: string) =>
            assumptions.getByRole("button", { name, exact: true });
        const change = button(tr ? "Değiştir" : "Change");
        const save = button(tr ? "Kaydet" : "Save");

        await button(tr ? "Ekle" : "Add").click();
        await field.fill("0");
        await save.click();
        await expect(assumptions.getByRole("alert")).toHaveText(
            tr ? "0'dan büyük bir değer girin." : "Enter a value above 0.",
        );
        await field.fill(tr ? "9,8" : "9.8");
        await expect(assumptions.getByRole("alert")).toHaveCount(0);
        await field.press("Enter");
        await expect(assumptions).toContainText(
            tr ? "9,8\u00a0MW AC" : "9.8\u00a0MW AC",
        );
        expect(previewed.at(-1)).toBe(9.8);

        // A cancelled edit leaves the saved value, an emptied one takes it back.
        await change.click();
        await field.fill("7");
        await button(tr ? "Vazgeç" : "Cancel").click();
        await expect(assumptions).toContainText(tr ? "9,8" : "9.8");
        await change.click();
        await field.fill("");
        await save.click();
        await expect(button(tr ? "Ekle" : "Add")).toBeVisible();
        expect(previewed.at(-1)).toBeNull();

        await button(tr ? "Ekle" : "Add").click();
        await field.fill("8");
        await save.click();
        await expect(change).toBeVisible();
        await page
            .getByRole("button", {
                name: tr ? "Onaya gönder" : "Send for approval",
            })
            .click();
        await expect.poll(() => submitted[0]?.inverter_capacity_mw).toBe(8);
    });
}

test("found-plant inline location editor pastes map URLs and updates the map verification link", async ({
    page,
}) => {
    await openOnboarding(page);
    await page
        .getByRole("searchbox", { name: "Plant name or EIC code" })
        .fill(HAMAL_EIC);
    await page.getByRole("button", { name: /Hamal GES/ }).click();

    await page
        .getByRole("button", { name: "Change: Location", exact: true })
        .click();

    const latitude = page.getByLabel("Latitude (°)");
    const longitude = page.getByLabel("Longitude (°)");
    const mapLink = page.getByRole("link", {
        name: "See on the map",
        exact: true,
    });
    await expect(latitude).toBeVisible();
    await expect(mapLink).toBeVisible();
    await expect(mapLink).toHaveAttribute(
        "href",
        "https://www.openstreetmap.org/?mlat=39.0938&mlon=37.3327#map=16/39.0938/37.3327",
    );
    await expect(mapLink).toHaveAttribute("target", "_blank");
    await expect(mapLink).toHaveAttribute("rel", "noopener noreferrer");

    expect(
        await paste(
            latitude,
            "https://www.google.com/maps/place/Test/@37.7851,33.5891,14z/data=!8m2!3d37.7912345!4d33.5912345",
        ),
    ).toBe(true);
    await expect(latitude).toHaveValue("37.791235");
    await expect(longitude).toHaveValue("33.591235");
    await expect(mapLink).toHaveAttribute(
        "href",
        "https://www.openstreetmap.org/?mlat=37.791235&mlon=33.591235#map=16/37.791235/33.591235",
    );

    await latitude.fill("");
    await expect(mapLink).toBeHidden();
    await latitude.fill("37.791235");
    await expect(mapLink).toBeVisible();
});

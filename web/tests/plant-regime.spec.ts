import { accessibilityViolations } from "./support/accessibility";
import { errorBody } from "./support/errors";
import { sessionAnswer } from "./support/session";
import { expect, test, type Page } from "./support/test";
import {
    accountWith,
    adminUser,
    firstAccount,
    mockApi,
    paged,
    plant,
    region,
    tenantRow,
} from "./support/workspace";

const SALES_URL = "/app/w/1/plants/11/settings/?view=sales";
const MEMBERS_URL = "/app/w/1/members/";

type MockRegimeRow = {
    entry: number;
    first_day: string;
    state: "current" | "planned" | "past";
    licence_kind: "licensed" | "unlicensed";
    licence_power_mwe: number | null;
    licence_power_mwm: number | null;
    connection_power_mw: number | null;
    seller: "self" | "incumbent_supplier" | "aggregator" | "none" | "other";
    aggregator_name: string | null;
    aggregator_code: string | null;
    seller_other: string | null;
    imbalance_cost_share_pct: string | null;
    seller_fee_per_mwh: string | null;
    seller_fee_currency: string | null;
    scheme:
        "market" | "yekdem" | "yeka" | "unlicensed_purchase" | "other" | null;
    scheme_other: string | null;
    scheme_version: string | null;
    has_scheme_addition: boolean | null;
    scheme_addition: string | null;
    scheme_ends_on: string | null;
    call_letter_reference: string | null;
    call_letter_date: string | null;
    connection_agreement_date: string | null;
    acceptance_date: string | null;
    purchase_start: string | null;
    grid_level: "transmission" | "distribution" | null;
    feeds_consumer_at_connection_point: boolean | null;
    consumption_sites: {
        position: number;
        name: string;
        contract_power_kw: number | null;
        same_metering_point: boolean | null;
        subscriber_group:
            | "residential"
            | "public_private_services"
            | "industrial"
            | "agricultural"
            | "lighting"
            | "other"
            | null;
        subscriber_group_other: string | null;
        voltage_level: "low" | "medium" | "high" | null;
        tariff_time_structure: "single_rate" | "time_of_use" | null;
        meter_code: string | null;
        field_sources: Record<string, "declared" | "derived" | "assumed">;
    }[];
    field_sources: Record<string, "declared" | "derived" | "assumed">;
    warnings: (
        | "aggregator_before_ten_years"
        | "aggregator_over_100_mw"
        | "aggregator_with_balance_group"
    )[];
};

type MockParticipant = {
    revision: number;
    organization_id: number | null;
    name: string | null;
    field_sources: Record<string, "declared" | "derived" | "assumed">;
    balance_groups: {
        id: number;
        starts_on: string;
        ends_before: string | null;
        group_name: string | null;
        group_code: string | null;
        damping_pct: string | null;
        field_sources: Record<string, "declared" | "derived" | "assumed">;
        warnings: "aggregator_with_balance_group"[];
    }[];
};

const emptyParticipant: MockParticipant = {
    revision: 0,
    organization_id: null,
    name: null,
    field_sources: {},
    balance_groups: [],
};

const licensedRow: MockRegimeRow = {
    entry: 1,
    first_day: "2026-01-01",
    state: "current",
    licence_kind: "licensed",
    licence_power_mwe: 120,
    licence_power_mwm: 140,
    connection_power_mw: 120,
    seller: "aggregator",
    aggregator_name: "Anatolia Aggregator",
    aggregator_code: "AGG-120",
    seller_other: null,
    imbalance_cost_share_pct: "0.0000",
    seller_fee_per_mwh: "0.000000",
    seller_fee_currency: "TRY",
    scheme: "yekdem",
    scheme_other: null,
    scheme_version: "CB7189",
    has_scheme_addition: false,
    scheme_addition: null,
    scheme_ends_on: "2034-12-31",
    call_letter_reference: null,
    call_letter_date: null,
    connection_agreement_date: null,
    acceptance_date: null,
    purchase_start: null,
    grid_level: "transmission",
    feeds_consumer_at_connection_point: null,
    consumption_sites: [],
    field_sources: {
        licence_kind: "declared",
        licence_power_mwe: "declared",
        licence_power_mwm: "declared",
        connection_power_mw: "declared",
        seller: "declared",
        aggregator_name: "declared",
        aggregator_code: "declared",
        imbalance_cost_share_pct: "declared",
        seller_fee_per_mwh: "declared",
        seller_fee_currency: "declared",
        scheme: "declared",
        scheme_version: "declared",
        has_scheme_addition: "declared",
        scheme_ends_on: "declared",
        grid_level: "declared",
    },
    warnings: ["aggregator_over_100_mw", "aggregator_with_balance_group"],
};

const unlicensedRow: MockRegimeRow = {
    entry: 1,
    first_day: "2024-06-01",
    state: "current",
    licence_kind: "unlicensed",
    licence_power_mwe: null,
    licence_power_mwm: null,
    connection_power_mw: 0,
    seller: "incumbent_supplier",
    aggregator_name: null,
    aggregator_code: null,
    seller_other: null,
    imbalance_cost_share_pct: null,
    seller_fee_per_mwh: null,
    seller_fee_currency: null,
    scheme: "unlicensed_purchase",
    scheme_other: null,
    scheme_version: null,
    has_scheme_addition: false,
    scheme_addition: null,
    scheme_ends_on: null,
    call_letter_reference: "CM-2024-11",
    call_letter_date: "2024-01-15",
    connection_agreement_date: "2024-03-01",
    acceptance_date: "2024-05-15",
    purchase_start: "2024-06-01",
    grid_level: "distribution",
    feeds_consumer_at_connection_point: true,
    consumption_sites: [
        {
            position: 1,
            name: "Main Factory",
            contract_power_kw: 2500,
            same_metering_point: true,
            subscriber_group: "industrial",
            subscriber_group_other: null,
            voltage_level: "medium",
            tariff_time_structure: "time_of_use",
            meter_code: "MTR-9",
            field_sources: {
                name: "declared",
                contract_power_kw: "declared",
                same_metering_point: "declared",
                subscriber_group: "declared",
                voltage_level: "declared",
                tariff_time_structure: "declared",
                meter_code: "declared",
            },
        },
        {
            position: 2,
            name: "Warehouse",
            contract_power_kw: null,
            same_metering_point: false,
            subscriber_group: null,
            subscriber_group_other: null,
            voltage_level: null,
            tariff_time_structure: null,
            meter_code: null,
            field_sources: {
                name: "declared",
                same_metering_point: "declared",
            },
        },
    ],
    field_sources: {
        licence_kind: "declared",
        connection_power_mw: "declared",
        seller: "declared",
        scheme: "declared",
        has_scheme_addition: "declared",
        call_letter_reference: "declared",
        call_letter_date: "declared",
        connection_agreement_date: "declared",
        acceptance_date: "declared",
        purchase_start: "declared",
        grid_level: "assumed",
        feeds_consumer_at_connection_point: "declared",
    },
    warnings: [],
};

async function setupWorkspace(
    page: Page,
    {
        language = "en",
        role = "admin",
        regime = null,
        participant = emptyParticipant,
        visit,
    }: {
        language?: "en" | "tr";
        role?: "admin" | "viewer";
        regime?: { revision: number; rows: MockRegimeRow[] } | null;
        participant?: MockParticipant;
        visit?: { editing: boolean };
    } = {},
) {
    const account = visit
        ? accountWith({ ...adminUser, id: 71 })
        : firstAccount;
    await mockApi(page, { account: { current: account } });
    const now = await page.evaluate(() => Date.now());
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: {
                ...sessionAnswer(account, null),
                language,
                ...(visit
                    ? {
                          support: {
                              visit_id: 70,
                              tenant_id: 1,
                              workspace: "Sunfield Energy",
                              ends_at: new Date(now + 1_800_000).toISOString(),
                              editing: visit.editing,
                          },
                      }
                    : {}),
            },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({
                    id: 1,
                    name: "Sunfield Energy",
                    role: visit ? "admin" : role,
                }),
            ]),
        }),
    );
    let currentPlant = {
        ...plant,
        parameters: {
            ...plant.parameters,
            production_start: "2025-10-01",
        },
        regime,
    };
    let currentParticipant = participant;

    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([{ ...region, plant: currentPlant, reminder: null }]),
        }),
    );
    await page.route("**/api/tenants/1/market-participant/", (route) => {
        if (route.request().method() === "GET") {
            return route.fulfill({ json: currentParticipant });
        }
        return route.fallback();
    });

    return {
        setPlant(next: typeof currentPlant) {
            currentPlant = next;
        },
        getPlant() {
            return currentPlant;
        },
        setParticipant(next: MockParticipant) {
            currentParticipant = next;
        },
    };
}

test("undeclared plant explains Licence and sales in EN and TR, prefills dates and reveals seller after licence kind", async ({
    page,
}) => {
    for (const [language, copy] of [
        [
            "en",
            {
                tab: "Licence and sales",
                notDeclared: "Not declared yet.",
                help: "Record your plant's licence status, who sells its electricity and its support terms. Forecasts do not wait for this.",
                addFirst: "Add licence and sales",
                appliesFrom: "Applies from",
                licensed: "Licensed",
                unlicensed: "Unlicensed",
                selfSeller: "The plant's own company",
                incumbent: "Incumbent supplier",
                aggregator: "Aggregator",
                feedsConsumer: "Feeds a consumer at the same connection point?",
                addSite: "Add consumption site",
                currency: "Currency",
                fee: "Fee per MWh",
                save: "Save licence and sales",
            },
        ],
        [
            "tr",
            {
                tab: "Lisans ve satış",
                notDeclared: "Henüz girilmedi.",
                help: "Santralin lisans durumunu, elektriği kimin sattığını ve destek koşullarını buradan kaydedebilirsiniz. Tahminler bu bilgileri beklemez.",
                addFirst: "Lisans ve satış bilgisi ekle",
                appliesFrom: "Geçerlilik başlangıcı",
                licensed: "Lisanslı",
                unlicensed: "Lisanssız",
                selfSeller: "Santralin kendi şirketi",
                incumbent: "Görevli tedarik şirketi",
                aggregator: "Toplayıcı",
                feedsConsumer:
                    "Aynı bağlantı noktasında bir tüketiciyi besliyor mu?",
                addSite: "Tüketim tesisi ekle",
                currency: "Para birimi",
                fee: "MWh başına ücret",
                save: "Lisans ve satış bilgilerini kaydet",
            },
        ],
    ] as const) {
        await setupWorkspace(page, { language, role: "admin", regime: null });
        const posted: Record<string, unknown>[] = [];
        await page.route("**/plants/21/regime/", (route) => {
            posted.push(route.request().postDataJSON());
            return route.fulfill({
                json: {
                    ...plant,
                    regime: { revision: 1, rows: [licensedRow] },
                },
            });
        });

        await page.goto(SALES_URL);
        await expect(
            page.getByRole("button", { name: copy.tab, exact: true }),
        ).toBeVisible();
        await expect(page.getByText(copy.notDeclared)).toBeVisible();
        await expect(page.getByText(copy.help)).toBeVisible();
        // Undeclared plant must never be labelled licensed or unlicensed.
        await expect(
            page.getByRole("radio", { name: copy.licensed, exact: true }),
        ).toHaveCount(0);

        await page.getByRole("button", { name: copy.addFirst }).click();
        // First declaration prefills Applies from with production_start.
        await expect(page.getByLabel(copy.appliesFrom)).toHaveValue(
            "2025-10-01",
        );
        // Seller question is hidden until licence kind is chosen.
        await expect(
            page.getByRole("radio", { name: copy.selfSeller, exact: true }),
        ).toHaveCount(0);
        await expect(
            page.getByRole("radio", { name: copy.incumbent, exact: true }),
        ).toHaveCount(0);

        // Choose licensed -> only licensed sellers shown, no consumer/call-letter inputs.
        await page
            .getByRole("radio", { name: copy.licensed, exact: true })
            .check();
        await expect(
            page.getByRole("radio", { name: copy.selfSeller, exact: true }),
        ).toBeVisible();
        await expect(
            page.getByRole("radio", { name: copy.incumbent, exact: true }),
        ).toHaveCount(0);
        await expect(page.getByText(copy.feedsConsumer)).toHaveCount(0);
        if (language === "tr") {
            await expect(page.getByText("Şirketimiz")).toHaveCount(0);
        }

        // Choose aggregator -> currency prefilled to TRY, sends null when fee is blank.
        await page
            .getByRole("radio", { name: copy.aggregator, exact: true })
            .check();
        await expect(page.getByLabel(copy.currency)).toHaveValue("TRY");
        await expect(page.getByLabel(copy.fee)).toHaveValue("");

        // Switch to unlicensed -> incompatible seller cleared, consumer question shown first in consumers part.
        await page
            .getByRole("radio", { name: copy.unlicensed, exact: true })
            .check();
        await expect(
            page.getByRole("radio", { name: copy.selfSeller, exact: true }),
        ).toHaveCount(0);
        await expect(
            page.getByRole("radio", { name: copy.incumbent, exact: true }),
        ).toBeVisible();
        await expect(page.getByText(copy.feedsConsumer)).toBeVisible();
        // Consumption site button hidden until "Yes" is selected.
        await expect(
            page.getByRole("button", { name: copy.addSite }),
        ).toHaveCount(0);

        // Switch back to licensed + aggregator and submit with blank fee -> seller_fee_currency sent as null.
        await page
            .getByRole("radio", { name: copy.licensed, exact: true })
            .check();
        await page
            .getByRole("radio", { name: copy.aggregator, exact: true })
            .check();
        await page.getByRole("button", { name: copy.save }).click();
        await expect.poll(() => posted.length).toBe(1);
        expect(posted[0]).toMatchObject({
            operation: "add",
            revision: null,
            first_day: "2025-10-01",
            licence_kind: "licensed",
            seller: "aggregator",
            seller_fee_per_mwh: null,
            seller_fee_currency: null,
        });
    }
});

test("unlicensed plant shows Assumed badge, derived 10-year phase, consumption sites, and read-only viewer state", async ({
    page,
}) => {
    await setupWorkspace(page, {
        language: "en",
        role: "viewer",
        regime: { revision: 1, rows: [unlicensedRow] },
        participant: {
            revision: 1,
            organization_id: 9001,
            name: "Factory Solar Co",
            field_sources: { organization_id: "declared", name: "declared" },
            balance_groups: [],
        },
    });
    await page.goto(SALES_URL);
    await expect(page.getByText("Unlicensed surplus purchase")).toBeVisible();
    await expect(page.getByText("YEKDEM")).toHaveCount(0);
    await expect(page.getByText("Assumed")).toBeVisible();
    await expect(
        page.getByText("Within 10-year purchase period"),
    ).toBeVisible();
    await expect(page.getByText("Main Factory")).toBeVisible();
    await expect(page.getByText("Warehouse")).toBeVisible();
    // Connection power 0 renders as 0, not "Not set"; unknown contract power renders "Not set".
    await expect(page.getByText("0 MW")).toBeVisible();
    await expect(page.getByText("Not set").first()).toBeVisible();
    // Unlicensed plant omits the workspace participant card (V6) and viewer sees no edit buttons.
    await expect(page.getByText("Factory Solar Co")).toHaveCount(0);
    await expect(
        page.getByRole("link", { name: "Edit", exact: true }),
    ).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Add dated change" }),
    ).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Fix this entry" }),
    ).toHaveCount(0);

    // After 10-year purchase period still displays "Unlicensed surplus purchase" + "After 10-year purchase period".
    const postTenRow: MockRegimeRow = {
        ...unlicensedRow,
        purchase_start: "2014-06-01",
    };
    await setupWorkspace(page, {
        language: "tr",
        role: "admin",
        regime: { revision: 1, rows: [postTenRow] },
    });
    await page.goto(SALES_URL);
    await expect(
        page.getByText("Lisanssız ihtiyaç fazlası alımı"),
    ).toBeVisible();
    await expect(page.getByText("10 yıllık alım dönemi sonrası")).toBeVisible();
    await expect(
        page.getByRole("link", { name: "Düzenle", exact: true }),
    ).toHaveCount(0);

    // Licensed Turkish plant shows participant card with Edit link to #market-participant.
    await setupWorkspace(page, {
        language: "tr",
        role: "admin",
        regime: { revision: 1, rows: [licensedRow] },
    });
    await page.goto(SALES_URL);
    await expect(
        page.getByRole("link", { name: "Düzenle", exact: true }),
    ).toHaveAttribute("href", "/app/w/1/members/#market-participant");
});

test("warnings survive technical details save, participant handles loading/error/conflict, and read-only visit surfaces 403", async ({
    page,
}) => {
    const state = await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: { revision: 1, rows: [licensedRow] },
    });
    // Fail GET /market-participant/ first to prove error + Retry button inside Settings.
    let failParticipant = true;
    await page.route("**/api/tenants/1/market-participant/", (route) => {
        if (route.request().method() === "GET" && failParticipant) {
            return route.fulfill({
                status: 503,
                json: errorBody(
                    "busy",
                    "Market registration temporarily unavailable.",
                ),
            });
        }
        if (route.request().method() === "GET") {
            return route.fulfill({
                json: {
                    revision: 1,
                    organization_id: 1234,
                    name: "Sunfield Energy AS",
                    field_sources: {
                        organization_id: "declared",
                        name: "declared",
                    },
                    balance_groups: [
                        {
                            id: 10,
                            starts_on: "2026-01-01",
                            ends_before: null,
                            group_name: "Anatolia DSG",
                            group_code: "DSG-1",
                            damping_pct: "4.9000",
                            field_sources: {
                                starts_on: "declared",
                                group_name: "declared",
                                group_code: "declared",
                                damping_pct: "declared",
                            },
                            warnings: ["aggregator_with_balance_group"],
                        },
                    ],
                },
            });
        }
        return route.fallback();
    });

    await page.goto(SALES_URL);
    await expect(
        page.getByText("Market registration temporarily unavailable."),
    ).toBeVisible();
    failParticipant = false;
    await page.getByRole("button", { name: "Try again" }).click();
    await expect(page.getByText("Sunfield Energy AS")).toBeVisible();
    await expect(page.getByText("Anatolia DSG")).toBeVisible();
    await expect(
        page.getByText(
            "This plant's imbalance is carried by the aggregator, not by your company's balance group.",
        ),
    ).toBeVisible();

    // Save Technical details (PUT /plants/21/) returning regime with warnings intact -> warning stays on ?view=sales.
    await page.route("**/api/tenants/1/regions/11/plants/21/", (route) => {
        if (route.request().method() !== "PUT") return route.fallback();
        const updated = {
            ...state.getPlant(),
            name: "East array updated",
            parameters_revision: 2,
        };
        state.setPlant(updated);
        return route.fulfill({ json: updated });
    });
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    await page
        .getByLabel("Plant name", { exact: true })
        .fill("East array updated");
    await page.getByRole("button", { name: "Save technical details" }).click();
    await page
        .getByRole("button", { name: "Licence and sales", exact: true })
        .click();
    await expect(
        page.getByText(
            "This plant's imbalance is carried by the aggregator, not by your company's balance group.",
        ),
    ).toBeVisible();

    // Members page #market-participant: balance-group save warning & 409 conflict reload.
    await page.route("**/api/tenants/1/members/", (route) =>
        route.fulfill({ json: { members: [] } }),
    );
    await page.route("**/api/tenants/1/invitations/", (route) =>
        route.fulfill({ json: { invitations: [] } }),
    );
    await page.route("**/api/tenants/1/market-participant/", (route) => {
        if (route.request().method() === "PUT") {
            return route.fulfill({
                status: 409,
                json: {
                    code: "participant_changed",
                    message:
                        "The company market registration changed while you were editing. Check it and save again.",
                    current: {
                        revision: 2,
                        organization_id: 5678,
                        name: "Updated Co",
                        field_sources: {
                            organization_id: "declared",
                            name: "declared",
                        },
                        balance_groups: [],
                    },
                },
            });
        }
        return route.fallback();
    });
    await page.route(
        "**/api/tenants/1/market-participant/balance-groups/",
        (route) =>
            route.fulfill({
                json: {
                    revision: 3,
                    organization_id: 5678,
                    name: "Updated Co",
                    field_sources: {
                        organization_id: "declared",
                        name: "declared",
                    },
                    balance_groups: [
                        {
                            id: 11,
                            starts_on: "2026-02-01",
                            ends_before: null,
                            group_name: "New DSG",
                            group_code: null,
                            damping_pct: null,
                            field_sources: {
                                starts_on: "declared",
                                group_name: "declared",
                            },
                            warnings: ["aggregator_with_balance_group"],
                        },
                    ],
                },
            }),
    );

    await page.goto(`${MEMBERS_URL}#market-participant`);
    await expect(
        page.getByRole("heading", {
            name: "Company market registration and balance group",
        }),
    ).toBeVisible();
    await page.getByLabel("Registered company name").fill("Stale Edit");
    await page
        .getByRole("button", { name: "Save company registration" })
        .click();
    await expect(
        page.getByText(
            "The company market registration changed while you were editing. Check it and save again.",
        ),
    ).toBeVisible();

    await page
        .getByRole("button", { name: "Add balance group period" })
        .click();
    await page.getByLabel("Starts on").fill("2026-02-01");
    await page.getByLabel("Balance group name (optional)").fill("New DSG");
    await page
        .getByRole("button", { name: "Save balance group period" })
        .click();
    await expect(
        page.getByText(
            "This plant's imbalance is carried by the aggregator, not by your company's balance group.",
        ),
    ).toBeVisible();

    // Support visit read-only: writes on ?view=sales and /members/ surface support_read_only.
    await setupWorkspace(page, {
        language: "en",
        regime: { revision: 1, rows: [licensedRow] },
        visit: { editing: false },
    });
    await page.route("**/plants/21/regime/", (route) =>
        route.fulfill({
            status: 403,
            json: errorBody(
                "support_read_only",
                "Editing is off. Turn it on, then try again.",
            ),
        }),
    );
    await page.goto(SALES_URL);
    await page.getByRole("button", { name: "Fix this entry" }).first().click();
    await page.getByRole("button", { name: "Save licence and sales" }).click();
    await expect(
        page.getByText("Editing is off. Turn it on, then try again."),
    ).toBeVisible();
});

test("Licence and sales passes axe, 320px reflow, 200% text scaling and keyboard reach", async ({
    page,
}) => {
    await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: { revision: 1, rows: [unlicensedRow] },
    });
    await page.setViewportSize({ width: 320, height: 844 });
    await page.goto(SALES_URL);
    await expect(page.getByText("Unlicensed surplus purchase")).toBeVisible();

    const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth > window.innerWidth,
    );
    expect(overflow).toBe(false);
    expect(await accessibilityViolations(page)).toEqual([]);

    // Keyboard open and close editor.
    const addBtn = page.getByRole("button", { name: "Add dated change" });
    await addBtn.focus();
    await expect(addBtn).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(page.getByLabel("Applies from")).toBeVisible();
    expect(await accessibilityViolations(page)).toEqual([]);

    // 200% text scale at 320px keeps zero panel overflow.
    await page.evaluate(() => {
        document.documentElement.style.fontSize = "200%";
    });
    const scaledOverflow = await page.evaluate(
        () => document.documentElement.scrollWidth > window.innerWidth,
    );
    expect(scaledOverflow).toBe(false);

    // Escape or Cancel returns focus cleanly.
    await page.getByRole("button", { name: "Cancel" }).click();
    await expect(addBtn).toBeFocused();
});

test("editor enforces locale decimals, currency select, scheme gating, required seller_other and 409 conflict reload", async ({
    page,
}) => {
    const decimalRow: MockRegimeRow = {
        ...licensedRow,
        imbalance_cost_share_pct: "4.9000",
        seller_fee_per_mwh: "0.000000",
        seller_fee_currency: "TRY",
    };
    await setupWorkspace(page, {
        language: "tr",
        role: "admin",
        regime: { revision: 1, rows: [decimalRow] },
    });
    const posted: Record<string, unknown>[] = [];
    let attempt = 0;
    await page.route("**/plants/21/regime/", (route) => {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        posted.push(body);
        attempt++;
        if (attempt === 1) {
            return route.fulfill({
                status: 409,
                json: {
                    code: "regime_entry_changed",
                    message:
                        "Bu değişiklik siz düzenlerken değişti. Kontrol edip yeniden kaydedin.",
                    current: {
                        ...plant,
                        regime: {
                            revision: 2,
                            rows: [{ ...decimalRow, connection_power_mw: 135 }],
                        },
                    },
                },
            });
        }
        return route.fulfill({
            json: {
                ...plant,
                regime: {
                    revision: 3,
                    rows: [
                        {
                            ...decimalRow,
                            connection_power_mw: 135,
                            warnings: ["aggregator_over_100_mw"],
                        },
                    ],
                },
            },
        });
    });

    await page.goto(SALES_URL);
    await page
        .getByRole("button", { name: "Bu kaydı düzelt", exact: true })
        .click();

    // R2/V7: locale shortest decimals (4,9 and 0) and currency select.
    await expect(page.getByLabel("Dengesizlik maliyeti payı (%)")).toHaveValue(
        "4,9",
    );
    await expect(page.getByLabel("MWh başına ücret")).toHaveValue("0");
    const currency = page.getByRole("combobox", { name: "Para birimi" });
    await expect(currency).toHaveValue("TRY");
    await expect(currency.locator("option")).toHaveText(["TRY", "EUR", "USD"]);

    // S2/V1: scheme_version, scheme_ends_on and has_scheme_addition hidden under market.
    await page
        .getByLabel("Satış veya destek mekanizması")
        .selectOption("market");
    await expect(page.getByLabel("Mekanizma sürümü veya tarife")).toHaveCount(
        0,
    );
    await expect(page.getByLabel("Destek bitiş tarihi")).toHaveCount(0);
    await expect(
        page.getByLabel("Yerli katkı veya ek destek var mı?"),
    ).toHaveCount(0);
    await page
        .getByLabel("Satış veya destek mekanizması")
        .selectOption("yekdem");
    await expect(page.getByLabel("Mekanizma sürümü veya tarife")).toBeVisible();
    await expect(page.getByLabel("Destek bitiş tarihi")).toBeVisible();
    await expect(
        page.getByLabel("Yerli katkı veya ek destek var mı?"),
    ).toBeVisible();

    // S5/S6: seller=other with blank seller_other blocked client-side in focused FormAlert.
    await page.getByRole("radio", { name: "Diğer", exact: true }).check();
    await page
        .getByRole("button", { name: "Lisans ve satış bilgilerini kaydet" })
        .click();
    const alert = page.locator("main").getByRole("alert");
    await expect(alert).toBeFocused();
    await expect(alert).toContainText("Elektriği satan (diğer)");
    expect(posted).toHaveLength(0);

    // S1/R4: 409 reloads row with updated connection_power_mw=135 and lists ChangedFields.
    await page.getByRole("radio", { name: "Toplayıcı", exact: true }).check();
    await page
        .getByRole("button", { name: "Lisans ve satış bilgilerini kaydet" })
        .click();
    await expect(alert).toBeFocused();
    await expect(alert).toContainText("120");
    await expect(alert).toContainText("135");
    await expect(page.getByLabel("Bağlantı gücü (MW)")).toHaveValue("135");

    // Retry submits revision 2 with reloaded connection_power_mw 135 (no silent overwrite)
    // and announces warning receipt.
    await page
        .getByRole("button", { name: "Lisans ve satış bilgilerini kaydet" })
        .click();
    await expect.poll(() => posted.length).toBe(2);
    expect(posted[1]).toMatchObject({
        revision: 2,
        connection_power_mw: 135,
    });
    await expect(page.locator(".capacity-receipt")).toContainText(
        "Kaydedildi. Aşağıdaki uyarıları inceleyin.",
    );

    // S6 leave guard + S1 deleted-row 409: dirty editor guards navigation and disables save when deleted.
    await page.route("**/plants/21/regime/", (route) =>
        route.fulfill({
            status: 409,
            json: {
                code: "regime_entry_changed",
                message:
                    "Bu değişiklik siz düzenlerken değişti. Kontrol edip yeniden kaydedin.",
                current: {
                    ...plant,
                    regime: {
                        revision: 4,
                        rows: [{ ...decimalRow, entry: 99 }],
                    },
                },
            },
        }),
    );
    await page
        .getByRole("button", { name: "Bu kaydı düzelt", exact: true })
        .click();
    const asksBefore = await page.evaluate(() => {
        const ev = new Event("beforeunload", { cancelable: true });
        window.dispatchEvent(ev);
        return ev.defaultPrevented;
    });
    expect(asksBefore).toBe(false);
    await page.getByLabel("Bağlantı gücü (MW)").fill("140");
    const asksAfter = await page.evaluate(() => {
        const ev = new Event("beforeunload", { cancelable: true });
        window.dispatchEvent(ev);
        return ev.defaultPrevented;
    });
    expect(asksAfter).toBe(true);
    await page
        .getByRole("button", { name: "Lisans ve satış bilgilerini kaydet" })
        .click();
    await expect(
        page.getByRole("button", {
            name: "Lisans ve satış bilgilerini kaydet",
        }),
    ).toBeDisabled();
    await page.getByRole("button", { name: "Vazgeç", exact: true }).click();
});

test("unlicensed defaults, consumer auto-open, Derived tag, phase gating, viewer redaction and participant card visibility", async ({
    page,
}) => {
    // V2, V4, V6: viewer on undeclared plant sees viewer copy and no participant card.
    await setupWorkspace(page, {
        language: "en",
        role: "viewer",
        regime: null,
    });
    await page.goto(SALES_URL);
    await expect(page.getByText(/An administrator records/)).toBeVisible();
    await expect(
        page.getByRole("heading", {
            name: "Company market registration and balance group",
        }),
    ).toHaveCount(0);

    // V2, V4, V6, R3, V11: viewer on licensed aggregator hides commercial terms & warnings, shows participant read-only with Damping label.
    await setupWorkspace(page, {
        language: "en",
        role: "viewer",
        regime: {
            revision: 1,
            rows: [
                {
                    ...licensedRow,
                    imbalance_cost_share_pct: "12.5000",
                    seller_fee_per_mwh: "45.000000",
                    seller_fee_currency: "TRY",
                    warnings: ["aggregator_over_100_mw"],
                },
            ],
        },
        participant: {
            revision: 1,
            organization_id: 9001,
            name: "Sunfield Energy AS",
            field_sources: { organization_id: "declared", name: "declared" },
            balance_groups: [
                {
                    id: 1,
                    starts_on: "2026-01-01",
                    ends_before: null,
                    group_name: "Anatolia DSG",
                    group_code: "DSG-1",
                    damping_pct: "4.9000",
                    field_sources: { starts_on: "declared" },
                    warnings: [],
                },
            ],
        },
    });
    await page.goto(SALES_URL);
    await expect(page.getByText("Sunfield Energy AS")).toBeVisible();
    await expect(page.getByText("Damping 4.9%")).toBeVisible();
    await expect(page.getByText("Imbalance cost share (%)")).toHaveCount(0);
    await expect(page.getByText("Fee per MWh")).toHaveCount(0);
    await expect(page.getByText(/45 TRY\/MWh/)).toHaveCount(0);
    await expect(page.getByText(/more than 100 MW/)).toHaveCount(0);
    await expect(
        page.getByRole("link", { name: "Edit", exact: true }),
    ).toHaveCount(0);

    // Admin on licensed plant: Edit link has no underline and warnings have no role="status".
    await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: { revision: 1, rows: [licensedRow] },
    });
    await page.goto(SALES_URL);
    const editLink = page.getByRole("link", { name: "Edit", exact: true });
    await expect(editLink).toHaveCSS("text-decoration-line", "none");
    await expect(page.locator(".notice.warning")).toHaveCount(2);
    await expect(page.locator('.notice.warning[role="status"]')).toHaveCount(0);

    // Unlicensed admin: no participant card, Derived badge, noun labels, unit-free Contract power, scheme=other hides phase.
    await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: {
            revision: 1,
            rows: [
                {
                    ...unlicensedRow,
                    grid_level: "transmission",
                    field_sources: {
                        ...unlicensedRow.field_sources,
                        grid_level: "declared",
                    },
                },
            ],
        },
    });
    const postedUnlicensed: Record<string, unknown>[] = [];
    await page.route("**/plants/21/regime/", (route) => {
        postedUnlicensed.push(route.request().postDataJSON());
        return route.fulfill({
            json: {
                ...plant,
                regime: {
                    revision: 2,
                    rows: [
                        {
                            ...unlicensedRow,
                            scheme: "other",
                            scheme_other: "Custom",
                        },
                    ],
                },
            },
        });
    });
    await page.goto(SALES_URL);
    await expect(
        page.getByRole("heading", {
            name: "Company market registration and balance group",
        }),
    ).toHaveCount(0);
    await expect(page.getByText("Derived", { exact: true })).toBeVisible();
    await expect(page.getByText("Contract power: 2,500 kW")).toBeVisible();
    await expect(
        page.getByText("Licence status", { exact: true }),
    ).toBeVisible();

    // V3, V5, V9, S7: Add dated change -> Unlicensed inherits transmission, prefills unlicensed_purchase, seller=none opens site row, blank auto-opened row saves cleanly as [].
    await page.getByRole("button", { name: "Add dated change" }).click();
    await page.getByRole("radio", { name: "Unlicensed", exact: true }).check();
    await expect(page.getByLabel("Sales or support scheme")).toHaveValue(
        "unlicensed_purchase",
    );
    await expect(
        page.locator(".field-static").getByText("Transmission"),
    ).toBeVisible();
    await expect(
        page.getByRole("radio", { name: "Not known", exact: true }),
    ).toBeVisible();
    await page
        .getByRole("radio", { name: "Nobody — all used on site", exact: true })
        .check();
    await expect(page.getByLabel("Site name")).toBeVisible();
    await page.getByRole("button", { name: "Save licence and sales" }).click();
    await expect.poll(() => postedUnlicensed.length).toBe(1);
    expect(postedUnlicensed[0]).toMatchObject({
        licence_kind: "unlicensed",
        seller: "none",
        scheme: "unlicensed_purchase",
        feeds_consumer_at_connection_point: true,
        consumption_sites: [],
    });
    // S7: scheme=other hides 10-year purchase period even though purchase_start is populated.
    await expect(page.getByText("Within 10-year purchase period")).toHaveCount(
        0,
    );
});

test("market participant rejects unsafe organization ID, formats damping and closes replaced period on 409", async ({
    page,
}) => {
    await setupWorkspace(page, {
        language: "tr",
        role: "admin",
        participant: {
            revision: 1,
            organization_id: 1234,
            name: "Sunfield AS",
            field_sources: { organization_id: "declared", name: "declared" },
            balance_groups: [
                {
                    id: 10,
                    starts_on: "2026-01-01",
                    ends_before: null,
                    group_name: "Anatolia DSG",
                    group_code: "DSG-1",
                    damping_pct: "4.9000",
                    field_sources: { starts_on: "declared" },
                    warnings: [],
                },
            ],
        },
    });
    await page.route("**/api/tenants/1/members/", (route) =>
        route.fulfill({ json: { members: [] } }),
    );
    await page.route("**/api/tenants/1/invitations/", (route) =>
        route.fulfill({ json: { invitations: [] } }),
    );
    let puts = 0;
    await page.route("**/api/tenants/1/market-participant/", (route) => {
        if (route.request().method() === "PUT") {
            puts++;
            return route.fulfill({ status: 200, json: emptyParticipant });
        }
        return route.fallback();
    });
    await page.route(
        "**/api/tenants/1/market-participant/balance-groups/",
        (route) =>
            route.fulfill({
                status: 409,
                json: {
                    code: "participant_changed",
                    message:
                        "Şirket piyasa kaydı siz düzenlerken değişti. Kontrol edip yeniden kaydedin.",
                    current: {
                        revision: 2,
                        organization_id: 1234,
                        name: "Sunfield AS",
                        field_sources: {
                            organization_id: "declared",
                            name: "declared",
                        },
                        balance_groups: [
                            {
                                id: 11,
                                starts_on: "2026-01-01",
                                ends_before: null,
                                group_name: "Replaced DSG",
                                group_code: "DSG-2",
                                damping_pct: "5.2500",
                                field_sources: { starts_on: "declared" },
                                warnings: [],
                            },
                        ],
                    },
                },
            }),
    );

    await page.goto(`${MEMBERS_URL}#market-participant`);
    await expect(page.getByText("Sönümleme %4,9")).toBeVisible();

    // S4: unsafe integer > MAX_SAFE_INTEGER rejected client-side.
    await page
        .getByLabel("Piyasa organizasyon numarası")
        .fill("9007199254740993");
    await page.getByRole("button", { name: "Şirket kaydını kaydet" }).click();
    await expect(page.locator("main").getByRole("alert")).toBeFocused();
    await expect(
        page.getByLabel("Piyasa organizasyon numarası"),
    ).toHaveAttribute("aria-invalid", "true");
    expect(puts).toBe(0);

    // R2/V7/V8 + S1: open period with "Bu dönemi düzelt", see "4,9", 409 with replaced membership_id closes stale form.
    await page
        .getByRole("button", { name: "Bu dönemi düzelt", exact: true })
        .click();
    await expect(
        page.getByLabel("Sönümleme oranı (%) (isteğe bağlı)"),
    ).toHaveValue("4,9");
    await page.getByRole("button", { name: "Grup dönemini kaydet" }).click();
    await expect(page.getByText("Replaced DSG")).toBeVisible();
    await expect(
        page.getByLabel("Sönümleme oranı (%) (isteğe bağlı)"),
    ).toHaveCount(0);
    await expect(
        page.locator("main").getByRole("alert").filter({
            hasText: "Şirket piyasa kaydı siz düzenlerken değişti.",
        }),
    ).toBeFocused();
});

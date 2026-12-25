import { accessibilityViolations } from "./support/accessibility";
import { errorBody } from "./support/errors";
import { sessionAnswer } from "./support/session";
import { sitesPoll } from "./support/sites-poll";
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
    organization_id: string | null;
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

const registration = (page: Page) =>
    page.getByRole("region", {
        name: /^(Market registration|Piyasa kaydı)$/,
    });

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
        editBlockedReason = null,
    }: {
        language?: "en" | "tr";
        role?: "admin" | "viewer";
        regime?: { revision: number; rows: MockRegimeRow[] } | null;
        participant?: MockParticipant;
        visit?: { editing: boolean };
        editBlockedReason?: "suspended" | null;
    } = {},
) {
    const account = visit
        ? accountWith({ ...adminUser, id: 71 })
        : firstAccount;
    const pollSites = sitesPoll(page);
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
            json: paged([
                {
                    ...region,
                    edit_blocked_reason: editBlockedReason,
                    plant: currentPlant,
                    reminder: null,
                },
            ]),
        }),
    );
    await page.route("**/api/tenants/1/market-participant/", (route) => {
        if (route.request().method() === "GET") {
            return route.fulfill({ json: currentParticipant });
        }
        return route.fallback();
    });

    return {
        pollSites,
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

async function assertDoubledEditorLayout(page: Page) {
    const doubled = await page.evaluate(() => {
        const editor = document.querySelector(".capacity-editor");
        if (!editor)
            return {
                missing: true,
                ratios: [] as number[],
                problems: ["missing editor"],
            };
        const sampleSelectors = ["label", "legend", "input", "button"] as const;
        const samples = sampleSelectors.map((sel) => {
            const el = Array.from(
                editor.querySelectorAll<HTMLElement>(sel),
            ).find((node) => {
                const rect = node.getBoundingClientRect();
                return rect.width > 0 && rect.height > 0;
            });
            return el
                ? { sel, el, before: parseFloat(getComputedStyle(el).fontSize) }
                : null;
        });
        const all = Array.from(
            document.body.querySelectorAll<HTMLElement>("*"),
        );
        const sizes = all.map((el) =>
            parseFloat(getComputedStyle(el).fontSize),
        );
        document.documentElement.style.fontSize = "200%";
        all.forEach((el, idx) => {
            const px = sizes[idx]!;
            if (Number.isFinite(px) && px > 0)
                el.style.fontSize = `${px * 2}px`;
        });
        const ratios = samples.map((sample) =>
            sample
                ? parseFloat(getComputedStyle(sample.el).fontSize) /
                  sample.before
                : 0,
        );
        const problems: string[] = [];
        if (document.documentElement.scrollWidth > window.innerWidth) {
            problems.push(
                `document scrollWidth ${document.documentElement.scrollWidth} > ${window.innerWidth}`,
            );
        }
        for (const el of editor.querySelectorAll<HTMLElement>(
            "input, select, button, label, legend",
        )) {
            const rect = el.getBoundingClientRect();
            if (rect.width === 0 && rect.height === 0) continue;
            if (rect.right > window.innerWidth + 1) {
                problems.push(
                    `${el.tagName} (${el.getAttribute("name") ?? el.textContent?.trim().slice(0, 20)}) right=${rect.right} > ${window.innerWidth}`,
                );
            }
            if (
                (el.tagName === "BUTTON" ||
                    el.tagName === "LEGEND" ||
                    el.tagName === "LABEL") &&
                el.scrollWidth > el.clientWidth + 1
            ) {
                problems.push(
                    `${el.tagName} (${el.textContent?.trim().slice(0, 20)}) clipped ${el.scrollWidth} > ${el.clientWidth}`,
                );
            }
        }
        return { missing: samples.some((s) => s === null), ratios, problems };
    });
    expect(doubled.missing).toBe(false);
    for (const ratio of doubled.ratios)
        expect(ratio).toBeGreaterThanOrEqual(1.99);
    expect(doubled.problems).toEqual([]);
}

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
            feedsConsumer: "Does its own site use the energy first?",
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
            feedsConsumer: "Enerjiyi önce kendi tesisi mi kullanıyor?",
            addSite: "Tüketim tesisi ekle",
            currency: "Para birimi",
            fee: "MWh başına ücret",
            save: "Lisans ve satış bilgilerini kaydet",
        },
    ],
] as const) {
    test(`undeclared plant explains Licence and sales in ${language}, prefills dates and reveals seller after licence kind`, async ({
        page,
    }) => {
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
        await expect(page.getByText(copy.help)).toHaveCount(0);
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

        // Choose licensed -> only licensed sellers shown, no consumer inputs.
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

        // Choose aggregator -> hidden commercial fields stay absent.
        await page
            .getByRole("radio", { name: copy.aggregator, exact: true })
            .check();
        await expect(page.getByLabel(copy.currency)).toHaveCount(0);
        await expect(page.getByLabel(copy.fee)).toHaveCount(0);

        // Switch to unlicensed -> incompatible seller cleared, consumer question shown.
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
        await expect(
            page.getByRole("button", { name: copy.addSite }),
        ).toHaveCount(0);

        // Switch back to licensed + aggregator and submit.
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
        });
    });
}

test("unlicensed plant shows product-read fields and read-only viewer state", async ({
    page,
}) => {
    await setupWorkspace(page, {
        language: "en",
        role: "viewer",
        regime: { revision: 1, rows: [unlicensedRow] },
        participant: {
            revision: 1,
            organization_id: "9001",
            name: "Factory Solar Co",
            field_sources: { organization_id: "declared", name: "declared" },
            balance_groups: [],
        },
    });
    await page.goto(SALES_URL);
    await expect(page.getByText("Unlicensed", { exact: true })).toBeVisible();
    await expect(
        page.getByText("Incumbent supplier", { exact: true }),
    ).toBeVisible();
    await expect(page.getByText("Assumed", { exact: true })).toBeVisible();
    await expect(
        page.getByText("Within 10-year purchase period"),
    ).toBeVisible();
    await expect(page.getByText("Derived", { exact: true })).toHaveCount(0);
    await expect(page.getByText("Yes", { exact: true })).toBeVisible();
    // Hidden fields stay absent from the card.
    await expect(page.getByText("Unlicensed surplus purchase")).toHaveCount(0);
    await expect(page.getByText("Main Factory")).toHaveCount(0);
    // Unlicensed plant omits the workspace participant card and viewer sees no edit buttons.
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
});

test("unlicensed plant after 10-year purchase period displays Turkish post-period label without Derived badge", async ({
    page,
}) => {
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
    await expect(page.getByText("10 yıllık alım dönemi sonrası")).toBeVisible();
    await expect(page.getByText("Türetildi", { exact: true })).toHaveCount(0);
    await expect(page.getByText("Varsayılan", { exact: true })).toBeVisible();
    await expect(
        page.getByRole("link", { name: "Düzenle", exact: true }),
    ).toHaveCount(0);
});

for (const role of ["admin", "viewer"] as const)
    test(`the market registration of a licensed plant is empty for ${role === "admin" ? "an administrator to fill" : "a member and stays out of sight"}`, async ({
        page,
    }) => {
        await setupWorkspace(page, {
            language: "tr",
            role,
            regime: { revision: 1, rows: [licensedRow] },
        });
        const read = page.waitForResponse("**/market-participant/");
        await page.goto(SALES_URL);
        await (await read).finished();
        await expect(
            page.getByRole("heading", { name: "Lisans ve satış" }),
        ).toBeAttached();
        const section = registration(page);
        await expect(section).toHaveCount(role === "admin" ? 1 : 0);
        if (role === "viewer") return;
        await expect(section).toContainText("Tüm şirket için geçerlidir.");
        await expect(
            section.getByRole("button", { name: "Kaydet", exact: true }),
        ).toHaveCount(1);
        await section.getByRole("button", { name: "Grup dönemi ekle" }).click();
        await section
            .getByRole("button", { name: "Kaydet", exact: true })
            .click();
        await expect(section.getByRole("alert")).toContainText(
            "Başlangıç tarihi: Tarih seçin.",
        );
        await expect(section.getByLabel("Başlangıç tarihi")).toHaveAttribute(
            "aria-invalid",
            "true",
        );
    });

test("participant card recovers from 503 error and warnings survive technical details save", async ({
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
                    organization_id: "1234",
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
    await expect(page.getByLabel("Registered company name")).toHaveValue(
        "Sunfield Energy AS",
    );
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
});

test("market registration handles participant 409 conflict reload and balance-group save warning", async ({
    page,
}) => {
    await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: { revision: 1, rows: [licensedRow] },
        participant: {
            revision: 1,
            organization_id: "1234",
            name: "Sunfield Energy AS",
            field_sources: {
                organization_id: "declared",
                name: "declared",
            },
            balance_groups: [],
        },
    });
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
                        organization_id: "5678",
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
                    organization_id: "5678",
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

    await page.goto(SALES_URL);
    await expect(
        page.getByRole("heading", {
            name: "Market registration",
        }),
    ).toBeVisible();
    await page.getByLabel("Registered company name").fill("Stale Edit");
    await registration(page)
        .getByRole("button", { name: "Save", exact: true })
        .click();
    await expect(
        page.getByText(
            "The company market registration changed while you were editing. Check it and save again.",
        ),
    ).toBeVisible();

    await registration(page)
        .getByRole("button", { name: "Cancel", exact: true })
        .click();
    await expect(page.getByLabel("Registered company name")).toHaveValue(
        "Updated Co",
    );
    await page
        .getByRole("button", { name: "Add balance group period" })
        .click();
    await page.getByLabel("Starts on").fill("2026-02-01");
    await page.getByLabel("Balance group name (optional)").fill("New DSG");
    await registration(page)
        .getByRole("button", { name: "Save", exact: true })
        .click();
    await expect(
        page.getByText(
            "During this period a plant in this workspace sells through an aggregator. That plant's imbalance is carried by the aggregator, not by this balance group. Check the plant's Licence and sales.",
        ),
    ).toBeVisible();
});

test("read-only support visit surfaces 403 on Settings regime save", async ({
    page,
}) => {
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
    await expect(
        page.getByText("Incumbent supplier", { exact: true }),
    ).toBeVisible();

    const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth > window.innerWidth,
    );
    expect(overflow).toBe(false);
    expect(await accessibilityViolations(page)).toEqual([]);

    const addBtn = page.getByRole("button", { name: "Add dated change" });
    await addBtn.focus();
    await expect(addBtn).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(page.getByLabel("Applies from")).toBeVisible();
    expect(await accessibilityViolations(page)).toEqual([]);
    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(addBtn).toBeFocused();

    const editBtn = page.getByRole("button", { name: "Fix this entry" });
    await editBtn.focus();
    await expect(editBtn).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(
        page.getByRole("radio", { name: "Unlicensed", exact: true }),
    ).toBeChecked();
    expect(await accessibilityViolations(page)).toEqual([]);

    await assertDoubledEditorLayout(page);

    const reached = new Set<string>();
    await page.getByLabel("Applies from").focus();
    for (let step = 0; step < 40; step++) {
        const active = await page.evaluate(() => {
            const el = document.activeElement as HTMLElement | null;
            return el?.getAttribute("name") || el?.textContent?.trim() || "";
        });
        reached.add(active);
        if (active === "Save licence and sales") break;
        await page.keyboard.press("Tab");
    }
    expect(reached.has("licence_kind")).toBe(true);
    expect(reached.has("seller")).toBe(true);
    expect(reached.has("feeds_consumer_at_connection_point")).toBe(true);
    expect(reached.has("Save licence and sales")).toBe(true);

    await page.keyboard.press("Escape");
    await expect(editBtn).toBeFocused();
});

for (const [language, text] of [
    ["en", { edit: "Fix this entry", day: "Applies from", cancel: "Cancel" }],
    [
        "tr",
        {
            edit: "Bu kaydı düzelt",
            day: "Geçerlilik başlangıcı",
            cancel: "Vazgeç",
        },
    ],
] as const)
    test(`Escape closes only an unchanged licence editor in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await setupWorkspace(page, {
            language,
            role: "admin",
            regime: { revision: 1, rows: [licensedRow] },
        });
        await page.goto(SALES_URL);
        const edit = page.getByRole("button", { name: text.edit, exact: true });
        const day = page.getByLabel(text.day);
        await edit.click();
        await day.focus();
        await page.keyboard.press("Escape");
        await expect(day).toHaveCount(0);
        await expect(edit).toBeFocused();

        await edit.click();
        await day.fill("2026-02-03");
        await page.keyboard.press("Escape");
        await expect(day).toHaveValue("2026-02-03");
        await page
            .getByRole("button", { name: text.cancel, exact: true })
            .click();
        await expect(day).toHaveCount(0);
    });

test("editor enforces required seller_other, 409 conflict reload and leave guard", async ({
    page,
}) => {
    await setupWorkspace(page, {
        language: "tr",
        role: "admin",
        regime: { revision: 1, rows: [licensedRow] },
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
                            rows: [{ ...licensedRow, first_day: "2026-02-01" }],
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
                            ...licensedRow,
                            first_day: "2026-02-01",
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

    // seller=other with blank seller_other blocked client-side in focused FormAlert.
    await page.getByRole("radio", { name: "Diğer", exact: true }).check();
    await page
        .getByRole("button", { name: "Lisans ve satış bilgilerini kaydet" })
        .click();
    const alert = page.locator("main").getByRole("alert");
    await expect(alert).toBeFocused();
    await expect(alert).toContainText("Elektriği satan (diğer)");
    expect(posted).toHaveLength(0);

    // 409 reloads row with updated first_day and lists ChangedFields.
    await page.getByRole("radio", { name: "Toplayıcı", exact: true }).check();
    await page
        .getByRole("button", { name: "Lisans ve satış bilgilerini kaydet" })
        .click();
    await expect(alert).toBeFocused();
    await expect(alert).toContainText("1 Ocak 2026");
    await expect(alert).toContainText("1 Şubat 2026");
    await expect(page.getByLabel("Geçerlilik başlangıcı")).toHaveValue(
        "2026-02-01",
    );

    // Retry submits revision 2 with reloaded first_day and announces warning receipt.
    await page
        .getByRole("button", { name: "Lisans ve satış bilgilerini kaydet" })
        .click();
    await expect.poll(() => posted.length).toBe(2);
    expect(posted[1]).toMatchObject({
        revision: 2,
        first_day: "2026-02-01",
    });
    await expect(page.locator(".capacity-receipt")).toContainText(
        "Kaydedildi. Aşağıdaki uyarıları inceleyin.",
    );

    // Leave guard + deleted-row 409: dirty editor guards navigation and disables save when deleted.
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
                        rows: [{ ...licensedRow, entry: 99 }],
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
    await page.getByLabel("Geçerlilik başlangıcı").fill("2026-03-01");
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

test("viewer on undeclared plant sees plain empty state and omits participant card", async ({
    page,
}) => {
    await setupWorkspace(page, {
        language: "en",
        role: "viewer",
        regime: null,
    });
    await page.goto(SALES_URL);
    await expect(
        page.getByText("Not declared yet.", { exact: true }),
    ).toBeVisible();
    await expect(page.getByText(/An administrator records/)).toHaveCount(0);
    await expect(
        page.getByRole("heading", {
            name: "Market registration",
        }),
    ).toHaveCount(0);
});

test("viewer on licensed aggregator redacts commercial terms and warnings with read-only participant damping", async ({
    page,
}) => {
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
            organization_id: "9007199254740993",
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
    await expect(page.getByText("9007199254740993")).toBeVisible();
    await expect(page.getByText("Sunfield Energy AS")).toBeVisible();
    await expect(page.getByText("Damping 4.9%")).toBeVisible();
    await expect(page.getByText("Imbalance cost share (%)")).toHaveCount(0);
    await expect(page.getByText("Fee per MWh")).toHaveCount(0);
    await expect(page.getByText(/45 TRY\/MWh/)).toHaveCount(0);
    await expect(page.getByText(/more than 100 MW/)).toHaveCount(0);
    await expect(
        page.getByRole("link", { name: "Edit", exact: true }),
    ).toHaveCount(0);
});

test("an administrator of a licensed plant sees its amber warnings without a status role", async ({
    page,
}) => {
    await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: { revision: 1, rows: [licensedRow] },
        participant: {
            revision: 1,
            organization_id: "1234",
            name: "Sunfield Energy AS",
            field_sources: { organization_id: "declared", name: "declared" },
            balance_groups: [],
        },
    });
    await page.goto(SALES_URL);
    await expect(page.locator(".notice.warning")).toHaveCount(2);
    await expect(page.locator('.notice.warning[role="status"]')).toHaveCount(0);
});

test("unlicensed admin defaults set consumer presence when seller is none and omit Derived tag", async ({
    page,
}) => {
    await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: {
            revision: 1,
            rows: [unlicensedRow],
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
                            seller: "none",
                            feeds_consumer_at_connection_point: true,
                        },
                    ],
                },
            },
        });
    });
    await page.goto(SALES_URL);
    await expect(
        page.getByRole("heading", {
            name: "Market registration",
        }),
    ).toHaveCount(0);
    await expect(page.getByText("Derived", { exact: true })).toHaveCount(0);
    await expect(
        page.getByText("Licence status", { exact: true }),
    ).toBeVisible();

    await page.getByRole("button", { name: "Add dated change" }).click();
    await page.getByRole("radio", { name: "Unlicensed", exact: true }).check();
    await expect(
        page.getByRole("radio", { name: "Not known", exact: true }),
    ).toBeVisible();
    await page
        .getByRole("radio", { name: "Nobody — all used on site", exact: true })
        .check();
    await page.getByRole("button", { name: "Save licence and sales" }).click();
    await expect.poll(() => postedUnlicensed.length).toBe(1);
    expect(postedUnlicensed[0]).toMatchObject({
        licence_kind: "unlicensed",
        seller: "none",
        feeds_consumer_at_connection_point: true,
    });
    await expect(
        page.getByText("Within 10-year purchase period"),
    ).toBeVisible();
    await expect(page.getByText("Derived", { exact: true })).toHaveCount(0);
});

test("market participant rejects non-positive organization ID, carries 64-bit IDs as text, formats damping and closes replaced period on 409", async ({
    page,
}) => {
    await setupWorkspace(page, {
        language: "tr",
        role: "admin",
        regime: { revision: 1, rows: [licensedRow] },
        participant: {
            revision: 1,
            organization_id: "9007199254740993",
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
    const putBodies: Record<string, unknown>[] = [];
    await page.route("**/api/tenants/1/market-participant/", (route) => {
        if (route.request().method() === "PUT") {
            const body = route.request().postDataJSON() as Record<
                string,
                unknown
            >;
            putBodies.push(body);
            return route.fulfill({
                status: 200,
                json: {
                    revision: 2,
                    organization_id: body.organization_id,
                    name: body.name,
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
                            field_sources: { starts_on: "declared" },
                            warnings: [],
                        },
                    ],
                },
            });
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
                        revision: 3,
                        organization_id: "9007199254740993",
                        name: "Sunfield Energy AS",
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

    await page.goto(SALES_URL);
    await expect(page.getByText("Sönümleme %4,9")).toBeVisible();
    await expect(page.getByLabel("Piyasa organizasyon numarası")).toHaveValue(
        "9007199254740993",
    );

    // Non-positive organization ID rejected client-side.
    await page.getByLabel("Piyasa organizasyon numarası").fill("0");
    await registration(page)
        .getByRole("button", { name: "Kaydet", exact: true })
        .click();
    await expect(page.locator("main").getByRole("alert")).toBeFocused();
    await expect(
        page.getByLabel("Piyasa organizasyon numarası"),
    ).toHaveAttribute("aria-invalid", "true");
    expect(putBodies).toHaveLength(0);
    await expect(
        page.getByRole("button", { name: "Vazgeç", exact: true }),
    ).toBeVisible();

    // Organization ID above Number.MAX_SAFE_INTEGER round-trips intact when editing company name.
    await page
        .getByLabel("Piyasa organizasyon numarası")
        .fill("9007199254740993");
    await page.getByLabel("Kayıtlı şirket adı").fill("Sunfield Energy AS");
    await registration(page)
        .getByRole("button", { name: "Kaydet", exact: true })
        .click();
    await expect.poll(() => putBodies.length).toBe(1);
    expect(putBodies[0]).toEqual({
        expected_revision: 1,
        organization_id: "9007199254740993",
        name: "Sunfield Energy AS",
    });
    await expect(page.getByLabel("Piyasa organizasyon numarası")).toHaveValue(
        "9007199254740993",
    );

    // R2/V7/V8 + S1: open period with "Bu dönemi düzelt", see "4,9", 409 with replaced membership_id closes stale form.
    await page
        .getByRole("button", { name: "Bu dönemi düzelt", exact: true })
        .click();
    await expect(
        page.getByLabel("Sönümleme oranı (%) (isteğe bağlı)"),
    ).toHaveValue("4,9");
    await registration(page)
        .getByRole("button", { name: "Kaydet", exact: true })
        .click();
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

test("dated regime history supports deletion, conflict/error handling, and planned/past cards", async ({
    page,
}) => {
    const plannedRow: MockRegimeRow = {
        ...licensedRow,
        entry: 3,
        first_day: "2027-06-01",
        state: "planned",
        seller: "other",
        aggregator_name: null,
        aggregator_code: null,
        seller_other: "Bilateral Buyer",
        connection_power_mw: null,
        scheme: "other",
        scheme_other: "PPA",
        scheme_version: null,
        has_scheme_addition: true,
        scheme_addition: "Local panels",
        scheme_ends_on: null,
        grid_level: null,
        warnings: [],
    };
    const currentRow: MockRegimeRow = {
        ...unlicensedRow,
        entry: 2,
        first_day: "2020-02-29",
        state: "current",
        call_letter_reference: null,
        call_letter_date: null,
        connection_agreement_date: null,
        acceptance_date: null,
        purchase_start: "2020-02-29",
        feeds_consumer_at_connection_point: false,
        consumption_sites: [],
    };
    const pastRow: MockRegimeRow = {
        ...unlicensedRow,
        entry: 1,
        first_day: "2018-01-01",
        state: "past",
        purchase_start: null,
        feeds_consumer_at_connection_point: null,
        consumption_sites: [],
    };

    const state = await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: { revision: 2, rows: [plannedRow, currentRow, pastRow] },
        participant: {
            revision: 1,
            organization_id: "5511",
            name: "Horizon Solar AS",
            field_sources: { organization_id: "declared", name: "declared" },
            balance_groups: [
                {
                    id: 1,
                    starts_on: "2026-01-01",
                    ends_before: "2026-12-31",
                    group_name: "Bounded DSG",
                    group_code: "BND-1",
                    damping_pct: "2.5000",
                    field_sources: { starts_on: "declared" },
                    warnings: [],
                },
                {
                    id: 2,
                    starts_on: "2027-01-01",
                    ends_before: null,
                    group_name: null,
                    group_code: null,
                    damping_pct: null,
                    field_sources: { starts_on: "declared" },
                    warnings: [],
                },
            ],
        },
    });

    const deletedRequests: Record<string, unknown>[] = [];
    let deleteStep = 0;
    await page.route("**/plants/21/regime/", (route) => {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        deletedRequests.push(body);
        deleteStep++;
        if (deleteStep === 1) {
            return route.fulfill({
                status: 503,
                json: errorBody("busy", "Regime save unavailable."),
            });
        }
        if (deleteStep === 2) {
            const current = {
                ...state.getPlant(),
                regime: {
                    revision: 3,
                    rows: [plannedRow, currentRow, pastRow],
                },
            };
            state.setPlant(current);
            return route.fulfill({
                status: 409,
                json: {
                    code: "regime_entry_changed",
                    message: "This change changed while you were editing.",
                    current,
                },
            });
        }
        if (deleteStep === 3) {
            const next = {
                ...state.getPlant(),
                regime: { revision: 4, rows: [currentRow, pastRow] },
            };
            state.setPlant(next);
            return route.fulfill({ json: next });
        }
        const conflictRemoved = {
            ...state.getPlant(),
            regime: { revision: 5, rows: [plannedRow, currentRow] },
        };
        state.setPlant(conflictRemoved);
        return route.fulfill({
            status: 409,
            json: {
                code: "regime_entry_changed",
                message: "Entry was already removed elsewhere.",
                current: conflictRemoved,
            },
        });
    });

    await page.goto(SALES_URL);
    await expect(page.getByText("Planned", { exact: true })).toBeVisible();
    await expect(page.getByText("Past", { exact: true })).toBeVisible();
    await expect(page.getByText(/Bilateral Buyer/)).toBeVisible();
    await expect(page.getByText("Bounded DSG")).toBeVisible();
    await expect(
        page.getByText("1 January 2026 – 30 December 2026"),
    ).toBeVisible();
    await expect(page.getByText("Starts 1 January 2027")).toBeVisible();

    const plannedCard = page.locator("article.capacity-layout").first();
    await plannedCard
        .getByRole("button", { name: "Delete", exact: true })
        .click();
    await expect(page.getByText("Delete this dated entry?")).toBeVisible();
    await plannedCard
        .getByRole("button", { name: "Cancel", exact: true })
        .click();
    await expect(page.getByText("Delete this dated entry?")).toHaveCount(0);

    // 503 failure, 409 conflict closes confirmation for a fresh confirm, then 200 delete success.
    await plannedCard
        .getByRole("button", { name: "Delete", exact: true })
        .click();
    await plannedCard
        .getByRole("button", { name: "Delete", exact: true })
        .click();
    await expect(page.getByText("Regime save unavailable.")).toBeVisible();

    await plannedCard
        .getByRole("button", { name: "Delete", exact: true })
        .click();
    await expect(
        page.getByText("This change changed while you were editing."),
    ).toBeVisible();
    await expect(page.getByText("Delete this dated entry?")).toHaveCount(0);

    await plannedCard
        .getByRole("button", { name: "Delete", exact: true })
        .click();
    await plannedCard
        .getByRole("button", { name: "Delete", exact: true })
        .click();
    await expect(page.locator(".capacity-receipt")).toHaveText(
        "Entry deleted.",
    );
    expect(deletedRequests[2]).toMatchObject({
        operation: "delete",
        revision: 3,
        entry: 3,
    });

    // 409 conflict where the deleted entry is already absent closes confirmation and leaves only planned deletable.
    const pastCard = page.locator("article.capacity-layout").last();
    await pastCard.getByRole("button", { name: "Delete", exact: true }).click();
    await pastCard.getByRole("button", { name: "Delete", exact: true }).click();
    await expect(
        page.getByText("Entry was already removed elsewhere."),
    ).toBeVisible();
    await expect(page.getByText("Delete this dated entry?")).toHaveCount(0);
    // Only the planned entry can be deleted when currentRow is the sole in-force row.
    await expect(
        page.getByRole("button", { name: "Delete", exact: true }),
    ).toHaveCount(1);
});

test("read-only support visit lifts 403 on dated regime deletion", async ({
    page,
}) => {
    const plannedRow: MockRegimeRow = {
        ...licensedRow,
        entry: 3,
        first_day: "2027-06-01",
        state: "planned",
        warnings: [],
    };
    const currentRow: MockRegimeRow = {
        ...unlicensedRow,
        entry: 2,
        first_day: "2020-02-29",
        state: "current",
    };
    await setupWorkspace(page, {
        language: "en",
        regime: { revision: 2, rows: [plannedRow, currentRow] },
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
    const visitPlannedCard = page.locator("article.capacity-layout").first();
    await visitPlannedCard
        .getByRole("button", { name: "Delete", exact: true })
        .click();
    await visitPlannedCard
        .getByRole("button", { name: "Delete", exact: true })
        .click();
    await expect(
        page.getByText("Editing is off. Turn it on, then try again."),
    ).toBeVisible();
});

test("suspended region shows edit-blocked notice and hides regime edit controls", async ({
    page,
}) => {
    await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: { revision: 1, rows: [unlicensedRow] },
        editBlockedReason: "suspended",
    });
    await page.goto(SALES_URL);
    await expect(
        page.getByRole("button", { name: "Add dated change" }),
    ).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Fix this entry" }),
    ).toHaveCount(0);
    await expect(page.locator(".notice").first()).toBeVisible();
});

test("suspended undeclared plant shows plain empty state and hides Add button", async ({
    page,
}) => {
    await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: null,
        editBlockedReason: "suspended",
    });
    await page.goto(SALES_URL);
    await expect(page.locator(".notice").first()).toBeVisible();
    await expect(
        page.getByText("Not declared yet.", { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText(
            "Record your plant's licence status, who sells its electricity and its support terms. Forecasts do not wait for this.",
        ),
    ).toHaveCount(0);
    await expect(page.getByText(/An administrator records/)).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Add licence and sales" }),
    ).toHaveCount(0);
});

test("unlicensed editor edits tri-state consumer presence, Escape cancel, 409 diff, and latestPlant revision", async ({
    page,
}) => {
    const state = await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: { revision: 1, rows: [unlicensedRow] },
    });
    const posted: Record<string, unknown>[] = [];
    let submitCount = 0;
    await page.route("**/plants/21/regime/", (route) => {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        posted.push(body);
        submitCount++;
        if (submitCount === 1) {
            const changed: MockRegimeRow = {
                ...unlicensedRow,
                feeds_consumer_at_connection_point: false,
            };
            return route.fulfill({
                status: 409,
                json: {
                    code: "regime_entry_changed",
                    message:
                        "This change changed while you were editing. Check it and save again.",
                    current: {
                        ...state.getPlant(),
                        regime: { revision: 2, rows: [changed] },
                    },
                },
            });
        }
        const savedRow: MockRegimeRow = {
            ...unlicensedRow,
            seller: "other",
            seller_other: "Cold Storage Co",
            feeds_consumer_at_connection_point: true,
        };
        return route.fulfill({
            json: {
                ...state.getPlant(),
                regime: { revision: 3, rows: [savedRow] },
            },
        });
    });

    await page.goto(SALES_URL);
    await page
        .getByRole("button", { name: "Fix this entry", exact: true })
        .click();
    // Escape cancels open editor cleanly when focus is inside the editor.
    const appliesFrom = page.getByLabel("Applies from");
    await appliesFrom.focus();
    await page.keyboard.press("Escape");
    await expect(page.getByLabel("Applies from")).toHaveCount(0);

    await page
        .getByRole("button", { name: "Fix this entry", exact: true })
        .click();
    // Tri-state feeds_consumer_at_connection_point toggling.
    await page.getByRole("radio", { name: "No", exact: true }).check();
    await page.getByRole("radio", { name: "Not known", exact: true }).check();
    await page.getByRole("radio", { name: "Yes", exact: true }).check();

    // 409 diff covers feeds_consumer_at_connection_point, reloads with feeds=No.
    await page.getByRole("button", { name: "Save licence and sales" }).click();
    const alert = page.locator("main").getByRole("alert");
    await expect(alert).toBeFocused();
    await expect(alert).toContainText("Its own site uses the energy first");
    await expect(
        page.getByRole("radio", { name: "No", exact: true }),
    ).toBeChecked();

    await page.getByRole("radio", { name: "Other", exact: true }).check();
    await page
        .getByLabel("Who sells the electricity (other)")
        .fill("Cold Storage Co");
    await page.getByRole("radio", { name: "Yes", exact: true }).check();
    await page.getByRole("button", { name: "Save licence and sales" }).click();

    await expect.poll(() => posted.length).toBe(2);
    expect(posted[1]).toMatchObject({
        revision: 2,
        seller: "other",
        seller_other: "Cold Storage Co",
        feeds_consumer_at_connection_point: true,
    });
    await expect(page.getByText(/Cold Storage Co/)).toBeVisible();

    // Stale /sites/ refresh (revision 2 < saved revision 3) keeps Cold Storage Co; newer revision 4 replaces it.
    state.setPlant({
        ...state.getPlant(),
        regime: { revision: 2, rows: [unlicensedRow] },
    });
    await state.pollSites();
    await expect(page.getByText(/Cold Storage Co/)).toBeVisible();
    state.setPlant({
        ...state.getPlant(),
        regime: {
            revision: 4,
            rows: [
                {
                    ...unlicensedRow,
                    seller: "other",
                    seller_other: "Updated Buyer Co",
                },
            ],
        },
    });
    await state.pollSites();
    await expect(page.getByText(/Updated Buyer Co/)).toBeVisible();
});

test("licensed editor covers radio error focus, seller_other, and add-mode conflict", async ({
    page,
}) => {
    const otherRow: MockRegimeRow = {
        ...licensedRow,
        seller: "other",
        aggregator_name: null,
        aggregator_code: null,
        seller_other: "Partner Co",
        warnings: [],
    };
    const state = await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: { revision: 1, rows: [otherRow] },
    });
    const posted: Record<string, unknown>[] = [];
    let attempt = 0;
    await page.route("**/plants/21/regime/", (route) => {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        posted.push(body);
        attempt++;
        if (attempt === 1) {
            return route.fulfill({
                status: 400,
                json: errorBody(
                    "invalid_request",
                    "Check the highlighted values and try again.",
                    {
                        fields: {
                            licence_kind:
                                "Choose whether the plant is licensed or unlicensed.",
                        },
                    },
                ),
            });
        }
        if (attempt === 2) {
            return route.fulfill({
                status: 409,
                json: {
                    code: "regime_entry_changed",
                    message: "Licence and sales changed elsewhere.",
                    current: {
                        ...state.getPlant(),
                        regime: { revision: 2, rows: [otherRow] },
                    },
                },
            });
        }
        if (attempt === 3) {
            return route.fulfill({
                status: 503,
                json: errorBody("busy", "Temporary regime save error."),
            });
        }
        return route.fulfill({
            json: {
                ...state.getPlant(),
                regime: { revision: 3, rows: [otherRow] },
            },
        });
    });

    await page.goto(SALES_URL);

    // Add dated change -> submit blank -> 400 licence_kind error on RadioGroup & focus.
    await page.getByRole("button", { name: "Add dated change" }).click();
    await page.getByRole("button", { name: "Save licence and sales" }).click();
    const alert = page.locator("main").getByRole("alert");
    await expect(alert).toBeFocused();
    await expect(
        page.locator(".field-error", {
            hasText: "Choose whether the plant is licensed or unlicensed.",
        }),
    ).toBeVisible();
    await alert.getByRole("button").first().click();
    await expect(
        page.getByRole("radio", { name: "Licensed", exact: true }),
    ).toBeFocused();

    // Fill licensed + other seller -> 409 add-mode, 503, then 200.
    await page.getByRole("radio", { name: "Licensed", exact: true }).check();
    await page.getByRole("radio", { name: "Other", exact: true }).check();
    await page
        .getByLabel("Who sells the electricity (other)")
        .fill("Direct Buyer");

    await page.getByRole("button", { name: "Save licence and sales" }).click();
    await expect(alert).toContainText("Licence and sales changed elsewhere.");
    await page.getByRole("button", { name: "Save licence and sales" }).click();
    await expect(alert).toContainText("Temporary regime save error.");
    await page.getByRole("button", { name: "Save licence and sales" }).click();
    await expect.poll(() => posted.length).toBe(4);
    expect(posted[3]).toMatchObject({
        operation: "add",
        revision: 2,
        seller: "other",
        seller_other: "Direct Buyer",
    });
});

test("market participant covers identity save, period editing, damping validation, conflict diff, and revocation", async ({
    page,
}) => {
    const initialGroup = {
        id: 10,
        starts_on: "2026-01-01",
        ends_before: "2026-06-01",
        group_name: "Alpha DSG",
        group_code: "DSG-A",
        damping_pct: "3.2500",
        field_sources: { starts_on: "declared" as const },
        warnings: [] as "aggregator_with_balance_group"[],
    };
    const state = await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: { revision: 1, rows: [licensedRow] },
        participant: {
            revision: 1,
            organization_id: null,
            name: null,
            field_sources: {},
            balance_groups: [initialGroup],
        },
    });

    let putStep = 0;
    await page.route("**/api/tenants/1/market-participant/", (route) => {
        if (route.request().method() !== "PUT") return route.fallback();
        putStep++;
        if (putStep === 1) {
            const current: MockParticipant = {
                revision: 2,
                organization_id: "7788",
                name: "Server Co",
                field_sources: {
                    organization_id: "declared",
                    name: "declared",
                },
                balance_groups: [initialGroup],
            };
            state.setParticipant(current);
            return route.fulfill({
                status: 409,
                json: {
                    code: "participant_changed",
                    message: "Company registration changed.",
                    current,
                },
            });
        }
        if (putStep === 2) {
            const current: MockParticipant = {
                revision: 3,
                organization_id: null,
                name: null,
                field_sources: {},
                balance_groups: [initialGroup],
            };
            state.setParticipant(current);
            return route.fulfill({
                status: 409,
                json: {
                    code: "participant_changed",
                    message: "Company registration cleared elsewhere.",
                    current,
                },
            });
        }
        if (putStep === 3) {
            return route.fulfill({
                status: 503,
                json: errorBody("busy", "Participant save unavailable."),
            });
        }
        const saved: MockParticipant = {
            revision: 4,
            organization_id: "4455",
            name: "Solar Ops AS",
            field_sources: { organization_id: "declared", name: "declared" },
            balance_groups: [initialGroup],
        };
        state.setParticipant(saved);
        return route.fulfill({ json: saved });
    });

    const bgRequests: Record<string, unknown>[] = [];
    let bgStep = 0;
    await page.route(
        "**/api/tenants/1/market-participant/balance-groups/",
        (route) => {
            const body = route.request().postDataJSON() as Record<
                string,
                unknown
            >;
            bgRequests.push(body);
            bgStep++;
            if (bgStep === 1) {
                return route.fulfill({
                    status: 503,
                    json: errorBody("busy", "Balance group save unavailable."),
                });
            }
            if (bgStep === 2) {
                // Real conflict 1: concurrent edit added Delta DSG while leaving membership id 10 intact.
                const current: MockParticipant = {
                    revision: 5,
                    organization_id: "4455",
                    name: "Solar Ops Energy AS",
                    field_sources: {
                        organization_id: "declared",
                        name: "declared",
                    },
                    balance_groups: [
                        initialGroup,
                        {
                            id: 20,
                            starts_on: "2026-10-01",
                            ends_before: null,
                            group_name: "Delta DSG",
                            group_code: null,
                            damping_pct: null,
                            field_sources: { starts_on: "declared" },
                            warnings: [],
                        },
                    ],
                };
                state.setParticipant(current);
                return route.fulfill({
                    status: 409,
                    json: {
                        code: "participant_changed",
                        message: "Participant changed elsewhere.",
                        current,
                    },
                });
            }
            if (bgStep === 3) {
                // Correction succeeds by revoking id 10 and inserting replacement id 11 from submitted fields.
                const submittedDamping =
                    typeof body.damping_pct === "string"
                        ? `${Number(body.damping_pct).toFixed(4)}`
                        : null;
                const saved: MockParticipant = {
                    revision: 6,
                    organization_id: "4455",
                    name: "Solar Ops Energy AS",
                    field_sources: {
                        organization_id: "declared",
                        name: "declared",
                    },
                    balance_groups: [
                        {
                            id: 11,
                            starts_on: String(body.starts_on),
                            ends_before:
                                (body.ends_before as string | null) ?? null,
                            group_name:
                                (body.group_name as string | null) ?? null,
                            group_code:
                                (body.group_code as string | null) ?? null,
                            damping_pct: submittedDamping,
                            field_sources: { starts_on: "declared" },
                            warnings: [],
                        },
                        {
                            id: 20,
                            starts_on: "2026-10-01",
                            ends_before: null,
                            group_name: "Delta DSG",
                            group_code: null,
                            damping_pct: null,
                            field_sources: { starts_on: "declared" },
                            warnings: [],
                        },
                    ],
                };
                state.setParticipant(saved);
                return route.fulfill({ json: saved });
            }
            if (bgStep === 4) {
                // Real conflict 2: edited membership id 11 was replaced elsewhere with new id 12.
                const current: MockParticipant = {
                    revision: 7,
                    organization_id: "4455",
                    name: "Solar Ops Energy AS",
                    field_sources: {
                        organization_id: "declared",
                        name: "declared",
                    },
                    balance_groups: [
                        {
                            ...initialGroup,
                            id: 12,
                            ends_before: "2026-09-15",
                            group_name: "Replaced DSG",
                            group_code: "DSG-R",
                            damping_pct: "6.5000",
                        },
                        {
                            id: 20,
                            starts_on: "2026-10-01",
                            ends_before: null,
                            group_name: "Delta DSG",
                            group_code: null,
                            damping_pct: null,
                            field_sources: { starts_on: "declared" },
                            warnings: [],
                        },
                    ],
                };
                state.setParticipant(current);
                return route.fulfill({
                    status: 409,
                    json: {
                        code: "participant_changed",
                        message: "Balance group replaced elsewhere.",
                        current,
                    },
                });
            }
            if (bgStep === 5) {
                // Revoke 409 while id 12 still exists (unrelated participant change).
                const current: MockParticipant = {
                    revision: 8,
                    organization_id: "4455",
                    name: "Solar Ops Energy AS",
                    field_sources: {
                        organization_id: "declared",
                        name: "declared",
                    },
                    balance_groups: [
                        {
                            ...initialGroup,
                            id: 12,
                            ends_before: "2026-09-15",
                            group_name: "Replaced DSG",
                            group_code: "DSG-R",
                            damping_pct: "6.5000",
                        },
                        {
                            id: 20,
                            starts_on: "2026-10-01",
                            ends_before: null,
                            group_name: "Delta DSG",
                            group_code: null,
                            damping_pct: null,
                            field_sources: { starts_on: "declared" },
                            warnings: [],
                        },
                    ],
                };
                state.setParticipant(current);
                return route.fulfill({
                    status: 409,
                    json: {
                        code: "participant_changed",
                        message: "Participant changed before removal.",
                        current,
                    },
                });
            }
            if (bgStep === 6) {
                // Revoke 200 success removing id 12.
                const afterRevoke: MockParticipant = {
                    revision: 9,
                    organization_id: "4455",
                    name: "Solar Ops Energy AS",
                    field_sources: {
                        organization_id: "declared",
                        name: "declared",
                    },
                    balance_groups: [
                        {
                            id: 20,
                            starts_on: "2026-10-01",
                            ends_before: null,
                            group_name: "Delta DSG",
                            group_code: null,
                            damping_pct: null,
                            field_sources: { starts_on: "declared" },
                            warnings: [],
                        },
                    ],
                };
                state.setParticipant(afterRevoke);
                return route.fulfill({ json: afterRevoke });
            }
            // Revoke of an already-revoked membership returns idempotent 200 with the current snapshot.
            const alreadyGone: MockParticipant = {
                revision: 10,
                organization_id: "4455",
                name: "Solar Ops Energy AS",
                field_sources: {
                    organization_id: "declared",
                    name: "declared",
                },
                balance_groups: [],
            };
            state.setParticipant(alreadyGone);
            return route.fulfill({ json: alreadyGone });
        },
    );

    await page.goto(SALES_URL);
    await expect(page.getByText("1 January 2026 – 31 May 2026")).toBeVisible();

    // Invalid organization_id + alert link focuses organization_id.
    const orgInput = page.getByLabel("Market organization ID");
    await orgInput.fill("abc");
    await registration(page)
        .getByRole("button", { name: "Save", exact: true })
        .click();
    const section = registration(page);
    await section.getByRole("alert").getByRole("button").first().click();
    await expect(orgInput).toBeFocused();

    // 409 null->val, 409 val->null, 503, then 200 success.
    await orgInput.fill("4455");
    await page.getByLabel("Registered company name").fill("Solar Ops AS");
    await registration(page)
        .getByRole("button", { name: "Save", exact: true })
        .click();
    await expect(section.getByRole("alert")).toContainText("Not set → 7788");
    await registration(page)
        .getByRole("button", { name: "Save", exact: true })
        .click();
    await expect(section.getByRole("alert")).toContainText("7788 → Not set");
    await registration(page)
        .getByRole("button", { name: "Save", exact: true })
        .click();
    await expect(section.getByRole("alert")).toContainText(
        "Participant save unavailable.",
    );
    await registration(page)
        .getByRole("button", { name: "Save", exact: true })
        .click();
    await expect(section.getByText("Saved.")).toBeVisible();

    // Add period: fill all 5 inputs, reject damping > 100, focus via alert link, then cancel.
    await page
        .getByRole("button", { name: "Add balance group period" })
        .click();
    await page.getByLabel("Starts on").fill("2026-06-01");
    await page.getByLabel("Last day (optional)").fill("2026-12-30");
    await page.getByLabel("Balance group name (optional)").fill("Beta DSG");
    await page.getByLabel("Balance group code (optional)").fill("DSG-B");
    const dampingInput = page.getByLabel("Damping rate (%) (optional)");
    await dampingInput.fill("120");
    await registration(page)
        .getByRole("button", { name: "Save", exact: true })
        .click();
    await section.getByRole("alert").getByRole("button").first().click();
    await expect(dampingInput).toBeFocused();
    await section.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(dampingInput).toHaveCount(0);

    // Fix existing period: 503, unrelated 409 keeps draft intact, retry 200 returns replacement id 11, then replaced-membership 409 closes draft.
    await section
        .getByRole("button", { name: "Fix this period", exact: true })
        .click();
    await page.getByLabel("Damping rate (%) (optional)").fill("4.5");
    await registration(page)
        .getByRole("button", { name: "Save", exact: true })
        .click();
    await expect(section.getByRole("alert")).toContainText(
        "Balance group save unavailable.",
    );
    await registration(page)
        .getByRole("button", { name: "Save", exact: true })
        .click();
    await expect(section.getByRole("alert")).toContainText(
        "Participant changed elsewhere.",
    );
    // Draft stays open with typed 4.5 because id 10 was untouched by the unrelated change.
    await expect(page.getByLabel("Damping rate (%) (optional)")).toHaveValue(
        "4.5",
    );
    await registration(page)
        .getByRole("button", { name: "Save", exact: true })
        .click();
    await expect(section.getByText("Delta DSG")).toBeVisible();
    await expect(section.getByText(/Alpha DSG/)).toBeVisible();
    await expect(section.getByText("Damping 4.5%")).toBeVisible();
    expect(bgRequests[2]).toMatchObject({
        operation: "correct",
        expected_revision: 5,
        membership_id: 10,
        starts_on: "2026-01-01",
        ends_before: "2026-06-01",
        group_name: "Alpha DSG",
        group_code: "DSG-A",
        damping_pct: "4.5",
    });

    // Editing replacement id 11 gets 409 when replaced by id 12 -> closes stale draft and shows id 12.
    await section
        .getByRole("button", { name: "Fix this period", exact: true })
        .first()
        .click();
    await page.getByLabel("Damping rate (%) (optional)").fill("5.0");
    await registration(page)
        .getByRole("button", { name: "Save", exact: true })
        .click();
    await expect(section.getByRole("alert")).toContainText(
        "Balance group replaced elsewhere.",
    );
    await expect(page.getByLabel("Damping rate (%) (optional)")).toHaveCount(0);
    await expect(section.getByText("Replaced DSG")).toBeVisible();

    // Revoke period: cancel confirm, 409 closes confirmation for fresh confirm, 200 removes id 12, then 409 already gone.
    const firstItem = section.locator("li.capacity-layout").first();
    await firstItem
        .getByRole("button", { name: "Remove", exact: true })
        .click();
    await expect(
        section.getByText("Remove this balance group period?"),
    ).toBeVisible();
    await firstItem
        .getByRole("button", { name: "Cancel", exact: true })
        .click();
    await expect(
        section.getByText("Remove this balance group period?"),
    ).toHaveCount(0);

    await firstItem
        .getByRole("button", { name: "Remove", exact: true })
        .click();
    await firstItem
        .getByRole("button", { name: "Remove", exact: true })
        .click();
    await expect(section.getByRole("alert")).toContainText(
        "Participant changed before removal.",
    );
    await expect(
        section.getByText("Remove this balance group period?"),
    ).toHaveCount(0);

    await firstItem
        .getByRole("button", { name: "Remove", exact: true })
        .click();
    await firstItem
        .getByRole("button", { name: "Remove", exact: true })
        .click();
    await expect(
        section.getByText("Balance group period removed."),
    ).toBeVisible();
    expect(bgRequests[5]).toMatchObject({
        operation: "revoke",
        membership_id: 12,
    });

    const deltaItem = section.locator("li.capacity-layout").first();
    await deltaItem
        .getByRole("button", { name: "Remove", exact: true })
        .click();
    await deltaItem
        .getByRole("button", { name: "Remove", exact: true })
        .click();
    await expect(
        section.getByText("Balance group period removed."),
    ).toBeVisible();
    await expect(
        section.getByText("No balance group periods recorded."),
    ).toBeVisible();
});

test("read-only support visit lifts 403 on market participant identity, period save, and period revoke", async ({
    page,
}) => {
    const initialGroup = {
        id: 10,
        starts_on: "2026-01-01",
        ends_before: "2026-06-01",
        group_name: "Alpha DSG",
        group_code: "DSG-A",
        damping_pct: "3.2500",
        field_sources: { starts_on: "declared" as const },
        warnings: [] as "aggregator_with_balance_group"[],
    };
    await setupWorkspace(page, {
        language: "en",
        regime: { revision: 1, rows: [licensedRow] },
        participant: {
            revision: 1,
            organization_id: "100",
            name: "Visit Co",
            field_sources: { organization_id: "declared", name: "declared" },
            balance_groups: [initialGroup],
        },
        visit: { editing: false },
    });
    const readOnlyError = () => ({
        status: 403,
        json: errorBody(
            "support_read_only",
            "Editing is off. Turn it on, then try again.",
        ),
    });
    await page.route("**/api/tenants/1/market-participant/", (route) =>
        route.request().method() === "PUT"
            ? route.fulfill(readOnlyError())
            : route.fallback(),
    );
    await page.route(
        "**/api/tenants/1/market-participant/balance-groups/",
        (route) => route.fulfill(readOnlyError()),
    );
    await page.goto(SALES_URL);
    const section = registration(page);
    await registration(page)
        .getByRole("button", { name: "Save", exact: true })
        .click();
    await expect(
        page.getByText("Editing is off. Turn it on, then try again."),
    ).toBeVisible();
    await page
        .getByRole("button", { name: "Add balance group period" })
        .click();
    await page.getByLabel("Starts on").fill("2026-07-01");
    await registration(page)
        .getByRole("button", { name: "Save", exact: true })
        .click();
    await section.getByRole("button", { name: "Cancel", exact: true }).click();
    const visitItem = section.locator("li.capacity-layout").first();
    await visitItem
        .getByRole("button", { name: "Remove", exact: true })
        .click();
    await visitItem
        .getByRole("button", { name: "Remove", exact: true })
        .click();
    await expect(
        page.getByText("Editing is off. Turn it on, then try again."),
    ).toBeVisible();
});

test("one save stores the company details, then the period, and a refused removal keeps the company draft", async ({
    page,
}) => {
    const bg1 = {
        id: 10,
        starts_on: "2026-01-01",
        ends_before: "2026-02-01",
        group_name: "Jan DSG",
        group_code: "DSG-1",
        damping_pct: "3.0000",
        field_sources: { starts_on: "declared" as const },
        warnings: [] as "aggregator_with_balance_group"[],
    };
    const bg2 = {
        id: 11,
        starts_on: "2026-02-01",
        ends_before: "2026-02-02",
        group_name: "OneDay DSG",
        group_code: null,
        damping_pct: null,
        field_sources: { starts_on: "declared" as const },
        warnings: [] as "aggregator_with_balance_group"[],
    };
    const state = await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: { revision: 1, rows: [licensedRow] },
        participant: {
            revision: 1,
            organization_id: "100",
            name: "Alpha Co",
            field_sources: { organization_id: "declared", name: "declared" },
            balance_groups: [bg1],
        },
    });
    const putReqs: Record<string, unknown>[] = [];
    await page.route("**/api/tenants/1/market-participant/", (route) => {
        if (route.request().method() !== "PUT") return route.fallback();
        const body = route.request().postDataJSON() as Record<string, unknown>;
        putReqs.push(body);
        if (putReqs.length === 1) {
            const saved: MockParticipant = {
                revision: 2,
                organization_id: "100",
                name: String(body.name),
                field_sources: {
                    organization_id: "declared",
                    name: "declared",
                },
                balance_groups: [bg1],
            };
            state.setParticipant(saved);
            return route.fulfill({ json: saved });
        }
        return route.fulfill({
            status: 409,
            json: {
                code: "participant_changed",
                message: "Company identity changed elsewhere.",
                current: {
                    revision: 4,
                    organization_id: "100",
                    name: "Remote Co",
                    field_sources: {
                        organization_id: "declared",
                        name: "declared",
                    },
                    balance_groups: [bg1, bg2],
                },
            },
        });
    });
    const periodReqs: Record<string, unknown>[] = [];
    await page.route(
        "**/api/tenants/1/market-participant/balance-groups/",
        (route) => {
            periodReqs.push(
                route.request().postDataJSON() as Record<string, unknown>,
            );
            if (periodReqs.length === 1) {
                const next: MockParticipant = {
                    revision: 3,
                    organization_id: "100",
                    name: "Unsaved Co",
                    field_sources: {
                        organization_id: "declared",
                        name: "declared",
                    },
                    balance_groups: [bg1, bg2],
                };
                state.setParticipant(next);
                return route.fulfill({ json: next });
            }
            const withIdentityChange: MockParticipant = {
                revision: 4,
                organization_id: "100",
                name: "Remote Co",
                field_sources: {
                    organization_id: "declared",
                    name: "declared",
                },
                balance_groups: [bg1, bg2],
            };
            state.setParticipant(withIdentityChange);
            return route.fulfill({
                status: 409,
                json: {
                    code: "participant_changed",
                    message: "Participant changed elsewhere.",
                    current: withIdentityChange,
                },
            });
        },
    );

    await page.goto(SALES_URL);
    await expect(
        page.getByText("1 January 2026 – 31 January 2026"),
    ).toBeVisible();
    await expect(
        page.getByText("1 January 2026 – 1 February 2026"),
    ).toHaveCount(0);

    const nameInput = page.getByLabel("Registered company name");
    const save = registration(page).getByRole("button", {
        name: "Save",
        exact: true,
    });
    await nameInput.fill("Unsaved Co");
    await page
        .getByRole("button", { name: "Add balance group period" })
        .click();
    await page.getByLabel("Starts on").fill("2026-02-01");
    await page.getByLabel("Last day (optional)").fill("2026-02-01");
    await page.getByLabel("Balance group name (optional)").fill("OneDay DSG");
    await save.click();
    await expect(page.getByText("OneDay DSG")).toBeVisible();
    await expect(
        page.getByText("1 February 2026", { exact: true }),
    ).toBeVisible();
    await expect(nameInput).toHaveValue("Unsaved Co");
    expect(putReqs).toMatchObject([
        { expected_revision: 1, organization_id: "100", name: "Unsaved Co" },
    ]);
    expect(periodReqs).toMatchObject([
        { operation: "add", expected_revision: 2, ends_before: "2026-02-02" },
    ]);

    await nameInput.fill("Local Draft Co");
    const period = registration(page).getByRole("listitem").first();
    await period.getByRole("button", { name: "Remove", exact: true }).click();
    await period.getByRole("button", { name: "Remove", exact: true }).click();
    await expect(registration(page).getByRole("alert")).toContainText(
        "Unsaved Co → Remote Co",
    );
    await expect(nameInput).toHaveValue("Local Draft Co");
    await save.click();
    await expect.poll(() => putReqs.length).toBe(2);
    expect(putReqs[1]).toMatchObject({
        expected_revision: 4,
        name: "Local Draft Co",
    });
    await registration(page)
        .getByRole("button", { name: "Cancel", exact: true })
        .click();
    await expect(nameInput).toHaveValue("Remote Co");
});

test("a period refused after the company details were stored is sent again alone", async ({
    page,
}) => {
    const stored: MockParticipant = {
        revision: 2,
        organization_id: "100",
        name: "Typed Co",
        field_sources: { organization_id: "declared", name: "declared" },
        balance_groups: [],
    };
    const state = await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: { revision: 1, rows: [licensedRow] },
        participant: { ...stored, revision: 1, name: "Alpha Co" },
    });
    let puts = 0;
    await page.route("**/api/tenants/1/market-participant/", (route) => {
        if (route.request().method() !== "PUT") return route.fallback();
        puts += 1;
        state.setParticipant(stored);
        return route.fulfill({ json: stored });
    });
    const posted: Record<string, unknown>[] = [];
    await page.route(
        "**/api/tenants/1/market-participant/balance-groups/",
        (route) => {
            posted.push(
                route.request().postDataJSON() as Record<string, unknown>,
            );
            return route.fulfill(
                posted.length === 1
                    ? { status: 503, json: errorBody("busy", "Try later.") }
                    : { json: { ...stored, revision: 3 } },
            );
        },
    );
    await page.goto(SALES_URL);
    const section = registration(page);
    const save = section.getByRole("button", { name: "Save", exact: true });
    await section.getByLabel("Registered company name").fill("Typed Co");
    await section
        .getByRole("button", { name: "Add balance group period" })
        .click();
    await section.getByLabel("Starts on").fill("2026-06-15");
    await section.getByLabel("Last day (optional)").fill("2026-06-14");
    await save.click();
    await expect(section.getByRole("alert")).toContainText(
        "Last day must be the start date or later.",
    );
    expect(puts).toBe(0);
    await section.getByLabel("Last day (optional)").fill("2026-06-15");
    await save.click();
    await expect(section.getByRole("alert")).toContainText("Try later.");
    await expect(section.getByText("Company details are saved.")).toBeVisible();
    await expect(section.getByLabel("Starts on")).toHaveValue("2026-06-15");
    await save.click();
    await expect(section.getByText("Saved.", { exact: true })).toBeVisible();
    await expect(section.getByText("Company details are saved.")).toHaveCount(
        0,
    );
    expect(puts).toBe(1);
    expect(posted.map((body) => body.expected_revision)).toEqual([2, 2]);
    expect(posted[1]).toMatchObject({ ends_before: "2026-06-16" });
});

test("a backdated unlicensed change leaves the grid level to the server", async ({
    page,
}) => {
    const janDist: MockRegimeRow = {
        ...unlicensedRow,
        entry: 1,
        first_day: "2026-01-01",
        state: "past",
        grid_level: "distribution",
        field_sources: {
            ...unlicensedRow.field_sources,
            grid_level: "assumed",
        },
    };
    const julTrans: MockRegimeRow = {
        ...unlicensedRow,
        entry: 2,
        first_day: "2026-07-01",
        state: "current",
        grid_level: "transmission",
        field_sources: {
            ...unlicensedRow.field_sources,
            grid_level: "declared",
        },
    };
    const state = await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: { revision: 2, rows: [julTrans, janDist] },
    });
    const posted: Record<string, unknown>[] = [];
    await page.route("**/plants/21/regime/", (route) => {
        posted.push(route.request().postDataJSON() as Record<string, unknown>);
        const saved: MockRegimeRow = {
            ...unlicensedRow,
            entry: 3,
            first_day: "2026-03-01",
            state: "past",
            grid_level: "distribution",
            field_sources: {
                ...unlicensedRow.field_sources,
                grid_level: "assumed",
            },
        };
        const next = {
            ...state.getPlant(),
            regime: { revision: 3, rows: [julTrans, saved, janDist] },
        };
        state.setPlant(next);
        return route.fulfill({ json: next });
    });

    await page.goto(SALES_URL);
    await page.getByRole("button", { name: "Add dated change" }).click();
    await page.getByRole("radio", { name: "Unlicensed", exact: true }).check();

    await page.getByLabel("Applies from").fill("2026-03-01");
    await page
        .getByRole("radio", { name: "Incumbent supplier", exact: true })
        .check();
    await page.getByRole("button", { name: "Save licence and sales" }).click();
    await expect(page.locator(".capacity-receipt")).toHaveText("Saved.");
    expect(posted).toHaveLength(1);
    expect(posted[0]).not.toHaveProperty("grid_level");
    const marchCard = page
        .locator("article.capacity-layout")
        .filter({ hasText: "1 March 2026" });
    await expect(marchCard).toContainText("Distribution");
    await expect(marchCard).toContainText("Assumed");
});

test("correcting a licensed row to unlicensed leaves the grid level to the server", async ({
    page,
}) => {
    const janUnlicensed: MockRegimeRow = {
        ...unlicensedRow,
        entry: 1,
        first_day: "2026-01-01",
        state: "past",
        grid_level: "transmission",
        field_sources: {
            ...unlicensedRow.field_sources,
            grid_level: "declared",
        },
    };
    const marLicensed: MockRegimeRow = {
        ...licensedRow,
        entry: 2,
        first_day: "2026-03-01",
        state: "current",
        grid_level: "distribution",
        field_sources: {
            ...licensedRow.field_sources,
            grid_level: "declared",
        },
        warnings: [],
    };
    const state = await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: { revision: 2, rows: [marLicensed, janUnlicensed] },
    });
    const posted: Record<string, unknown>[] = [];
    await page.route("**/plants/21/regime/", (route) => {
        posted.push(route.request().postDataJSON() as Record<string, unknown>);
        const saved: MockRegimeRow = {
            ...unlicensedRow,
            entry: 2,
            first_day: "2026-03-01",
            state: "current",
            grid_level: "transmission",
            field_sources: {
                ...unlicensedRow.field_sources,
                grid_level: "declared",
            },
        };
        const next = {
            ...state.getPlant(),
            regime: { revision: 3, rows: [saved, janUnlicensed] },
        };
        state.setPlant(next);
        return route.fulfill({ json: next });
    });

    await page.goto(SALES_URL);
    await page
        .locator("article.capacity-layout")
        .first()
        .getByRole("button", { name: "Fix this entry" })
        .click();
    await page.getByRole("radio", { name: "Unlicensed", exact: true }).check();
    await page
        .getByRole("radio", { name: "Incumbent supplier", exact: true })
        .check();
    await page.getByRole("button", { name: "Save licence and sales" }).click();
    await expect(page.locator(".capacity-receipt")).toHaveText("Saved.");
    expect(posted).toHaveLength(1);
    expect(posted[0]).not.toHaveProperty("grid_level");
    const savedCard = page.locator("article.capacity-layout").first();
    await expect(savedCard).toContainText("Transmission");
    await expect(savedCard).not.toContainText("Assumed");
});

test("settings distinguishes before, within and after 10-year purchase period boundaries without Derived badge", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-06-01T09:00:00Z"));
    const upcomingRow: MockRegimeRow = {
        ...unlicensedRow,
        entry: 3,
        first_day: "2026-06-02",
        state: "planned",
        purchase_start: "2026-06-02",
    };
    const startDayRow: MockRegimeRow = {
        ...unlicensedRow,
        entry: 2,
        first_day: "2026-06-01",
        state: "current",
        purchase_start: "2026-06-01",
    };
    const anniversaryRow: MockRegimeRow = {
        ...unlicensedRow,
        entry: 1,
        first_day: "2016-06-01",
        state: "past",
        purchase_start: "2016-06-01",
    };
    await setupWorkspace(page, {
        language: "en",
        role: "viewer",
        regime: {
            revision: 3,
            rows: [upcomingRow, startDayRow, anniversaryRow],
        },
    });
    await page.goto(SALES_URL);
    await expect(
        page.getByText("Before 10-year purchase period (starts 2 June 2026)"),
    ).toBeVisible();
    await expect(
        page.getByText("Within 10-year purchase period (until 1 June 2036)"),
    ).toBeVisible();
    await expect(
        page.getByText("After 10-year purchase period (ended 1 June 2026)"),
    ).toBeVisible();
    await expect(page.getByText("Derived", { exact: true })).toHaveCount(0);
});

test("slim save omits hidden licence facts so the server preserves them", async ({
    page,
}) => {
    const state = await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: { revision: 2, rows: [licensedRow] },
    });
    const posted: Record<string, unknown>[] = [];
    await page.route("**/plants/21/regime/", (route) => {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        posted.push(body);
        const saved: MockRegimeRow = {
            ...licensedRow,
            first_day: String(body.first_day),
            grid_level:
                (body.grid_level as MockRegimeRow["grid_level"]) ?? null,
        };
        const next = {
            ...state.getPlant(),
            regime: { revision: 3, rows: [saved] },
        };
        state.setPlant(next);
        return route.fulfill({ json: next });
    });

    await page.goto(SALES_URL);
    await page.getByRole("button", { name: "Fix this entry" }).click();
    await page.getByLabel("Applies from").fill("2026-01-02");
    await page.getByRole("button", { name: "Save licence and sales" }).click();
    await expect(page.locator(".capacity-receipt")).toHaveText(
        "Saved. Review the warnings below.",
    );
    expect(posted).toEqual([
        {
            operation: "correct",
            revision: 2,
            entry: licensedRow.entry,
            first_day: "2026-01-02",
            licence_kind: "licensed",
            seller: "aggregator",
            grid_level: "transmission",
        },
    ]);
    expect(state.getPlant().regime?.rows[0]).toMatchObject({
        aggregator_name: licensedRow.aggregator_name,
        licence_power_mwe: licensedRow.licence_power_mwe,
        scheme: licensedRow.scheme,
    });
});

test("add form starts from row in force on chosen first day so untouched consumer presence and grid level survive while explicit clear sends null", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-08-01T09:00:00Z"));
    const state = await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: { revision: 1, rows: [unlicensedRow] },
    });
    const posted: Record<string, unknown>[] = [];
    await page.route("**/plants/21/regime/", (route) => {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        posted.push(body);
        const feeds =
            (body.feeds_consumer_at_connection_point as boolean | null) ?? null;
        const saved: MockRegimeRow = {
            ...unlicensedRow,
            entry: posted.length + 1,
            first_day: String(body.first_day),
            seller: body.seller as MockRegimeRow["seller"],
            feeds_consumer_at_connection_point: feeds,
            consumption_sites:
                feeds === true ? unlicensedRow.consumption_sites : [],
        };
        const currentRows = state.getPlant().regime?.rows ?? [];
        const next = {
            ...state.getPlant(),
            regime: {
                revision: posted.length + 1,
                rows: [saved, ...currentRows],
            },
        };
        state.setPlant(next);
        return route.fulfill({ json: next });
    });

    await page.goto(SALES_URL);
    await page.getByRole("button", { name: "Add dated change" }).click();
    await expect(
        page.getByRole("radio", { name: "Unlicensed", exact: true }),
    ).toBeChecked();
    await expect(
        page.getByRole("radio", { name: "Incumbent supplier", exact: true }),
    ).toBeChecked();
    await expect(
        page.getByRole("radio", { name: "Yes", exact: true }),
    ).toBeChecked();

    // Change only first_day and seller to Aggregator without touching consumer presence.
    await page.getByLabel("Applies from").fill("2026-06-15");
    await page.getByRole("radio", { name: "Aggregator", exact: true }).check();
    await page.getByRole("button", { name: "Save licence and sales" }).click();
    await expect(page.locator(".capacity-receipt")).toHaveText("Saved.");
    expect(posted).toHaveLength(1);
    expect(posted[0]).toEqual({
        operation: "add",
        revision: 1,
        first_day: "2026-06-15",
        licence_kind: "unlicensed",
        seller: "aggregator",
        feeds_consumer_at_connection_point: true,
    });
    expect(state.getPlant().regime?.rows[0]).toMatchObject({
        first_day: "2026-06-15",
        seller: "aggregator",
        feeds_consumer_at_connection_point: true,
        consumption_sites: unlicensedRow.consumption_sites,
    });

    // Explicitly clearing consumer presence to "Not known" still sends null.
    await page.getByRole("button", { name: "Add dated change" }).click();
    await page.getByLabel("Applies from").fill("2026-07-01");
    await page.getByRole("radio", { name: "Not known", exact: true }).check();
    await page.getByRole("button", { name: "Save licence and sales" }).click();
    await expect(page.locator(".capacity-receipt")).toHaveText("Saved.");
    expect(posted).toHaveLength(2);
    expect(posted[1]).toEqual({
        operation: "add",
        revision: 2,
        first_day: "2026-07-01",
        licence_kind: "unlicensed",
        seller: "aggregator",
        feeds_consumer_at_connection_point: null,
    });
    expect(state.getPlant().regime?.rows[0]?.consumption_sites).toEqual([]);
});

test("add form tracks the row in force as Applies from moves across periods and keeps or clears licensed grid level", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-08-01T09:00:00Z"));
    const janLicensed: MockRegimeRow = {
        ...licensedRow,
        entry: 1,
        first_day: "2026-01-01",
        state: "past",
        seller: "self",
        aggregator_name: null,
        aggregator_code: null,
        grid_level: "transmission",
        warnings: [],
    };
    const julUnlicensed: MockRegimeRow = {
        ...unlicensedRow,
        entry: 2,
        first_day: "2026-07-01",
        state: "current",
        feeds_consumer_at_connection_point: true,
    };
    const state = await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: { revision: 2, rows: [julUnlicensed, janLicensed] },
    });
    const posted: Record<string, unknown>[] = [];
    await page.route("**/plants/21/regime/", (route) => {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        posted.push(body);
        const saved: MockRegimeRow = {
            ...janLicensed,
            entry: posted.length + 2,
            first_day: String(body.first_day),
            seller: body.seller as MockRegimeRow["seller"],
            grid_level:
                (body.grid_level as MockRegimeRow["grid_level"]) ?? null,
        };
        const currentRows = state.getPlant().regime?.rows ?? [];
        const next = {
            ...state.getPlant(),
            regime: {
                revision: posted.length + 2,
                rows: [...currentRows, saved],
            },
        };
        state.setPlant(next);
        return route.fulfill({ json: next });
    });

    await page.goto(SALES_URL);
    await page.getByRole("button", { name: "Add dated change" }).click();
    // Initially 2026-08-01 -> inherits from julUnlicensed.
    await expect(
        page.getByRole("radio", { name: "Unlicensed", exact: true }),
    ).toBeChecked();
    await expect(
        page.getByRole("radio", { name: "Yes", exact: true }),
    ).toBeChecked();

    // Moving Applies from to 2026-03-01 switches untouched fields to janLicensed.
    await page.getByLabel("Applies from").fill("2026-03-01");
    await expect(
        page.getByRole("radio", { name: "Licensed", exact: true }),
    ).toBeChecked();
    await expect(
        page.getByRole("radio", {
            name: "The plant's own company",
            exact: true,
        }),
    ).toBeChecked();
    await expect(page.getByLabel("Grid connection level")).toHaveValue(
        "transmission",
    );

    // Change only seller to Aggregator without touching Grid level -> transmission survives.
    await page.getByRole("radio", { name: "Aggregator", exact: true }).check();
    await page.getByRole("button", { name: "Save licence and sales" }).click();
    await expect(page.locator(".capacity-receipt")).toHaveText("Saved.");
    expect(posted[0]).toEqual({
        operation: "add",
        revision: 2,
        first_day: "2026-03-01",
        licence_kind: "licensed",
        seller: "aggregator",
        grid_level: "transmission",
    });

    // Explicitly choosing "Not set" for Grid level sends null.
    await page.getByRole("button", { name: "Add dated change" }).click();
    await page.getByLabel("Applies from").fill("2026-04-01");
    await page.getByLabel("Grid connection level").selectOption("");
    await page.getByRole("button", { name: "Save licence and sales" }).click();
    await expect(page.locator(".capacity-receipt")).toHaveText("Saved.");
    expect(posted[1]).toEqual({
        operation: "add",
        revision: 3,
        first_day: "2026-04-01",
        licence_kind: "licensed",
        seller: "aggregator",
        grid_level: null,
    });
});

test("add form handles add-mode 409 diff refresh, declared unlicensed grid level on switch to licensed, and auto-feed from unknown", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-08-01T09:00:00Z"));
    const declaredUnlicensed: MockRegimeRow = {
        ...unlicensedRow,
        entry: 1,
        first_day: "2026-01-01",
        grid_level: "transmission",
        feeds_consumer_at_connection_point: null,
        consumption_sites: [],
        field_sources: {
            ...unlicensedRow.field_sources,
            grid_level: "declared",
        },
    };
    const state = await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: { revision: 1, rows: [declaredUnlicensed] },
    });
    const posted: Record<string, unknown>[] = [];
    await page.route("**/plants/21/regime/", (route) => {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        posted.push(body);
        if (posted.length === 1) {
            const refreshed: MockRegimeRow = {
                ...declaredUnlicensed,
                feeds_consumer_at_connection_point: true,
            };
            return route.fulfill({
                status: 409,
                json: {
                    code: "regime_entry_changed",
                    message: "Licence and sales changed elsewhere.",
                    current: {
                        ...state.getPlant(),
                        regime: { revision: 2, rows: [refreshed] },
                    },
                },
            });
        }
        const saved: MockRegimeRow = {
            ...declaredUnlicensed,
            entry: 2,
            first_day: String(body.first_day),
            licence_kind: body.licence_kind as MockRegimeRow["licence_kind"],
            seller: body.seller as MockRegimeRow["seller"],
            feeds_consumer_at_connection_point:
                (body.feeds_consumer_at_connection_point as boolean | null) ??
                null,
        };
        const next = {
            ...state.getPlant(),
            regime: { revision: 3, rows: [saved, declaredUnlicensed] },
        };
        state.setPlant(next);
        return route.fulfill({ json: next });
    });

    await page.goto(SALES_URL);
    await page.getByRole("button", { name: "Add dated change" }).click();

    // Selecting "Nobody — all used on site" when consumer presence is Not known auto-sets Yes.
    await expect(
        page.getByRole("radio", { name: "Not known", exact: true }),
    ).toBeChecked();
    await page
        .getByRole("radio", { name: "Nobody — all used on site", exact: true })
        .check();
    await expect(
        page.getByRole("radio", { name: "Yes", exact: true }),
    ).toBeChecked();

    // Switching from declared-transmission unlicensed to licensed keeps transmission.
    await page.getByRole("radio", { name: "Licensed", exact: true }).check();
    await expect(page.getByLabel("Grid connection level")).toHaveValue(
        "transmission",
    );

    // Reopen fresh to verify add-mode 409 shows diff and refreshes untouched consumer presence.
    await page.getByRole("button", { name: "Cancel", exact: true }).click();
    await page.getByRole("button", { name: "Add dated change" }).click();
    await page.getByLabel("Applies from").fill("2026-06-15");
    await page.getByRole("radio", { name: "Aggregator", exact: true }).check();
    await page.getByRole("button", { name: "Save licence and sales" }).click();

    const alert = page.locator("main").getByRole("alert");
    await expect(alert).toContainText("Licence and sales changed elsewhere.");
    await expect(alert).toContainText("Not known → Yes");
    await expect(
        page.getByRole("radio", { name: "Yes", exact: true }),
    ).toBeChecked();
    await expect(
        page.getByRole("radio", { name: "Aggregator", exact: true }),
    ).toBeChecked();

    // Retry submits revision 2 with refreshed consumer presence and preserved seller.
    await page.getByRole("button", { name: "Save licence and sales" }).click();
    await expect(page.locator(".capacity-receipt")).toHaveText("Saved.");
    expect(posted[1]).toEqual({
        operation: "add",
        revision: 2,
        first_day: "2026-06-15",
        licence_kind: "unlicensed",
        seller: "aggregator",
        feeds_consumer_at_connection_point: true,
    });
});

test("delete confirmation sends captured revision across background poll and closes on 409", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-06-01T09:00:00Z") });
    const plannedRow: MockRegimeRow = {
        ...licensedRow,
        entry: 2,
        first_day: "2026-08-01",
        state: "planned",
        warnings: [],
    };
    const currentRow: MockRegimeRow = {
        ...unlicensedRow,
        entry: 1,
        first_day: "2026-01-01",
        state: "current",
    };
    const state = await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: { revision: 1, rows: [plannedRow, currentRow] },
    });
    const deleteBodies: Record<string, unknown>[] = [];
    await page.route("**/plants/21/regime/", (route) => {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        deleteBodies.push(body);
        if (deleteBodies.length === 1) {
            return route.fulfill({
                status: 409,
                json: {
                    code: "regime_entry_changed",
                    message: "This change changed while you were editing.",
                    current: state.getPlant(),
                },
            });
        }
        const next = {
            ...state.getPlant(),
            regime: { revision: 3, rows: [currentRow] },
        };
        state.setPlant(next);
        return route.fulfill({ json: next });
    });

    await page.goto(SALES_URL);
    const plannedCard = page.locator("article.capacity-layout").first();
    await plannedCard
        .getByRole("button", { name: "Delete", exact: true })
        .click();
    await expect(page.getByText("Delete this dated entry?")).toBeVisible();

    state.setPlant({
        ...state.getPlant(),
        regime: {
            revision: 2,
            rows: [{ ...plannedRow, connection_power_mw: 99 }, currentRow],
        },
    });
    const refreshed = page.waitForResponse("**/api/tenants/1/sites/");
    await page.clock.fastForward(120_000);
    await refreshed;

    await plannedCard
        .getByRole("button", { name: "Delete", exact: true })
        .click();
    await expect.poll(() => deleteBodies.length).toBe(1);
    expect(deleteBodies[0]).toEqual({
        operation: "delete",
        revision: 1,
        entry: 2,
    });
    await expect(page.getByText("Delete this dated entry?")).toHaveCount(0);

    await plannedCard
        .getByRole("button", { name: "Delete", exact: true })
        .click();
    await expect(page.getByText("Delete this dated entry?")).toBeVisible();
    await plannedCard
        .getByRole("button", { name: "Delete", exact: true })
        .click();
    await expect.poll(() => deleteBodies.length).toBe(2);
    expect(deleteBodies[1]).toEqual({
        operation: "delete",
        revision: 2,
        entry: 2,
    });
    await expect(page.locator(".capacity-receipt")).toHaveText(
        "Entry deleted.",
    );
});

test("320px and 200% text resize keep populated licensed editor unclipped and keyboard navigable", async ({
    page,
}) => {
    const richLicensed: MockRegimeRow = {
        ...licensedRow,
        seller: "other",
        seller_other: "Anatolia Energy Trading",
    };
    await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: { revision: 1, rows: [richLicensed] },
    });
    await page.setViewportSize({ width: 320, height: 844 });
    await page.goto(SALES_URL);
    await expect(page.getByText(/Anatolia Energy Trading/)).toBeVisible();

    const editBtn = page.getByRole("button", { name: "Fix this entry" });
    await editBtn.focus();
    await page.keyboard.press("Enter");
    await expect(
        page.getByLabel("Who sells the electricity (other)"),
    ).toBeVisible();
    expect(await accessibilityViolations(page)).toEqual([]);

    await assertDoubledEditorLayout(page);

    const reached = new Set<string>();
    const firstInput = page.getByLabel("Applies from");
    await firstInput.focus();
    for (let step = 0; step < 40; step++) {
        const active = await page.evaluate(() => {
            const el = document.activeElement as HTMLElement | null;
            return el?.getAttribute("name") || el?.textContent?.trim() || "";
        });
        reached.add(active);
        if (active === "Save licence and sales") break;
        await page.keyboard.press("Tab");
    }
    expect(reached.has("seller_other")).toBe(true);
    expect(reached.has("Save licence and sales")).toBe(true);

    await page.keyboard.press("Escape");
    await expect(editBtn).toBeFocused();
});

test("poll removing an entry clears its open delete confirmation and disarms leave guard", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-06-01T09:00:00Z") });
    const plannedRow: MockRegimeRow = {
        ...licensedRow,
        entry: 2,
        first_day: "2026-08-01",
        state: "planned",
        warnings: [],
    };
    const currentRow: MockRegimeRow = {
        ...unlicensedRow,
        entry: 1,
        first_day: "2026-01-01",
        state: "current",
    };
    const state = await setupWorkspace(page, {
        language: "en",
        role: "admin",
        regime: { revision: 1, rows: [plannedRow, currentRow] },
    });
    const dialogs: string[] = [];
    page.on("dialog", (dialog) => {
        dialogs.push(dialog.type());
        void dialog.dismiss();
    });

    await page.goto(SALES_URL);
    const plannedCard = page.locator("article.capacity-layout").first();
    await plannedCard
        .getByRole("button", { name: "Delete", exact: true })
        .click();
    await expect(page.getByText("Delete this dated entry?")).toBeVisible();
    const armedBeforePoll = await page.evaluate(() => {
        const ev = new Event("beforeunload", { cancelable: true });
        window.dispatchEvent(ev);
        return ev.defaultPrevented;
    });
    expect(armedBeforePoll).toBe(true);

    state.setPlant({
        ...state.getPlant(),
        regime: { revision: 2, rows: [currentRow] },
    });
    const refreshed = page.waitForResponse("**/api/tenants/1/sites/");
    await page.clock.fastForward(120_000);
    await refreshed;

    await expect(page.getByText("Delete this dated entry?")).toHaveCount(0);
    const armedAfterPoll = await page.evaluate(() => {
        const ev = new Event("beforeunload", { cancelable: true });
        window.dispatchEvent(ev);
        return ev.defaultPrevented;
    });
    expect(armedAfterPoll).toBe(false);

    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    await expect(page.getByLabel("Plant name", { exact: true })).toBeVisible();
    expect(dialogs).toEqual([]);
});

test("Turkish period labels and the balance group overlap warning use approved copy", async ({
    page,
}) => {
    const pastRow: MockRegimeRow = {
        ...unlicensedRow,
        entry: 1,
        first_day: "2025-01-01",
        state: "past",
    };
    const currentRow: MockRegimeRow = {
        ...licensedRow,
        entry: 2,
        first_day: "2026-01-01",
        state: "current",
    };
    const plannedRow: MockRegimeRow = {
        ...licensedRow,
        entry: 3,
        first_day: "2027-01-01",
        state: "planned",
        warnings: [],
    };
    await setupWorkspace(page, {
        language: "tr",
        role: "admin",
        regime: { revision: 3, rows: [plannedRow, currentRow, pastRow] },
        participant: {
            revision: 1,
            organization_id: "1234",
            name: "Güneş Enerji AŞ",
            field_sources: { organization_id: "declared", name: "declared" },
            balance_groups: [
                {
                    id: 11,
                    starts_on: "2026-01-01",
                    ends_before: null,
                    group_name: "Anadolu DSG",
                    group_code: null,
                    damping_pct: null,
                    field_sources: { starts_on: "declared" },
                    warnings: ["aggregator_with_balance_group"],
                },
            ],
        },
    });

    await page.goto(SALES_URL);
    await expect(
        page.getByText("1 Ocak 2025 tarihinden itibaren", { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText("1 Ocak 2026 tarihinden itibaren", { exact: true }),
    ).toBeVisible();
    await expect(
        page.getByText("1 Ocak 2027 tarihinde başlar", { exact: true }),
    ).toBeVisible();
    await expect(page.getByText(/tarihinden beri/)).toHaveCount(0);

    await expect(
        page.getByText(
            "Bu dönemde çalışma alanındaki bir santral elektriğini toplayıcı üzerinden satıyor. O santralin dengesizliğini bu dengeden sorumlu grup değil, toplayıcı üstlenir. Santralin Lisans ve satış bilgilerini kontrol edin.",
        ),
    ).toBeVisible();
});

for (const [way, choose] of [
    [
        "arrow keys from Aggregator to Other",
        async (page: Page) => {
            await page
                .getByRole("radio", { name: "Aggregator", exact: true })
                .check();
            await page.keyboard.press("ArrowDown");
            await page.keyboard.press("ArrowDown");
            await expect(
                page.getByRole("radio", { name: "Other", exact: true }),
            ).toBeChecked();
            await page.keyboard.press("ArrowUp");
            await page.keyboard.press("ArrowUp");
        },
    ],
    [
        "a mistaken click",
        async (page: Page) => {
            await page
                .getByRole("radio", { name: "Nobody — all used on site" })
                .check();
            await page
                .getByRole("radio", { name: "Aggregator", exact: true })
                .check();
        },
    ],
] as const)
    test(`passing over Nobody by ${way} leaves the consumer answer not known`, async ({
        page,
    }) => {
        await page.clock.setFixedTime(new Date("2026-08-01T09:00:00Z"));
        const state = await setupWorkspace(page, {
            regime: {
                revision: 1,
                rows: [
                    {
                        ...unlicensedRow,
                        first_day: "2026-01-01",
                        feeds_consumer_at_connection_point: null,
                        consumption_sites: [],
                    },
                ],
            },
        });
        const posted: Record<string, unknown>[] = [];
        await page.route("**/plants/21/regime/", (route) => {
            posted.push(route.request().postDataJSON());
            return route.fulfill({ json: state.getPlant() });
        });
        await page.goto(SALES_URL);
        await page.getByRole("button", { name: "Add dated change" }).click();
        await expect(
            page.getByRole("radio", { name: "Not known", exact: true }),
        ).toBeChecked();
        await choose(page);
        await expect(
            page.getByRole("radio", { name: "Aggregator", exact: true }),
        ).toBeChecked();
        await page
            .getByRole("button", { name: "Save licence and sales" })
            .click();
        await expect.poll(() => posted).toHaveLength(1);
        expect(posted[0]).toMatchObject({ seller: "aggregator" });
        expect(
            posted[0]!.feeds_consumer_at_connection_point ?? null,
        ).toBeNull();
    });

test("typing the first day of a dated change keeps the seller already chosen", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-08-01T09:00:00Z"));
    await setupWorkspace(page, {
        regime: { revision: 1, rows: [licensedRow] },
    });
    await page.goto(SALES_URL);
    await page.getByRole("button", { name: "Add dated change" }).click();
    await page.getByRole("radio", { name: "Other", exact: true }).check();
    await page.locator('input[name="seller_other"]').fill("Local buyer");
    const day = page.getByLabel("Applies from");
    await day.focus();
    await page.keyboard.type("01012027");
    await expect(day).toHaveValue("2027-01-01");
    await expect(
        page.getByRole("radio", { name: "Other", exact: true }),
    ).toBeChecked();
    await expect(page.locator('input[name="seller_other"]')).toHaveValue(
        "Local buyer",
    );
});

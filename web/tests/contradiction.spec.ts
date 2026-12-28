import { accessibilityViolations } from "./support/accessibility";
import { plantPath, publishedForecast } from "./support/forecast-series";
import { sessionAnswer } from "./support/session";
import { expect, test, type Page } from "./support/test";
import {
    firstAccount,
    mockApi,
    paged,
    plant,
    region,
    tenantRow,
} from "./support/workspace";

const FORECAST_PATH = `${plantPath}/forecast/`;
const OUTAGES_PATH = `${plantPath}/outages/`;
const PLANTS_PATH = "/app/w/1/";

type Role = "admin" | "viewer";
type Effect = "stations_out" | "reduced_capacity";

const CONTRADICTION = {
    starts_at: "2026-12-24T09:00:00Z", // 12:00 Istanbul
    ends_at: "2026-12-24T11:00:00Z", // 14:00 Istanbul
    peak_mw: 9.8,
    remaining_cap_mw: 6.78,
    recorded_stations_out_count: 4 as number | null,
};

async function mountSite(
    page: Page,
    {
        role = "admin",
        language = "tr",
        effect = "stations_out",
        stationsOutTogether = 4,
        largeUpdate = false,
    }: {
        role?: Role;
        language?: "tr" | "en";
        effect?: Effect;
        stationsOutTogether?: number;
        largeUpdate?: boolean;
    } = {},
) {
    await page.clock.setFixedTime(new Date("2026-12-25T08:00:00Z")); // 25 Dec 11:00 Istanbul
    await mockApi(page, { account: { current: firstAccount } });
    const tenant = tenantRow({
        id: 1,
        name: "Güneş Enerji",
        role,
    });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: {
                ...sessionAnswer(firstAccount, null),
                language,
                support: null,
            },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({ json: paged([tenant]) }),
    );
    const pv = {
        ...plant,
        name: "Güney GES",
        capacity: {
            ...plant.capacity,
            rows: [
                {
                    ...plant.capacity.rows[0],
                    dc_capacity_mw: 14.6,
                    inverter_capacity_mw: 11.3,
                    export_limit_mw: 11.3,
                    inverter_station_count: 10,
                },
            ],
        },
    };
    const state = {
        closed: false,
        dismissed: false,
        stationsOut: effect === "stations_out" ? [1, 2, 3, 4] : [],
        pendingReturnId: null as number | null,
        writes: [] as { path: string; body: Record<string, unknown> }[],
    };

    const currentRow = () => ({
        id: 71,
        kind: effect === "stations_out" ? "inverter" : "panels",
        title: effect === "stations_out" ? "İnverter arızası" : "Panel kaybı",
        notes: "",
        effect,
        revision: state.dismissed ? 1 : state.stationsOut.length === 2 ? 2 : 1,
        status: state.closed ? "resolved" : "active",
        starts_at: "2026-12-13T21:00:00Z", // 14 Dec 00:00 Istanbul
        ends_at: state.closed ? "2026-12-23T21:00:00Z" : null,
        planned: false,
        ended_from_production: false,
        declared_configuration_id: 31,
        available_dc_mw: effect === "reduced_capacity" ? 6.0 : null,
        stations_out: state.stationsOut,
        pending_request_id: state.pendingReturnId,
        pending_return_request_id: state.pendingReturnId,
        open_loss_question:
            state.closed || state.dismissed || state.stationsOut.length === 2
                ? null
                : ("meter_contradiction" as const),
        open_loss_next_ask_on: state.dismissed ? "2027-01-01" : null,
        open_loss_answer_id: state.dismissed ? 99 : null,
        open_loss_recorded_by: "ops@example.com",
        open_loss_confirmed_on: state.dismissed ? "2026-12-25" : null,
        open_loss_stations_back: [],
        open_loss_contradiction:
            state.closed || state.dismissed || state.stationsOut.length === 2
                ? undefined
                : {
                      ...CONTRADICTION,
                      peak_mw: effect === "stations_out" ? 9.8 : 8.6,
                      remaining_cap_mw: effect === "stations_out" ? 6.78 : 5.4,
                      recorded_stations_out_count:
                          effect === "stations_out"
                              ? stationsOutTogether
                              : null,
                  },
        created_at: "2026-12-14T06:00:00Z",
        updated_at: "2026-12-14T06:00:00Z",
    });

    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    name: "Güney GES",
                    plant: pv,
                    reminder: null,
                    open_question:
                        role === "admin" && currentRow().open_loss_question
                            ? { kind: "meter_contradiction", id: 71, effect }
                            : null,
                },
            ]),
        }),
    );
    await page.route("**/regions/11/plants/", (route) =>
        route.fulfill({ json: paged([pv]) }),
    );
    await page.route("**/plants/21/forecast/**", (route) => {
        const date = new URL(route.request().url()).searchParams.get("date")!;
        const result = publishedForecast(60);
        return route.fulfill({
            json: {
                ...result,
                date,
                assumed_state: state.closed
                    ? {
                          stations_in_service: 10,
                          station_count: 10,
                          panels_mwp: 14.6,
                          since: null,
                          whole_plant: true,
                      }
                    : {
                          stations_in_service:
                              effect === "stations_out"
                                  ? 10 - state.stationsOut.length
                                  : 10,
                          station_count: 10,
                          panels_mwp: effect === "stations_out" ? 8.76 : 6.0,
                          since: "2026-12-14",
                          whole_plant: false,
                      },
                outage_scenario: null,
            },
        });
    });
    await page.route("**/plants/21/outages/**", async (route) => {
        const req = route.request();
        const url = new URL(req.url());
        if (req.method() === "GET") {
            const scoped = url.searchParams.get("scope") === "open_loss";
            const row = currentRow();
            const list = scoped && state.closed ? [] : [row];
            return route.fulfill({
                json: {
                    ...paged(list),
                    can_propose: role === "viewer",
                    proposal_unavailable_reason: null,
                },
            });
        }
        const body = (req.postDataJSON() ?? {}) as Record<string, unknown>;
        state.writes.push({ path: url.pathname, body });
        if (url.pathname.endsWith("/still-open/")) {
            state.dismissed = true;
            return route.fulfill({ json: currentRow() });
        }
        if (url.pathname.endsWith("/resolve/")) {
            if (largeUpdate && !body.confirm_large_update)
                return route.fulfill({
                    status: 409,
                    json: {
                        code: "outage_update_confirmation_required",
                        message: "Confirmation required.",
                        changed_days: 40,
                        first_date: "2026-11-15",
                        last_date: "2026-12-25",
                    },
                });
            if (Array.isArray(body.stations_back)) {
                const back = new Set(body.stations_back as number[]);
                state.stationsOut = state.stationsOut.filter(
                    (n) => !back.has(n),
                );
            } else {
                state.closed = true;
            }
            return route.fulfill({ json: currentRow() });
        }
        return route.fallback();
    });
    await page.route("**/api/tenants/1/change-requests/", async (route) => {
        if (route.request().method() !== "POST") return route.fallback();
        const body = (route.request().postDataJSON() ?? {}) as Record<
            string,
            unknown
        >;
        state.writes.push({ path: "/change-requests/", body });
        state.pendingReturnId = 501;
        return route.fulfill({
            status: 201,
            json: { id: 501, status: "pending" },
        });
    });
    return state;
}

test("admin sees contradiction on forecast, outages and plant list and answers Hepsi, İstasyon seç, Hiçbiri", async ({
    page,
}) => {
    const state = await mountSite(page, { role: "admin", language: "tr" });

    await page.goto(PLANTS_PATH);
    await expect(
        page.getByRole("link", {
            name: "İstasyonlar devreye girdi mi? Güney GES",
        }),
    ).toBeVisible();

    // 2. Forecast page shows exact design words and buttons; keyboard focus & 390px fit.
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(FORECAST_PATH);
    const section = page.getByRole("region", {
        name: "Devam eden kesintiler",
        exact: true,
    });
    await expect(section).toBeVisible();
    await expect(section).toContainText(
        "Dün 12:00–14:00 arasında 9,8\u00a0MW üretildi. 4 istasyon devre dışıyken bu olamaz. Hangileri döndü?",
    );
    const hepsi = section.getByRole("button", { name: "Hepsi", exact: true });
    const sec = section.getByRole("button", {
        name: "İstasyon seç",
        exact: true,
    });
    const hicbiri = section.getByRole("button", {
        name: "Hiçbiri",
        exact: true,
    });
    await expect(hepsi).toBeVisible();
    await expect(sec).toBeVisible();
    await expect(hicbiri).toBeVisible();
    const overflows = await page.evaluate(
        () => document.documentElement.scrollWidth > window.innerWidth,
    );
    expect(overflows).toBe(false);
    expect(await accessibilityViolations(page)).toEqual([]);

    // Keyboard activation of "İstasyon seç" opens station checkboxes with yesterday preselected.
    await sec.focus();
    await page.keyboard.press("Enter");
    await expect(
        section.getByRole("checkbox", { name: "İstasyon 3", exact: true }),
    ).toBeChecked();
    await section
        .getByRole("checkbox", { name: "İstasyon 3", exact: true })
        .uncheck();
    await section
        .getByRole("checkbox", { name: "İstasyon 4", exact: true })
        .uncheck();
    await section.getByRole("button", { name: "Kaydet", exact: true }).click();
    await expect(
        page.locator("p").filter({
            hasText: "İnverter arızası: Kaydedildi.",
        }),
    ).toBeVisible();
    expect(state.writes.at(-1)).toEqual({
        path: "/api/tenants/1/regions/11/plants/21/outages/71/resolve/",
        body: expect.objectContaining({
            expected_revision: 1,
            ends_at: "2026-12-24T09:00:00.000Z",
            stations_back: [1, 2],
        }),
    });
});

test("Hepsi resolves all stations in one click", async ({ page }) => {
    const stateAll = await mountSite(page, { role: "admin", language: "tr" });
    await page.goto(OUTAGES_PATH);
    await expect(
        page.getByText(
            "Dün 12:00–14:00 arasında 9,8\u00a0MW üretildi. 4 istasyon devre dışıyken bu olamaz. Hangileri döndü?",
        ),
    ).toBeVisible();
    await page.getByRole("button", { name: "Hepsi", exact: true }).click();
    await expect(
        page.locator("p").filter({
            hasText: "İnverter arızası: Kaydedildi.",
        }),
    ).toBeVisible();
    expect(stateAll.writes).toEqual([
        {
            path: "/api/tenants/1/regions/11/plants/21/outages/71/resolve/",
            body: expect.objectContaining({
                expected_revision: 1,
                ends_at: "2026-12-24T09:00:00Z",
            }),
        },
    ]);
    expect(stateAll.writes[0]?.body.stations_back).toBeUndefined();
});

test("Hepsi asks first when many forecast days change", async ({ page }) => {
    const state = await mountSite(page, { largeUpdate: true });
    await page.goto(OUTAGES_PATH);
    const all = page.getByRole("button", { name: "Hepsi", exact: true });
    await all.click();
    await expect(page.getByText(/40/)).toBeVisible();
    await all.first().click();
    await expect(
        page.locator("p").filter({
            hasText: "İnverter arızası: Kaydedildi.",
        }),
    ).toBeVisible();
    expect(
        state.writes.map((write) => write.body.confirm_large_update),
    ).toEqual([undefined, true]);
});

test("Hiçbiri dismisses the contradiction", async ({ page }) => {
    const stateNone = await mountSite(page, { role: "admin", language: "tr" });
    await page.goto(FORECAST_PATH);
    const section = page.getByRole("region", {
        name: "Devam eden kesintiler",
        exact: true,
    });
    await section.getByRole("button", { name: "Hiçbiri", exact: true }).click();
    await expect(
        page.locator("p").filter({
            hasText: "İnverter arızası: Kaydedildi.",
        }),
    ).toBeVisible();
    expect(stateNone.writes).toEqual([
        {
            path: "/api/tenants/1/regions/11/plants/21/outages/71/still-open/",
            body: {
                expected_revision: 1,
                question: "meter_contradiction",
                previous_answer_id: null,
            },
        },
    ]);
});

test("panel-only loss asks without station choices", async ({ page }) => {
    await mountSite(page, {
        role: "admin",
        language: "tr",
        effect: "reduced_capacity",
    });
    await page.goto(FORECAST_PATH);
    const section = page.getByRole("region", {
        name: "Devam eden kesintiler",
        exact: true,
    });
    await expect(section).toContainText(
        "Dün 12:00–14:00 arasında 8,6\u00a0MW üretildi. Devredeki panel gücü 6\u00a0MWp iken bu olamaz. Yeniden devrede mi?",
    );
    await expect(
        section.getByRole("button", { name: "Hâlâ böyle", exact: true }),
    ).toBeVisible();
    await expect(
        section.getByRole("button", { name: "Yeniden devrede", exact: true }),
    ).toBeVisible();
    await expect(
        section.getByRole("button", { name: "İstasyon seç", exact: true }),
    ).toHaveCount(0);
});

test("a viewer sees the contradiction and only proposes a return", async ({
    page,
}) => {
    await mountSite(page, {
        role: "viewer",
        language: "tr",
        effect: "stations_out",
    });
    await page.goto(FORECAST_PATH);
    const viewerSection = page.getByRole("region", {
        name: "Devam eden kesintiler",
        exact: true,
    });
    await expect(viewerSection).toContainText(
        "Dün 12:00–14:00 arasında 9,8\u00a0MW üretildi. 4 istasyon devre dışıyken bu olamaz.",
    );
    await expect(
        viewerSection.getByRole("button", {
            name: "Yeniden devrede",
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        viewerSection.getByRole("button", { name: "Hepsi", exact: true }),
    ).toHaveCount(0);
    await expect(
        viewerSection.getByRole("button", { name: "Hiçbiri", exact: true }),
    ).toHaveCount(0);
});

test("a record names its own stations where another record holds more out", async ({
    page,
}) => {
    await mountSite(page, { stationsOutTogether: 6 });
    await page.goto(FORECAST_PATH);
    await expect(
        page.getByRole("region", {
            name: "Devam eden kesintiler",
            exact: true,
        }),
    ).toContainText(
        "6 istasyon devre dışıyken bu olamaz. 1, 2, 3, 4 numaralı istasyonlardan hangileri döndü?",
    );
});

for (const language of ["tr", "en"] as const) {
    test(`the plant link focuses the inline panel question after loading (${language})`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        const state = await mountSite(page, {
            language,
            effect: "reduced_capacity",
        });
        const wait = Promise.withResolvers<void>();
        const refresh = Promise.withResolvers<void>();
        let reads = 0;
        await page.route("**/plants/21/outages/", async (route) => {
            await (++reads === 1 ? wait : refresh).promise;
            return route.fallback();
        });
        await page.goto(PLANTS_PATH);
        const link = page.getByRole("link", {
            name:
                language === "tr"
                    ? "Panel gücü normale döndü mü? Güney GES"
                    : "Is panel capacity back to normal? Güney GES",
        });
        await link.press("Enter");
        await expect(page).toHaveURL(
            /outages\/#question-71-meter_contradiction$/,
        );
        wait.resolve();
        const target = page.locator("p#question-71-meter_contradiction");
        await expect(target).toBeFocused();
        await expect(target).toContainText(language === "tr" ? "8,6" : "8.6");
        await page.keyboard.press("Tab");
        await expect(target).not.toBeFocused();
        await page.goBack();
        await expect(link).toBeVisible();
        await page.clock.setFixedTime(new Date("2026-12-25T08:00:04Z"));
        state.dismissed = true;
        await link.press("Enter");
        await expect.poll(() => reads).toBe(2);
        await expect(target).toBeVisible();
        refresh.resolve();
        await expect(target).toHaveCount(0);
        await expect(
            page.getByRole("heading", {
                name: language === "tr" ? "Kesintiler" : "Outages",
                level: 2,
            }),
        ).toBeFocused();
        await expect(
            page.getByText(
                language === "tr"
                    ? "Bu soru artık yanıt beklemiyor."
                    : "This question no longer needs an answer.",
            ),
        ).toBeVisible();
        expect(reads).toBe(2);
    });
}

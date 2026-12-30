import { validIsoCalendarDay } from "@/ui/date-echo";
import { test, expect } from "./support/test";
import {
    accountWith,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";
import { errorBody } from "./support/errors";
import { readsApplied, trackReads } from "./support/session";
import { serveProduction } from "./support/plant-screens";

const sites = "/api/tenants/1/sites/";

test("a temporary site refresh failure preserves an open technical draft", async ({
    page,
}) => {
    await mockApi(page);
    let fail = false;
    const message = "Site refresh temporarily failed.";
    await page.route("**/sites/", (route) =>
        fail
            ? route.fulfill({
                  status: 503,
                  json: errorBody("busy", message),
              })
            : route.fallback(),
    );
    await page.goto("/app/");
    await page.getByRole("link", { name: /East array/ }).click();
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    await page.getByLabel("Inverter capacity (MW AC, optional)").fill("6.25");
    fail = true;
    await page.clock.fastForward(120_000);
    await expect(
        page.getByLabel("Inverter capacity (MW AC, optional)"),
    ).toHaveValue("6.25");
    await expect(page.locator("main").getByRole("alert")).toContainText(
        message,
    );
    fail = false;
    await page.clock.fastForward(120_000);
    await expect(page.locator("main").getByRole("alert")).toHaveCount(0);
    await expect(
        page.getByLabel("Inverter capacity (MW AC, optional)"),
    ).toHaveValue("6.25");
});

test("an older pending submission cannot replace a saved technical update", async ({
    page,
}) => {
    await mockApi(page);
    const pending = { ...plant, current_configuration: null };
    let requestStarted!: () => void;
    let release!: () => void;
    const observed = new Promise<void>((resolve) => {
        requestStarted = resolve;
    });
    const gate = new Promise<void>((resolve) => {
        release = resolve;
    });
    let hold = false;
    let serverInverter = 4;
    let serverRevision = 1;
    await page.route("**/sites/", async (route) => {
        const snapshot = {
            ...pending,
            parameters: {
                ...plant.parameters,
                inverter_capacity_mw: serverInverter,
            },
            parameters_revision: serverRevision,
        };
        if (hold) {
            requestStarted();
            await gate;
        }
        await route.fulfill({
            json: paged([{ ...region, status: "pending", plant: snapshot }]),
        });
    });
    await page.route("**/plants/21/", (route) =>
        route.fulfill({
            json: {
                ...pending,
                parameters: { ...plant.parameters, inverter_capacity_mw: 6.25 },
                parameters_revision: 2,
            },
        }),
    );
    await trackReads(page, sites);
    await page.goto("/app/");
    await page.getByRole("link", { name: /East array/ }).click();
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    const capacity = page.getByLabel("Inverter capacity (MW AC, optional)");
    await capacity.fill("6.250");
    hold = true;
    await page.clock.fastForward(120_000);
    await observed;
    const reread = page.waitForRequest(
        (request) =>
            request.method() === "GET" &&
            new URL(request.url()).pathname === sites,
    );
    try {
        await page
            .getByRole("button", { name: "Save technical details" })
            .click();
        await reread;
        await expect(capacity).toHaveValue("6.25");
    } finally {
        release();
    }
    await readsApplied(page, sites);
    await page
        .getByRole("button", { name: "Forecast email", exact: true })
        .click();
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    await expect(capacity).toHaveValue("6.25");
    hold = false;
    serverInverter = 6.25;
    serverRevision = 2;
    const confirmed = page.waitForResponse("**/sites/");
    await page.clock.fastForward(120_000);
    await (await confirmed).finished();
    await readsApplied(page, sites);
    serverInverter = 7;
    serverRevision = 3;
    const updated = page.waitForResponse("**/sites/");
    await page.clock.fastForward(120_000);
    await (await updated).finished();
    await page
        .getByRole("button", { name: "Forecast email", exact: true })
        .click();
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    await expect(capacity).toHaveValue("7");
});

test("technical details shown before a reload ends follow the reloaded revision", async ({
    page,
}) => {
    await mockApi(page);
    let reloaded = false;
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
        release = resolve;
    });
    let started!: () => void;
    const reloading = new Promise<void>((resolve) => {
        started = resolve;
    });
    await page.route("**/sites/", async (route) => {
        if (reloaded) {
            started();
            await gate;
        }
        await route.fulfill({
            json: paged([
                {
                    ...region,
                    plant: reloaded
                        ? {
                              ...plant,
                              parameters: {
                                  ...plant.parameters,
                                  inverter_capacity_mw: 7,
                              },
                              parameters_revision: 2,
                          }
                        : plant,
                },
            ]),
        });
    });
    await page.goto("/app/");
    await page.getByRole("link", { name: /East array/ }).click();
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    const capacity = page.getByLabel("Inverter capacity (MW AC, optional)");
    await expect(capacity).toHaveValue("4");
    reloaded = true;
    const answered = page.waitForResponse("**/sites/");
    await page.clock.fastForward(120_000);
    await reloading;
    release();
    await (await answered).finished();
    await expect(capacity).toHaveValue("7");
});

const conflictMessage =
    "The technical details changed after you opened them. Check the values and save again.";

function elsewhere(revision: number, inverter_capacity_mw: number) {
    return {
        ...plant,
        parameters: { ...plant.parameters, inverter_capacity_mw },
        parameters_revision: revision,
    };
}

test("saves from older revisions in a row keep every edit and name what changed", async ({
    page,
}) => {
    await mockApi(page);
    const answers = [elsewhere(2, 6), elsewhere(3, 8)];
    const bodies: Record<string, unknown>[] = [];
    await page.route("**/plants/21/", (route) => {
        if (route.request().method() !== "PUT") return route.fallback();
        bodies.push(route.request().postDataJSON());
        const current = answers[bodies.length - 1];
        return current
            ? route.fulfill({
                  status: 409,
                  json: {
                      ...errorBody("plant_parameters_changed", conflictMessage),
                      current,
                  },
              })
            : route.fulfill({
                  json: {
                      ...elsewhere(4, 8),
                      name: "East array renamed",
                  },
              });
    });
    await page.goto("/app/");
    await page.getByRole("link", { name: /East array/ }).click();
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    const save = page.getByRole("button", { name: "Save technical details" });
    const capacity = page.getByLabel("Inverter capacity (MW AC, optional)");
    const name = page.getByLabel("Plant name", { exact: true });
    await name.fill("East array renamed");
    await save.click();
    await expect(page.locator("main").getByRole("alert")).toContainText(
        conflictMessage,
    );
    const first = page.getByText("Inverter capacity (MW AC, optional): 4 → 6", {
        exact: true,
    });
    const second = page.getByText(
        "Inverter capacity (MW AC, optional): 4 → 8",
        {
            exact: true,
        },
    );
    await expect(first).toBeVisible();
    await expect(capacity).toHaveValue("6");
    await expect(name).toHaveValue("East array renamed");
    await save.click();
    await expect(second).toBeVisible();
    await expect(capacity).toHaveValue("8");
    await expect(name).toHaveValue("East array renamed");
    await save.click();
    await expect.poll(() => bodies.length).toBe(3);
    expect(bodies.map((body) => body.expected_revision)).toEqual([1, 2, 3]);
    expect(bodies[2]).toMatchObject({
        inverter_capacity_mw: 8,
        name: "East array renamed",
    });
    await expect(page.locator("main").getByRole("alert")).toHaveCount(0);
    await expect(first).toHaveCount(0);
    await expect(second).toHaveCount(0);
});

test("a value both sides changed keeps the typed one beside the server's", async ({
    page,
}) => {
    await mockApi(page);
    const bodies: Record<string, unknown>[] = [];
    await page.route("**/plants/21/", (route) => {
        if (route.request().method() !== "PUT") return route.fallback();
        bodies.push(route.request().postDataJSON());
        return bodies.length === 1
            ? route.fulfill({
                  status: 409,
                  json: {
                      ...errorBody("plant_parameters_changed", conflictMessage),
                      current: elsewhere(2, 6),
                  },
              })
            : route.fulfill({ json: elsewhere(3, 7) });
    });
    await page.goto("/app/");
    await page.getByRole("link", { name: /East array/ }).click();
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    const capacity = page.getByLabel("Inverter capacity (MW AC, optional)");
    await capacity.fill("7");
    await page.getByRole("button", { name: "Save technical details" }).click();
    await expect(page.locator("main").getByRole("alert")).toContainText(
        conflictMessage,
    );
    await expect(
        page.getByText(
            "Inverter capacity (MW AC, optional): 4 → 6 (your entry 7 is kept)",
        ),
    ).toBeVisible();
    await expect(capacity).toHaveValue("7");
    await page.getByRole("button", { name: "Save technical details" }).click();
    await expect.poll(() => bodies.length).toBe(2);
    expect(bodies[1]).toMatchObject({
        expected_revision: 2,
        inverter_capacity_mw: 7,
    });
});

for (const section of ["Forecast", "Settings"] as const) {
    test(`administrator approval refreshes a submitted plant while ${section} is open`, async ({
        page,
    }) => {
        await mockApi(page, { empty: true });
        let submitted = false;
        let approved = false;
        let writes = 0;
        let siteReads = 0;
        const mutations: string[] = [];
        page.on("request", (request) => {
            const path = new URL(request.url()).pathname;
            if (path.startsWith("/api/") && request.method() !== "GET")
                mutations.push(`${request.method()} ${path}`);
        });
        const pendingPlant = {
            ...plant,
            name: "New plant",
            current_configuration: null,
        };
        const currentPlant = () =>
            approved ? { ...plant, name: "New plant" } : pendingPlant;
        await page.route("**/sites/", async (route) => {
            if (route.request().method() === "POST") {
                writes++;
                submitted = true;
                return route.fulfill({
                    json: { ...region, status: "pending", plant: pendingPlant },
                });
            }
            siteReads++;
            await route.fulfill({
                json: paged(
                    submitted
                        ? [
                              {
                                  ...region,
                                  status: approved ? "approved" : "pending",
                                  plant: currentPlant(),
                              },
                          ]
                        : [],
                ),
            });
        });
        await page.route("**/plants/21/forecast/**", (route) =>
            route.fulfill({
                json: {
                    date: "2026-01-01",
                    timezone: region.timezone,
                    freshness: approved ? "fresh" : "missing",
                    configuration_id: approved ? 31 : null,
                    result: approved
                        ? { complete: true, energy_mwh: 10, intervals: [] }
                        : null,
                },
            }),
        );
        await page.goto("/app/");
        await page
            .getByRole("button", { name: "Add plant", exact: true })
            .click();
        await page
            .getByRole("button", {
                name: "My plant is not listed or has no licence",
            })
            .click();
        await page.getByLabel("Plant name", { exact: true }).fill("New plant");
        await page.getByLabel("Latitude").fill("36.9");
        await page.getByLabel("Longitude").fill("30.7");
        await page
            .getByRole("button", { name: "Continue", exact: true })
            .click();
        await page.getByLabel(/Single-axis tracker/).check();
        await page
            .getByRole("button", { name: "Continue", exact: true })
            .click();
        await page.getByLabel(/^Licensed/).check();
        await page.getByLabel(/The plant's own company/).check();
        await page
            .getByRole("button", { name: "Continue", exact: true })
            .click();
        await page.getByLabel("Panel power (DC)").fill("5");
        await page.getByLabel("Enter power (MW)").check();
        await page.locator('input[name="permitted_power_text"]').fill("4");
        await page
            .getByLabel("When did the plant start producing?")
            .fill("2025-10-01");
        await page
            .getByRole("button", { name: "Continue", exact: true })
            .click();
        await page.getByRole("button", { name: "Send for approval" }).click();
        await expect(
            page.locator(".plant-identity .tag", { hasText: "In review" }),
        ).toBeVisible();
        await expect(
            page.getByText("No forecast for this day.", { exact: true }),
        ).toHaveCount(0);
        if (section === "Settings") {
            await page
                .getByRole("button", { name: "Settings", exact: true })
                .click();
            await page
                .getByRole("button", { name: "Technical details", exact: true })
                .click();
            await page
                .getByLabel("Inverter capacity (MW AC, optional)")
                .fill("6.25");
        }
        approved = true;
        await page.clock.fastForward(120_000);
        await expect(page.locator(".plant-identity .tag")).toHaveCount(0);
        if (section === "Settings") {
            await expect(
                page.getByRole("button", { name: "Settings", exact: true }),
            ).toHaveAttribute("aria-current", "page");
            await expect(
                page.getByLabel("Inverter capacity (MW AC, optional)"),
            ).toHaveValue("6.25");
            await page
                .getByRole("button", { name: "Forecast", exact: true })
                .click();
        }
        await expect(
            page.getByRole("heading", { level: 2, name: "Thursday 1 January" }),
        ).toBeVisible();
        await expect(
            page.getByRole("button", { name: "Production", exact: true }),
        ).toBeEnabled();
        expect(siteReads).toBeGreaterThanOrEqual(2);
        expect(writes).toBe(1);
        expect(mutations).toEqual([
            "POST /api/tenants/1/sites/location-check/",
            "POST /api/tenants/1/sites/preview/",
            "POST /api/tenants/1/sites/",
        ]);
    });
}

test("plant submission errors preserve the declaration for retry", async ({
    page,
}) => {
    await mockApi(page, { empty: true });
    let attempts = 0;
    await page.route("**/sites/", async (route) => {
        if (route.request().method() !== "POST") return route.fallback();
        attempts++;
        expect(route.request().postDataJSON()).toMatchObject({
            name: "West plant",
            dc_capacity_mw: 5,
            permitted_power_mw: 4,
            production_start: "2025-10-01",
        });
        if (attempts === 1)
            return route.fulfill({
                status: 400,
                json: errorBody(
                    "location_already_exists",
                    "This workspace already has a plant at this location. Open the existing plant.",
                ),
            });
        return route.fallback();
    });
    await page.goto("/app/");
    await page.getByRole("button", { name: "Add plant", exact: true }).click();
    await page
        .getByRole("button", {
            name: "My plant is not listed or has no licence",
        })
        .click();
    await page.getByLabel("Plant name", { exact: true }).fill("West plant");
    await page.getByLabel("Latitude").fill("37");
    await page.getByLabel("Longitude").fill("31");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.getByLabel(/Single-axis tracker/).check();
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.getByLabel(/^Licensed/).check();
    await page.getByLabel(/The plant's own company/).check();
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.getByLabel("Panel power (DC)").fill("5");
    await page.getByLabel("Enter power (MW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("4");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect(page.locator("main").getByRole("alert")).toContainText(
        "already has a plant at this location",
    );
    await expect(page.getByText("Step 5 of 5")).toBeVisible();
    await page.getByRole("button", { name: "Send for approval" }).click();
    await expect(
        page.getByRole("heading", { name: "West plant" }),
    ).toBeVisible();
    expect(attempts).toBe(2);
});

test("an existing location without a plant offers complete setup", async ({
    page,
}) => {
    await mockApi(page);
    let created = false;
    await page.route("**/sites/", (route) =>
        route.fulfill({
            json: paged([{ ...region, plant: created ? plant : null }]),
        }),
    );
    await page.route("**/regions/11/plants/", (route) => {
        expect(route.request().method()).toBe("POST");
        expect(route.request().postDataJSON()).toMatchObject({
            name: region.name,
            dc_capacity_mw: 5,
        });
        created = true;
        return route.fulfill({ json: plant });
    });
    await page.goto("/app/");
    await page.getByRole("link", { name: /Finish adding the plant/ }).click();
    await expect(
        page.getByRole("heading", { name: "Finish adding the plant" }),
    ).toBeVisible();
    await page.getByLabel(/Single-axis tracker/).check();
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.getByLabel(/^Licensed/).check();
    await page.getByLabel(/The plant's own company/).check();
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.getByLabel("Panel power (DC)").fill("5");
    await page.getByLabel("Enter power (MW)").check();
    await page.locator('input[name="permitted_power_text"]').fill("4");
    await page
        .getByLabel("When did the plant start producing?")
        .fill("2025-10-01");
    await page.getByRole("button", { name: "Continue", exact: true }).click();
    await page.getByRole("button", { name: "Save technical details" }).click();
    await expect(page.getByRole("heading", { name: plant.name })).toBeVisible();
});

test("portfolio filters span all pages and a plant section survives refresh", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/sites/**", (route) => {
        const second = new URL(route.request().url()).searchParams.has("page");
        return route.fulfill({
            json: {
                ...paged(
                    second
                        ? [
                              {
                                  ...region,
                                  id: 12,
                                  name: "West location",
                                  status: "pending",
                                  plant: {
                                      ...plant,
                                      id: 22,
                                      name: "West plant",
                                  },
                              },
                          ]
                        : [
                              {
                                  ...region,
                                  id: 11,
                                  name: region.name,
                                  status: "approved",
                                  plant,
                              },
                              ...Array.from({ length: 7 }, (_, index) => ({
                                  ...region,
                                  id: 30 + index,
                                  name: `South site ${index + 1}`,
                                  status: "approved",
                                  plant: {
                                      ...plant,
                                      id: 40 + index,
                                      name: `South plant ${index + 1}`,
                                  },
                              })),
                          ],
                ),
                count: 9,
                next: second ? null : "/api/tenants/1/sites/?page=2",
            },
        });
    });
    await page.goto("/app/");
    await expect(page.locator(".plant-row")).toHaveCount(9);
    await page.getByLabel("Status", { exact: true }).selectOption("pending");
    await expect(page.locator(".plant-row")).toHaveCount(1);
    await expect(page.locator(".plant-row")).toContainText("West plant");
    await page.getByLabel("Status", { exact: true }).selectOption("all");
    await page.getByLabel("Search plants").fill("East");
    await expect(page.locator(".plant-row")).toHaveCount(1);
    await page.locator(".plant-row").click();
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await expect(page).toHaveURL("/app/w/1/plants/11/settings/");
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    await expect(page).toHaveURL(
        "/app/w/1/plants/11/settings/?view=configuration",
    );
    await page.reload();
    await expect(
        page.getByRole("button", { name: "Settings", exact: true }),
    ).toHaveAttribute("aria-current", "page");
    await expect(page.getByText(/Panel power \(DC\) 5\u00a0MWp/)).toBeVisible();
});

async function openSettings(page: Parameters<typeof mockApi>[0]) {
    await page.goto("/app/");
    await page.getByRole("link", { name: /East array/ }).click();
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    return {
        save: page.getByRole("button", { name: "Save technical details" }),
    };
}

test("Settings technical details save carries no EIC even when a stored code looks mistyped", async ({
    page,
}) => {
    await mockApi(page);
    const stored = "40W0000000000015";
    const saved = {
        ...plant,
        market_code: { code: stored, registered_name: "" },
    };
    await page.route("**/sites/", (route) =>
        route.fulfill({ json: paged([{ ...region, plant: saved }]) }),
    );
    await page.route("**/plants/21/code/", (route) =>
        route.fulfill({
            json: {
                version: "v1",
                connection: {
                    state: "connected",
                    code: stored,
                    registered_name: "",
                    revision: 1,
                },
                proposal: { state: "none" },
            },
        }),
    );
    const bodies: Record<string, unknown>[] = [];
    await page.route("**/plants/21/", (route) => {
        if (route.request().method() !== "PUT") return route.fallback();
        bodies.push(route.request().postDataJSON());
        return route.fulfill({
            json: { ...saved, name: "Renamed array", parameters_revision: 2 },
        });
    });
    const { save } = await openSettings(page);
    const detailsForm = page.locator("form").filter({ has: save });
    await expect(detailsForm.getByLabel(/EIC code/)).toHaveCount(0);
    await page.getByLabel("Plant name", { exact: true }).fill("Renamed array");
    await save.click();
    await expect.poll(() => bodies.length).toBe(1);
    expect(bodies[0]).toMatchObject({ name: "Renamed array" });
    expect(bodies[0]).not.toHaveProperty("eic");
});

for (const [language, copy] of [
    [
        "en",
        {
            addPlant: "Add plant",
            manual: "My plant is not listed or has no licence",
            plantName: "Plant name",
            latitude: "Latitude",
            longitude: "Longitude",
            continueBtn: "Continue",
            tracker: /Single-axis tracker/,
            panelCap: "Panel power (DC)",
            enterPower: "Enter power (MW)",
            prodStart: "When did the plant start producing?",
            licensed: /^Licensed/,
            unlicensedAllGrid: /Unlicensed, all its energy goes to the grid/,
            selfSeller: "The plant's own company",
            incumbent: "Incumbent supplier",
            aggregator: "Aggregator company",
            nobody: "Nobody — all used on site",
            other: "Other",
            submit: "Send for approval",
        },
    ],
    [
        "tr",
        {
            addPlant: "Santral ekle",
            manual: "Santralim listede yok veya lisanssız",
            plantName: "Santral adı",
            latitude: "Enlem",
            longitude: "Boylam",
            continueBtn: "Devam et",
            tracker: /Tek eksenli takip/,
            panelCap: "Panel gücü (DC)",
            enterPower: "Güç girin (MW)",
            prodStart: "Santral ne zaman üretime başladı?",
            licensed: /^Lisanslı/,
            unlicensedAllGrid: /Lisanssız, enerjinin tamamı şebekeye veriliyor/,
            selfSeller: "Santralin kendi şirketi",
            incumbent: "Görevli tedarik şirketi",
            aggregator: "Toplayıcı şirket",
            nobody: "Kimse — tamamı tesiste tüketiliyor",
            other: "Diğer",
            submit: "Onaya gönder",
        },
    ],
] as const) {
    test(`first registration asks licence kind and filtered seller at 390px in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        const account = await mockApi(page, { empty: true });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: {
                    user: account.current?.user ?? null,
                    csrf_token: "signed-token",
                    language,
                    expires_at: null,
                    idle_seconds: null,
                    session_tag: account.current?.tag ?? null,
                },
            }),
        );
        const submitted: Record<string, unknown>[] = [];
        let refusalStep = 0;
        await page.route("**/api/tenants/1/sites/", (route) => {
            if (route.request().method() !== "POST") return route.fallback();
            const body = route.request().postDataJSON() as Record<
                string,
                unknown
            >;
            submitted.push(body);
            refusalStep++;
            if (refusalStep === 1) {
                return route.fulfill({
                    status: 400,
                    json: errorBody(
                        "invalid_request",
                        "Check the highlighted values and try again.",
                        {
                            fields: {
                                licence_choice:
                                    "Choose whether the plant is licensed or unlicensed.",
                            },
                        },
                    ),
                });
            }
            if (refusalStep === 2) {
                return route.fulfill({
                    status: 400,
                    json: errorBody(
                        "invalid_request",
                        "Check the highlighted values and try again.",
                        {
                            fields: {
                                seller: "Choose who sells the electricity.",
                            },
                        },
                    ),
                });
            }
            return route.fulfill({
                status: 201,
                json: { ...region, status: "pending", plant },
            });
        });

        await page.goto("/app/");
        await page
            .getByRole("button", { name: copy.addPlant, exact: true })
            .click();
        await page
            .getByRole("button", { name: copy.manual, exact: true })
            .click();
        await page
            .getByLabel(copy.plantName, { exact: true })
            .fill("Konya Solar");
        await page.getByLabel(copy.latitude).fill("37.8");
        await page.getByLabel(copy.longitude).fill("32.5");
        await page
            .getByRole("button", { name: copy.continueBtn, exact: true })
            .click();

        await page.getByLabel(copy.tracker).check();
        await page
            .getByRole("button", { name: copy.continueBtn, exact: true })
            .click();

        // Seller is hidden before licence_choice is chosen.
        const licensedRadio = page.getByLabel(copy.licensed);
        await expect(licensedRadio).toBeVisible();
        await expect(
            page.getByRole("radio", { name: copy.selfSeller, exact: true }),
        ).toHaveCount(0);
        await expect(
            page.getByRole("radio", { name: copy.incumbent, exact: true }),
        ).toHaveCount(0);

        // Licensed reveals self, aggregator, other — never incumbent or nobody.
        await licensedRadio.check();
        await expect(
            page.getByRole("radio", { name: copy.selfSeller, exact: true }),
        ).toBeVisible();
        await expect(
            page.getByRole("radio", { name: copy.aggregator, exact: true }),
        ).toBeVisible();
        await expect(
            page.getByRole("radio", { name: copy.other, exact: true }),
        ).toBeVisible();
        await expect(
            page.getByRole("radio", { name: copy.incumbent, exact: true }),
        ).toHaveCount(0);
        await expect(
            page.getByRole("radio", { name: copy.nobody, exact: true }),
        ).toHaveCount(0);
        if (language === "tr") {
            await expect(page.getByText("Şirketimiz")).toHaveCount(0);
        }

        // Switching to unlicensed hides seller completely and clears it.
        await page
            .getByRole("radio", { name: copy.selfSeller, exact: true })
            .check();
        await page.getByLabel(copy.unlicensedAllGrid).check();
        await expect(page.locator('input[name="seller"]')).toHaveCount(0);

        // Switch back to licensed + self, complete Size & Review, verify 390px overflow=false and server refusal focus.
        await licensedRadio.check();
        await page
            .getByRole("radio", { name: copy.selfSeller, exact: true })
            .check();
        await page
            .getByRole("button", { name: copy.continueBtn, exact: true })
            .click();

        await page.getByLabel(copy.panelCap).fill("10");
        await page.getByLabel(copy.enterPower).check();
        await page.locator('input[name="permitted_power_text"]').fill("8");
        await page.getByLabel(copy.prodStart).fill("2025-10-01");
        const overflow = await page.evaluate(
            () => document.documentElement.scrollWidth > window.innerWidth,
        );
        expect(overflow).toBe(false);
        await page
            .getByRole("button", { name: copy.continueBtn, exact: true })
            .click();

        // First server refusal targets licence_choice on Licence step and links its field error via aria-describedby.
        await page.getByRole("button", { name: copy.submit }).click();
        await expect(
            page.getByText(
                "Choose whether the plant is licensed or unlicensed.",
            ),
        ).toBeVisible();
        await expect(licensedRadio).toBeFocused();
        const licenceDescribedId =
            await licensedRadio.getAttribute("aria-describedby");
        expect(licenceDescribedId).toBeTruthy();
        await expect(page.locator(`#${licenceDescribedId}`)).toHaveText(
            "Choose whether the plant is licensed or unlicensed.",
        );

        await page
            .getByRole("button", { name: copy.continueBtn, exact: true })
            .click();
        await page
            .getByRole("button", { name: copy.continueBtn, exact: true })
            .click();
        await page.getByRole("button", { name: copy.submit }).click();
        await expect(
            page.getByText("Choose who sells the electricity."),
        ).toBeVisible();
        const sellerRadio = page.getByRole("radio", {
            name: copy.selfSeller,
            exact: true,
        });
        await expect(sellerRadio).toBeFocused();
        const describedId = await sellerRadio.getAttribute("aria-describedby");
        expect(describedId).toBeTruthy();
        await expect(page.locator(`#${describedId}`)).toHaveText(
            "Choose who sells the electricity.",
        );

        await page
            .getByRole("button", { name: copy.continueBtn, exact: true })
            .click();
        await page
            .getByRole("button", { name: copy.continueBtn, exact: true })
            .click();
        await page.getByRole("button", { name: copy.submit }).click();
        await expect.poll(() => submitted.length).toBe(3);
        expect(submitted[2]).toMatchObject({
            licence_choice: "licensed",
            seller: "self",
        });
    });
}

for (const lang of ["tr", "en"] as const) {
    test(`native date inputs echo calendar day in words without timezone drift across Field, DayNav, IntervalEditor, export dialogs and outage time (${lang})`, async ({
        page,
    }) => {
        expect(validIsoCalendarDay("2026-11-09")).toBe("2026-11-09");
        expect(validIsoCalendarDay("2026-11-09T00:15")).toBe("2026-11-09");
        expect(validIsoCalendarDay("2026-02-30")).toBeNull();
        expect(validIsoCalendarDay("")).toBeNull();
        const tr = lang === "tr";
        await page.clock.setFixedTime(new Date("2026-11-10T07:20:00Z"));
        const account = await mockApi(page);
        account.current = accountWith({ language_preference: lang });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language: lang },
            }),
        );
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({
                json: paged([
                    tenantRow({
                        id: 1,
                        name: "Sunfield Energy",
                        role: "admin",
                    }),
                ]),
            }),
        );
        await page.route("**/api/tenants/1/sites/", (route) =>
            route.fulfill({
                json: paged([
                    {
                        ...region,
                        plant: {
                            ...plant,
                            parameters: {
                                ...plant.parameters,
                                production_start: "2025-10-01",
                            },
                        },
                    },
                ]),
            }),
        );
        await serveProduction(page, [
            { can_edit: true },
            { can_edit: true },
            { effective: null, can_edit: true },
        ]);
        await page.route("**/api/tenants/1/feed-tokens/", (route) =>
            route.fulfill({ json: paged([]) }),
        );

        // 1. Settings Field (uncontrolled defaultValue="2025-10-01"): echoes 1 Ekim 2025 / 1 October 2025, updates on edit, clears cleanly.
        await page.goto("/app/w/1/plants/11/settings/?view=configuration");
        const startField = page.getByLabel(
            tr ? "Üretime başlama tarihi" : "Production start date",
            { exact: true },
        );
        await expect(startField).toBeVisible();
        const startDescId = await startField.getAttribute("aria-describedby");
        expect(startDescId).toBeTruthy();
        await expect(page.locator(`#${startDescId}`)).toHaveText(
            tr ? "1 Ekim 2025" : "1 October 2025",
        );
        await startField.fill("2026-11-09");
        await expect(page.locator(`#${startDescId}`)).toHaveText(
            tr ? "9 Kasım 2026" : "9 November 2026",
        );
        await startField.fill("");
        await expect(
            page.locator(".field-date-echo", {
                hasText: tr ? "9 Kasım 2026" : "9 November 2026",
            }),
        ).toHaveCount(0);

        // 2. Production DayNav + IntervalEditor: echoes 2026-11-09 -> 9 Kasım 2026 / 9 November 2026.
        await page.goto("/app/w/1/plants/11/production/?date=2026-11-09");
        const dayInput = page.getByLabel(tr ? "Gün" : "Day", { exact: true });
        await expect(dayInput).toHaveValue("2026-11-09");
        const dayDescId = await dayInput.getAttribute("aria-describedby");
        expect(dayDescId).toBeTruthy();
        await expect(page.locator(`#${dayDescId}`)).toHaveText(
            tr ? "9 Kasım 2026" : "9 November 2026",
        );
        await page.getByRole("button", { name: /09:00–09:30/ }).click();
        await expect(
            page.getByLabel(
                tr
                    ? "9 Kasım 2026 · 09:00–09:30 · Üretim (MWh)"
                    : "Actual production for 09:00–09:30 (MWh) · 9 November 2026",
                { exact: true },
            ),
        ).toBeVisible();

        // 3. Plant export dialog custom dates preserve label and echo date.
        await page
            .getByRole("button", {
                name: tr ? "Verileri indir" : "Export data",
                exact: true,
            })
            .click();
        await page
            .getByRole("radio", { name: tr ? "Özel tarih" : "Own dates" })
            .check();
        const exportStart = page.getByLabel(
            tr ? "Başlangıç tarihi" : "Start date",
            { exact: true },
        );
        await exportStart.fill("2025-10-01");
        const exportDesc = await exportStart.getAttribute("aria-describedby");
        expect(exportDesc).toBeTruthy();
        await expect(page.locator(`#${exportDesc!.split(" ")[0]}`)).toHaveText(
            tr ? "1 Ekim 2025" : "1 October 2025",
        );
        await page
            .getByRole("button", { name: tr ? "Kapat" : "Close", exact: true })
            .click();

        // 4. Portfolio export panel date echoes delivery day.
        await page.goto("/app/w/1/");
        await page.locator("[data-portfolio-exports-toggle]").click();
        const deliveryInput = page.getByLabel(
            tr ? "Teslimat günü" : "Delivery day",
            { exact: true },
        );
        await deliveryInput.fill("2026-11-09");
        const deliveryDesc =
            await deliveryInput.getAttribute("aria-describedby");
        expect(deliveryDesc).toBeTruthy();
        await expect(
            page.locator(`#${deliveryDesc!.split(" ")[0]}`),
        ).toHaveText(tr ? "9 Kasım 2026" : "9 November 2026");

        // 5. Outage datetime-local field echoes calendar day without timezone conversion.
        await page.goto("/app/w/1/plants/11/outages/");
        await page
            .getByRole("button", {
                name: tr ? "Kesinti bildir" : "Report outage",
                exact: true,
            })
            .click();
        const outageStart = page.locator('input[name="starts_at"]');
        await outageStart.fill("2026-11-09T00:15");
        const outageDesc = await outageStart.getAttribute("aria-describedby");
        expect(outageDesc).toBeTruthy();
        await expect(
            page.locator(
                outageDesc!
                    .split(" ")
                    .map((id) => `#${id}`)
                    .join(", "),
            ),
        ).toContainText([tr ? "9 Kasım 2026" : "9 November 2026"]);
    });
}

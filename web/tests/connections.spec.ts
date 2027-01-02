import type { Page } from "@playwright/test";
import { expect, test } from "./support/test";
import {
    mockApi,
    plant as sitePlant,
    region,
    accountWith,
    sessionIdentity,
    paged,
    tenantRow,
} from "./support/workspace";
const path = "/app/w/1/settings/";
const api = "**/api/tenants/1/links/**";
const plant = {
    plant: 1,
    site: 11,
    name: "NE=1",
    code: "NE=1",
    station: "NE=1",
    missing: false,
    link: { account: 1, state: "waiting", last: null, deadline: null },
};
const account = {
    id: 1,
    revision: 1,
    phase: "active",
    step: 1,
    owned: true,
    username: "demo",
    host: "eu5.fusionsolar.huawei.com",
    deadline: null,
    next_attempt: null,
    failure: "",
    stations: [],
    plants: [plant],
};
async function setup(
    page: Page,
    rows: object[],
    role: "admin" | "viewer" = "admin",
    plants?: object[],
) {
    const user = await mockApi(page);
    user.current = accountWith({ language_preference: "tr" });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(user.current), language: "tr" },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Test", role }, { plant_links: true }),
            ]),
        }),
    );
    await page.route(api, (route) =>
        route.fulfill({
            json: {
                accounts: rows,
                hosts: [account.host, "other.example"],
                plants: plants ?? [
                    {
                        id: 1,
                        name: "NE=1",
                        capacity_kwp: 2010,
                        restricted: false,
                    },
                    {
                        id: 2,
                        name: "Large",
                        capacity_kwp: 120000,
                        restricted: true,
                    },
                ],
            },
        }),
    );
}
test("only actionable failures offer repair and one denial has its own count", async ({
    page,
}) => {
    await setup(page, [
        { ...account, failure: "busy" },
        {
            ...account,
            id: 2,
            phase: "checking",
            plants: [],
            failure: "daily_cap",
        },
        {
            ...account,
            id: 3,
            failure: "owner_disabled",
            plants: [
                { ...plant, link: { ...plant.link, state: "denied" } },
                ...Array.from({ length: 49 }, (_, i) => ({
                    ...plant,
                    code: String(i),
                    plant: i + 2,
                })),
            ],
        },
    ]);
    await page.goto(path);
    await expect(page.getByText("Yeniden bağla", { exact: true })).toHaveCount(
        1,
    );
    await expect(
        page.getByText("1 santralde FusionSolar izni kaldırılmış"),
    ).toBeVisible();
});
test("a rejected save keeps all edits and offers cancellation", async ({
    page,
}) => {
    await setup(page, [
        {
            ...account,
            phase: "choose",
            stations: Array.from({ length: 50 }, (_, i) => ({
                code: "A" + i,
                name: "Site " + i,
                capacity_kwp: 2010,
                proposal: null,
            })),
        },
    ]);
    await page.route(api, (route) =>
        route.request().method() === "POST"
            ? route.fulfill({ status: 400, json: {} })
            : route.fallback(),
    );
    await page.goto(path + "?account=1");
    const last = page.getByRole("combobox", { name: /Site 49/ });
    await last.selectOption("1");
    await page.getByRole("button", { name: /Seçimi onayla/ }).click();
    await expect(page.getByText("Güncel durum alınamadı.")).toBeVisible();
    await expect(last).toHaveValue("1");
    await expect(page.getByRole("button", { name: "Vazgeç" })).toBeVisible();
});

const detail = path + "?account=1";
const draft = { ...account, phase: "guide", plants: [], code: "sample" };
const station = {
    code: plant.code,
    name: plant.name,
    proposal: 1,
    capacity_kwp: 2010,
};
const button = (page: Page, name: string) =>
    page.getByRole("button", { name, exact: true });

async function transitions(page: Page, initial: object, states: object[]) {
    const rows = [initial];
    await setup(page, rows);
    const posts: object[] = [];
    await page.route(api, async (route) => {
        if (route.request().method() !== "POST") return route.fallback();
        posts.push(route.request().postDataJSON());
        rows[0] = { ...states.shift(), revision: posts.length + 1 };
        await route.fulfill({ json: { id: 1 } });
    });
    return posts;
}

test("a guided connection saves each step and requires explicit consent", async ({
    page,
}) => {
    await page.addInitScript(() =>
        Object.defineProperty(navigator, "clipboard", {
            value: {
                writeText: (text: string) =>
                    text === "sample"
                        ? Promise.reject(new Error("denied"))
                        : Promise.resolve(),
            },
        }),
    );
    const posts = await transitions(page, draft, [
        draft,
        { ...draft, step: 2 },
        draft,
        { ...draft, step: 2 },
        { ...draft, step: 3 },
        { ...draft, step: 4 },
        { ...draft, phase: "checking", failure: "login_refused" },
        {
            ...draft,
            phase: "choose",
            stations: [
                station,
                {
                    ...station,
                    name: "B",
                    code: "B",
                    capacity_kwp: null,
                    proposal: null,
                },
            ],
        },
        account,
    ]);
    await page.goto(path);
    await expect(page.getByText("Kuruluma devam et")).toBeVisible();
    await page.getByText("Veri bağlantısı kur").click();
    await button(page, "Huawei FusionSolar").click();
    await expect(
        page.getByRole("progressbar", { name: "Adım 1/4" }),
    ).toBeVisible();
    await expect(page.locator(".link-guide h2")).toBeFocused();
    await page.locator("select[name=host]").selectOption("other.example");
    const next = button(page, "Sonraki adım");
    await next.press("Enter");
    await expect(
        page.getByRole("heading", { name: /sistem kodunu/ }),
    ).toBeFocused();
    await expect(page.locator(".link-guide h2")).toHaveCSS(
        "outline-style",
        "none",
    );
    await expect(page.locator(".link-guide code")).toHaveCount(2);
    await button(page, "Kopyala").first().click();
    await expect(button(page, "Kopyalandı")).toBeVisible();
    await button(page, "Kopyala").click();
    await expect(button(page, "Metni seçip kopyalayın.")).toBeVisible();
    await button(page, "Önceki adım").click();
    await expect(page.locator("select[name=host]")).toBeVisible();
    await next.click();
    await expect(button(page, "Kopyala")).toHaveCount(2);
    await next.click();
    await page.locator("[name=deadline]").fill("2099-01-01");
    await next.click();
    await button(page, "Kaydettim, santralleri bul").click();
    await expect(
        page.getByText(/FusionSolar girişi kabul etmedi/),
    ).toBeVisible();
    await button(page, "Tekrar dene").click();
    await expect(
        page.getByRole("combobox", { name: /FusionSolar B/ }),
    ).toBeVisible();
    await page.getByText("1 santral eşleşti", { exact: true }).click();
    await expect(page.locator(".link-pair").last()).toContainText("2,01 MWp");
    await expect(
        page.locator(".link-pair option[value='2']").first(),
    ).toBeDisabled();
    await button(page, "Seçimi onayla (1)").click();
    await expect(page.getByText("Veri bekleniyor").first()).toBeVisible();
    expect(posts[1]).toMatchObject({
        action: "guide",
        step: 2,
        host: "other.example",
    });
    expect(posts[5]).toMatchObject({ deadline: "2099-01-01" });
    expect(posts.at(-1)).toMatchObject({
        action: "choose",
        choices: [{ code: "NE=1", plant: 1 }],
    });
});

test("a missing plant remains visible through cancellation and can be unlinked", async ({
    page,
}) => {
    const missing = {
        ...account,
        plants: [{ ...plant, missing: true }],
        deadline: "2099-01-01",
    };
    const posts = await transitions(page, account, [
        missing,
        { ...missing, phase: "checking" },
        { ...missing, phase: "choose" },
        { ...missing, phase: "choose", stations: [{ ...station, code: "B" }] },
        missing,
        {},
    ]);
    await page.goto(detail);
    await button(page, "Süreyi uzat").click();
    await page.locator("[name=deadline]").fill("2099-01-01");
    await button(page, "Kaydet").click();
    await expect(page.getByText(/2099/)).toBeVisible();
    await button(page, "Santralleri seç").click();
    await expect(page.getByText(/aranıyor/)).toBeVisible();
    await button(page, "Vazgeç").click();
    await button(page, "Santralleri yeniden bul").click();
    await expect(
        page.getByText(/NE=1 · FusionSolar listesinde yok/),
    ).toBeVisible();
    await expect(
        page.getByText("1 santral eşleşti", { exact: true }),
    ).toBeVisible();
    await button(page, "Vazgeç").click();
    const disconnect = button(page, "Bu santralin bağlantısını kaldır");
    await disconnect.click();
    await expect(
        page.getByText(/NE=1 · 1 santralden artık veri alınmayacak/),
    ).toBeVisible();
    await button(page, "Vazgeç").click();
    expect(posts.at(-1)).toMatchObject({ action: "cancel" });
    await disconnect.click();
    await disconnect.click();
    await expect(page).toHaveURL(new RegExp(path + "$"));
    expect(posts.at(-1)).toMatchObject({
        action: "unlink",
        station: plant.code,
    });
});

test("a new address is required to interrupt the wait for an unreachable host", async ({
    page,
}) => {
    const posts = await transitions(
        page,
        {
            ...draft,
            phase: "checking",
            failure: "unavailable",
            next_attempt: "2027-02-01T10:30:00Z",
        },
        [
            { ...draft, phase: "checking", failure: "schema" },
            { ...account, phase: "reconnect" },
        ],
    );
    await page.goto(detail);
    await expect(page.getByText(/Bir sonraki deneme/)).toBeVisible();
    const change = button(page, "Adresi değiştir");
    await expect(change).toBeDisabled();
    await page.locator("[name=host]").selectOption("other.example");
    await change.click();
    await button(page, "Tekrar dene").click();
    await expect(page.getByText(/kontrol ediliyor/)).toBeVisible();
    expect(posts[0]).toMatchObject({ host: "other.example", action: "retry" });
});

test("an accepted login needs a new code and an expired grant needs a date", async ({
    page,
}) => {
    await page.addInitScript(() =>
        Object.defineProperty(navigator, "clipboard", { value: undefined }),
    );
    const refused = {
        ...account,
        failure: "unknown_account",
        plants: [{ ...plant, link: { ...plant.link, state: "lost" } }],
    };
    const posts = await transitions(page, refused, [
        { ...refused, code: "replacement" },
        { ...account, failure: "expired_account" },
        { ...account, failure: "listing_failed" },
        {},
    ]);
    await page.goto(detail);
    await button(page, "Yeni sistem kodu oluştur").click();
    await expect(page.getByText("replacement")).toBeVisible();
    await button(page, "Kopyala").first().click();
    await expect(button(page, "Metni seçip kopyalayın.")).toBeVisible();
    await button(page, "Yeniden bağla").click();
    await page.locator("[name=deadline]").fill("2099-01-01");
    await button(page, "Yeniden bağla").click();
    await expect(page.getByText(/Veri alımı sürüyor/)).toBeVisible();
    await button(page, "Bağlantıyı kaldır").click();
    await button(page, "Vazgeç").click();
    await button(page, "Bağlantıyı kaldır").click();
    await expect(page.getByText(/Alınan veriler/)).toBeVisible();
    await button(page, "Bağlantıyı kaldır").click();
    await expect(page).toHaveURL(new RegExp(path + "$"));
    expect(posts[0]).toMatchObject({ action: "replace" });
    expect(posts[2]).toMatchObject({ action: "retry", deadline: "2099-01-01" });
});

test("a shared login cannot be repaired or disclosed by the recipient", async ({
    page,
}) => {
    const shared = {
        ...account,
        owned: false,
        username: undefined,
        host: undefined,
    };
    const rows = [{ ...shared, failure: "login_refused" }];
    await setup(page, rows);
    await page.goto(detail);
    await expect(page.getByText(/destek ekibine/)).toBeVisible();
    await expect(page.locator("code")).toHaveCount(0);
    await expect(button(page, "Yeniden bağla")).toHaveCount(0);
});
test("shared plant permissions can be checked again", async ({ page }) => {
    await setup(page, [
        {
            ...account,
            owned: false,
            failure: "owner_disabled",
            plants: [{ ...plant, link: { ...plant.link, state: "denied" } }],
        },
    ]);
    await page.goto(detail);
    await expect(button(page, "Yeniden bağla")).toBeVisible();
});

test("retry a failed read without resetting a match when a later poll fails", async ({
    page,
}) => {
    await setup(page, [{ ...account, phase: "choose", stations: [station] }]);
    let unavailable = true;
    await page.route(api, (route) =>
        unavailable
            ? route.fulfill({ status: 400, json: {} })
            : route.fallback(),
    );
    await page.clock.install({ time: new Date("2027-01-05T11:00:00Z") });
    await page.goto(detail);
    const retry = button(page, "Tekrar dene");
    await expect(retry).toBeVisible();
    unavailable = false;
    await retry.click();
    await page.getByText("1 santral eşleşti", { exact: true }).click();
    const select = page.locator(".link-pair select");
    await expect(select).toHaveValue("1");
    await select.selectOption("0");
    unavailable = true;
    await page.clock.fastForward(31000);
    await expect(retry).toBeVisible();
    unavailable = false;
    const refresh = page.waitForResponse(api);
    await retry.click();
    expect((await refresh).ok()).toBe(true);
    await expect(page.getByText("Güncel durum alınamadı.")).toHaveCount(0);
    await expect(select).toHaveValue("0");
});

const silent = { ...plant.link, state: "silent", last: "2027-01-04T07:10:00Z" };
const lost = { ...plant.link, state: "lost", last: "2026-12-30T10:30:00Z" };
const denied = { ...plant.link, account: 2, state: "denied" };

test("the account list distinguishes missing readings, stopped access and a draft", async ({
    page,
}) => {
    await setup(page, [
        { ...account, plants: [{ ...plant, link: silent }] },
        { ...account, id: 2, plants: [{ ...plant, link: lost }] },
        { ...draft, id: 3, phase: "checking", failure: "session_lost" },
        {
            ...account,
            id: 4,
            plants: [plant, { ...plant, code: "B", plant: 2 }],
        },
        {
            ...account,
            id: 5,
            plants: [
                {
                    ...plant,
                    link: {
                        ...plant.link,
                        state: "latest",
                        last: "2027-01-05T07:10:00Z",
                    },
                },
                {
                    ...plant,
                    plant: 2,
                    code: "C",
                    link: { ...plant.link, state: "latest", last: silent.last },
                },
            ],
        },
    ]);
    await page.clock.setFixedTime(new Date("2027-01-05T11:00:00Z"));
    await page.goto(path);
    await expect(page.getByText("1 santralden veri gelmiyor")).toBeVisible();
    await expect(page.getByText(/FusionSolar bağlantısı koptu/)).toBeVisible();
    await expect(page.getByText(/Son veri dün/)).toBeVisible();
    await expect(page.getByText("Tekrar dene")).toBeVisible();
});

async function portfolio(page: Page, role: "viewer" | "admin") {
    await setup(page, [], role);
    await page.clock.setFixedTime(new Date("2027-01-05T11:00:00Z"));
    const links = [
        silent,
        lost,
        denied,
        denied,
        {
            ...plant.link,
            account: 3,
            state: "latest",
            last: "2027-01-05T07:10:00Z",
            deadline: "2027-01-12",
        },
        { ...plant.link, account: 4, deadline: "2099-01-01" },
        null,
        { ...plant.link, account: 5 },
        undefined,
    ];
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged(
                links.map((link, i) => ({
                    ...region,
                    id: i + 11,
                    name: "Site " + i,
                    status: "approved",
                    plant: { ...sitePlant, id: i + 21, name: "Plant " + i },
                    link,
                })),
            ),
        }),
    );
}

test("the filter counts affected plants across accounts", async ({ page }) => {
    await portfolio(page, "admin");
    await page.goto("/app/w/1/");
    await expect(page.getByRole("link", { name: "Yeniden bağla" })).toHaveCount(
        2,
    );
    await expect(
        page.getByRole("link", { name: "Süreyi uzat" }),
    ).toHaveAttribute("href", path + "?account=3");
    await page.locator(".portfolio-toolbar select").selectOption("problem");
    await expect(page.locator(".plant-row")).toHaveCount(4);
});
test("offer an outage for a silent plant", async ({ page }) => {
    await portfolio(page, "admin");
    await page.goto("/app/w/1/plants/11/forecast/");
    await expect(
        page.getByRole("link", { name: "Kesinti bildir" }).first(),
    ).toBeVisible();
});
test("a lost login links to the affected account", async ({ page }) => {
    await portfolio(page, "admin");
    await page.goto("/app/w/1/plants/12/forecast/");
    await expect(
        page.getByRole("link", { name: "Yeniden bağla" }),
    ).toHaveAttribute("href", detail);
});
test("the technical card opens the account", async ({ page }) => {
    await portfolio(page, "admin");
    await page.goto("/app/w/1/plants/12/settings/?view=configuration");
    await expect(
        page.getByRole("link", { name: "Yönet", exact: true }),
    ).toHaveAttribute("href", detail);
});
test("the card starts a new connection on an unlinked plant", async ({
    page,
}) => {
    await portfolio(page, "admin");
    await page.goto("/app/w/1/plants/17/settings/?view=configuration");
    await expect(
        page.getByRole("link", { name: "Veri bağlantısı kur" }),
    ).toHaveAttribute("href", path + "?account=new");
});

test("viewers see the broken connection without any controls", async ({
    page,
}) => {
    await portfolio(page, "viewer");
    await page.goto("/app/w/1/");
    await expect(
        page.getByText("FusionSolar bağlantısı koptu").first(),
    ).toBeVisible();
    await expect(page.getByRole("link", { name: "Yeniden bağla" })).toHaveCount(
        0,
    );
});
test("a viewer sees silence without a reporting action", async ({ page }) => {
    await portfolio(page, "viewer");
    await page.goto("/app/w/1/plants/11/forecast/");
    await expect(page.getByText(/Santral duruyor mu/)).toBeVisible();
    await expect(
        page.getByRole("link", { name: "Kesinti bildir" }),
    ).toHaveCount(0);
});

test("an incomplete setup with an invalid step can still be cancelled", async ({
    page,
}) => {
    await transitions(page, { ...draft, step: 0 }, [{}]);
    await page.goto(detail);
    await button(page, "Kurulumu iptal et").click();
    await button(page, "Kurulumu iptal et").click();
    await expect(page).toHaveURL(new RegExp(path + "$"));
});

for (const status of [200, 400]) {
    test(
        "a delayed poll (" + status + ") cannot replace a pending selection",
        async ({ page }) => {
            await setup(page, [
                { ...account, phase: "choose", stations: [station] },
            ]);
            const poll = Promise.withResolvers<void>();
            const write = Promise.withResolvers<void>();
            await page.clock.install({
                time: new Date("2027-01-05T11:00:00Z"),
            });
            await page.goto(detail);
            const save = button(page, "Seçimi onayla (1)");
            await expect(save).toBeEnabled();
            await page.route(api, async (route) => {
                if (route.request().method() === "POST") {
                    await write.promise;
                    return route.fulfill({ status: 400, json: {} });
                }
                await poll.promise;
                return route.fulfill({ status, json: { accounts: [account] } });
            });
            const polling = page.waitForRequest(api);
            await page.clock.fastForward(31000);
            await polling;
            await save.click();
            await expect(save).toBeDisabled();
            const response = page.waitForResponse(api);
            poll.resolve();
            await (await response).finished();
            await expect(save).toBeDisabled();
            await expect(page.getByText("Güncel durum alınamadı.")).toHaveCount(
                0,
            );
            write.resolve();
            await expect(
                page.getByText("Güncel durum alınamadı."),
            ).toBeVisible();
        },
    );
}

test("absence of the link field hides the entire card", async ({ page }) => {
    await portfolio(page, "admin");
    await page.goto("/app/w/1/plants/19/settings/?view=configuration");
    await expect(page.locator("#plant-code")).toBeVisible();
    await expect(
        page.getByRole("heading", { name: "Veri bağlantısı" }),
    ).toHaveCount(0);
    await expect(
        page.getByRole("link", { name: "Veri bağlantısı kur" }),
    ).toHaveCount(0);
});

const fleet = Array.from({ length: 50 }, (_, i) => ({
    id: i + 1,
    name: "NE=" + (i + 1),
    capacity_kwp: 1200,
    restricted: false,
}));
const stations = fleet.map((p) => ({
    code: p.name,
    name: p.name,
    capacity_kwp: p.capacity_kwp,
    proposal: p.id,
}));

test("fifty matches take one confirmation and remain editable", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await setup(
        page,
        [{ ...draft, phase: "choose", stations }],
        "admin",
        fleet,
    );
    await page.goto(detail);
    const summary = page.getByText("50 santral eşleşti", { exact: true });
    await expect(summary).toBeVisible();
    await expect(button(page, "Seçimi onayla (50)")).toBeInViewport();
    await expect(page.locator(".link-task").getByRole("combobox")).toHaveCount(
        0,
    );
    await summary.click();
    const first = page.locator(".link-pair").first();
    await expect(first.getByText("FusionSolar", { exact: true })).toBeVisible();
    await expect(first.getByText("Pyracast", { exact: true })).toBeVisible();
    await first.getByRole("combobox").selectOption("0");
    const confirm = button(page, "Seçimi onayla (49)");
    await expect(confirm).toBeInViewport();
    await page
        .locator("summary")
        .filter({ hasText: /eşleşti/ })
        .click();
    const payload = page.waitForRequest(
        (r) => r.method() === "POST" && r.url().endsWith("/links/"),
    );
    await confirm.click();
    expect((await payload).postDataJSON()).toMatchObject({
        choices: stations
            .slice(1)
            .map((s) => ({ code: s.code, plant: s.proposal })),
    });
});

test("uncertain pairs lead, existing consent and missing plants stay visible", async ({
    page,
}) => {
    await page.setViewportSize({ width: 1280, height: 900 });
    await setup(
        page,
        [
            {
                ...account,
                phase: "choose",
                plants: [
                    plant,
                    {
                        ...plant,
                        plant: 51,
                        code: "NE=51",
                        name: "NE=51",
                        missing: true,
                    },
                ],
                stations: stations.map((s) =>
                    s.proposal === 1 || s.proposal > 48
                        ? { ...s, proposal: null }
                        : s,
                ),
            },
        ],
        "admin",
        fleet,
    );
    await page.goto(detail);
    await expect(
        page.getByText(/NE=51 · FusionSolar listesinde yok/),
    ).toBeVisible();
    await expect(
        page.getByText("48 santral eşleşti", { exact: true }),
    ).toBeVisible();
    const selects = page.locator(".link-task").getByRole("combobox");
    await expect(selects).toHaveCount(2);
    await expect(selects.first()).toHaveAccessibleName(/NE=49/);
    await expect(selects.last()).toHaveAccessibleName(/NE=50/);
    await expect(
        page.locator(".link-columns").getByText("FusionSolar", { exact: true }),
    ).toBeVisible();
    await expect(
        page.locator(".link-columns").getByText("Pyracast", { exact: true }),
    ).toBeVisible();
    await selects.first().selectOption("49");
    await expect(selects.first()).toHaveValue("49");
    await expect(
        page.locator(".link-actions").getByText("Vazgeç"),
    ).toBeVisible();
    await expect(button(page, "Seçimi onayla (49)")).toBeInViewport();
});

test("two stations proposed for a single plant need a decision", async ({
    page,
}) => {
    await setup(page, [
        {
            ...draft,
            phase: "choose",
            stations: [station, { ...station, code: "other" }],
        },
    ]);
    await page.goto(detail);
    const pairs = page.locator(".link-task").getByRole("combobox");
    await expect(pairs).toHaveCount(2);
    await expect(pairs.first()).toHaveValue("0");
    await expect(pairs.last()).toHaveValue("0");
    await expect(button(page, "Seçimi onayla (0)")).toBeDisabled();
});

test("a refused list shows when it can be requested and when it will run", async ({
    page,
}) => {
    const waiting = {
        ...account,
        failure: "listing_failed",
        next_attempt: "2027-02-01T21:00:00Z",
    };
    await transitions(page, waiting, [
        { ...waiting, phase: "checking" },
        account,
    ]);
    await page.goto(detail);
    await expect(
        page.getByText(/Yeniden deneyebileceğiniz saat · .*00:00/),
    ).toBeVisible();
    await button(page, "Santralleri seç").click();
    await expect(page.getByText(/Bir sonraki deneme · .*00:00/)).toBeVisible();
    await expect(page.getByText(/aranıyor/)).toHaveCount(0);
    await button(page, "Vazgeç").click();
    await expect(page.getByText(/Bir sonraki deneme/)).toHaveCount(0);
});

test("a twice interrupted login can be retried without a code", async ({
    page,
}) => {
    const posts = await transitions(
        page,
        { ...account, failure: "login_abandoned" },
        [account],
    );
    await page.goto(detail);
    await expect(page.locator("code")).toHaveCount(0);
    await expect(button(page, "Yeniden bağla")).toBeVisible();
    await button(page, "Yeniden bağla").click();
    await expect(button(page, "Santralleri seç")).toBeVisible();
    expect(posts).toEqual([{ action: "retry", account: 1, revision: 1 }]);
});

test("on a phone the removal controls have space below the warning", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await setup(page, [account]);
    await page.goto(detail);
    const remove = button(page, "Bağlantıyı kaldır");
    await remove.click();
    const gap = await page
        .getByRole("region", { name: "Bağlantıyı kaldır" })
        .locator(".button-group")
        .evaluate((e) => parseFloat(getComputedStyle(e).marginTop));
    expect(gap).toBeGreaterThan(0);
});

test("the replacement button clears the login box on a phone", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await setup(page, [{ ...account, failure: "login_refused" }]);
    await page.goto(detail);
    const replace = button(page, "Yeni sistem kodu oluştur");
    await expect(replace).toBeVisible();
    const box = await page.locator(".link-copy").boundingBox();
    const control = await replace.boundingBox();
    expect(control!.y).toBeGreaterThan(box!.y + box!.height);
});

test("the installer previews a single setup without a session or implicit submission", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const token = "b".repeat(64);
    const inputs: unknown[] = [];
    await page.route("**/api/installer/", async (route) => {
        const request = route.request();
        expect(request.method()).toBe("POST");
        expect(request.headers().referer).toBeUndefined();
        expect(request.url()).not.toContain(token);
        inputs.push(request.postDataJSON());
        const firm = "Test";
        const expires = "2026-11-24T12:00:00Z";
        await route.fulfill({
            json:
                inputs.length === 1
                    ? {
                          firm,
                          expires,
                          revision: 3,
                          phase: "guide",
                          username: "demo",
                          code: "sample",
                          host: account.host,
                          hosts: [account.host],
                      }
                    : { firm, expires, revision: 4, phase: "done" },
        });
    });
    const response = await page.goto("/installer/#token=" + token);
    expect(response?.headers()["referrer-policy"]).toBe("no-referrer");
    expect(response?.headers()["cache-control"]).toContain("no-store");
    expect(response?.headers()["x-robots-tag"]).toContain("noindex");
    await expect(page.locator(".link-menus button")).toHaveCount(2);
    expect(new URL(page.url()).hash).toBe("#token=" + token);
    await page.locator(".link-menus button").last().click();
    const next = page.getByRole("button", { name: /Next step|Sonraki adım/ });
    await next.click();
    await expect(page.locator(".link-copy code")).toHaveText([
        "demo",
        "sample",
    ]);
    await next.click();
    await next.click();
    expect(inputs).toEqual([{ token }]);
    await page
        .getByRole("button", {
            name: /Saved, find plants|Kaydettim, santralleri bul/,
        })
        .click();
    await expect(
        page.getByText(/Connection established|Bağlantı kuruldu/),
    ).toBeVisible();
    expect(inputs).toEqual([
        { token },
        { token, revision: 3, host: account.host },
    ]);
    await expect(page.locator("code")).toHaveCount(0);
    expect((await page.goto("/fusionsolar/"))?.status()).toBe(404);
});

test("an installer can reload, change links and keep the address across a failed poll", async ({
    page,
}) => {
    const one = "a".repeat(64);
    const two = "b".repeat(64);
    let fail = false;
    await page.route("**/api/installer/", async (route) => {
        if (fail) return route.abort();
        const body = route.request().postDataJSON() as { token: string };
        await route.fulfill({
            json: {
                firm: body.token === one ? "North" : "West",
                expires: "2026-11-24T12:00:00Z",
                revision: 1,
                phase: "guide",
                username: "demo",
                code: "sample",
                host: account.host,
                hosts: [account.host, "other.example"],
            },
        });
    });
    await page.goto("/installer/#token=" + one);
    await expect(page.getByRole("heading", { name: /North/ })).toBeVisible();
    await page.reload();
    await expect(page.getByRole("heading", { name: /North/ })).toBeVisible();
    await page.goto("/installer/#token=" + two);
    await expect(page.getByRole("heading", { name: /West/ })).toBeVisible();
    await page.getByRole("combobox").selectOption("other.example");
    await page.getByRole("button", { name: /Next step|Sonraki adım/ }).click();
    fail = true;
    const failed = page.waitForEvent("requestfailed", (r) =>
        r.url().endsWith("/api/installer/"),
    );
    await page.clock.fastForward(16000);
    await failed;
    await page
        .getByRole("button", { name: /Previous step|Önceki adım/ })
        .click();
    await expect(page.getByRole("combobox")).toHaveValue("other.example");
});

test("adding a station preserves other manual matches and requests no new list", async ({
    page,
}) => {
    const stations = ["A", "B"].map((code) => ({
        ...station,
        code,
        name: code,
        proposal: null,
        location: { latitude: 40, longitude: 29 },
    }));
    await setup(page, [{ ...draft, phase: "choose", stations }]);
    const writes: string[] = [];
    page.on("request", (r) => {
        if (r.method() === "POST" && r.url().includes("/links/"))
            writes.push(r.url());
    });
    await page.goto(detail);
    const first = page.getByRole("combobox", { name: /FusionSolar A/ });
    await first.selectOption("1");
    await page
        .getByRole("combobox", { name: /FusionSolar B/ })
        .selectOption("-1");
    await expect(page.locator('.onboarding input[name="name"]')).toHaveValue(
        "B",
    );
    await page.locator('a[href*="settings/?account="]').first().click();
    await expect(first).toHaveValue("1");
    expect(writes).toEqual([]);
});

test("a notice for a different plant offers to replace the current request", async ({
    page,
}) => {
    const silent = { ...plant, link: { ...plant.link, state: "silent" } };
    await setup(page, [
        {
            ...account,
            installer_until: "2026-11-24T12:00:00Z",
            installer_site: 11,
            failure: "owner_disabled",
            plants: [
                { ...plant, link: { ...plant.link, state: "denied" } },
                { ...silent, site: 12, name: "NE=2", code: "NE=2" },
            ],
        },
    ]);
    await page.goto(detail + "&installer=12");
    await expect(
        page.getByText("Önceki bağlantı iptal edilecek."),
    ).toBeVisible();
    await expect(button(page, "Kurulumcuya gönder")).toBeVisible();
    await expect(button(page, "Yeniden gönder")).toHaveCount(0);
});

test("an administrator shares the same link by email and confirms withdrawal", async ({
    page,
}) => {
    const rows: object[] = [draft];
    await setup(page, rows);
    const expires = "2027-01-16T12:00:00Z";
    const url = "https://example.test/installer/#token=" + "c".repeat(64);
    const requests: object[] = [];
    await page.route("**/api/tenants/1/links/installer/", async (route) => {
        const body = route.request().postDataJSON();
        requests.push(body);
        if (body.withdraw) {
            rows[0] = { ...draft, revision: 3 };
            return route.fulfill({ json: {} });
        }
        if (requests.length === 2)
            return route.fulfill({
                status: 429,
                json: { code: "invitation_rate_limited" },
            });
        rows[0] = {
            ...draft,
            revision: 2,
            installer_until: expires,
            installer_delivery: body.email ? "sent" : "",
        };
        await route.fulfill({ json: { url, expires } });
    });
    await page.goto(detail);
    const share = button(page, "Kurulumcuya gönder");
    await share.click();
    await expect(
        page.getByRole("heading", { name: "Kurulumcu bekleniyor" }),
    ).toBeVisible();
    await expect(page.getByText(url)).toBeVisible();
    const email = "installer@example.test";
    const address = page.getByLabel("Kurulumcunun e-posta adresi");
    await address.fill(email);
    await address.press("Enter");
    await expect(page.getByText(/E-posta sıraya alınamadı/)).toBeVisible();
    await expect(address).toHaveValue(email);
    await button(page, "E-postayla gönder").click();
    await expect(
        page.getByText("E-posta gönderildi.", { exact: true }),
    ).toBeVisible();
    await page.reload();
    await button(page, "Yeniden gönder").click();
    await expect(page.getByText(url)).toBeVisible();
    const withdraw = button(page, "Bağlantıyı geri çek");
    await withdraw.click();
    await button(page, "Vazgeç").click();
    await expect(page.getByText(url)).toBeVisible();
    await withdraw.click();
    await expect(
        page.getByText("Kurulumcu artık bu sayfayı açamayacak."),
    ).toBeVisible();
    await withdraw.click();
    await expect(share).toBeVisible();
    await expect(page.getByText(url)).toHaveCount(0);
    const current = { account: 1, revision: 2, withdraw: false };
    expect(requests).toEqual([
        { ...current, revision: 1 },
        { ...current, email },
        { ...current, email },
        current,
        { ...current, withdraw: true },
    ]);
});

test("an installer records one field check without claiming data is back", async ({
    page,
}) => {
    const token = "d".repeat(64);
    const inputs: object[] = [];
    await page.route("**/api/installer/", async (route) => {
        inputs.push(route.request().postDataJSON());
        await route.fulfill({
            json: {
                firm: "Test",
                expires: "2027-01-16T12:00:00Z",
                revision: 5,
                phase: inputs.length === 1 ? "silent" : "inspected",
                site: "NE=1",
            },
        });
    });
    await page.goto("/installer/#token=" + token);
    await expect(page.getByText(/NE=1/)).toBeVisible();
    await page
        .getByRole("button", { name: /Kontrol ettim|I’ve checked/ })
        .click();
    await expect(
        page.getByText(/Kontrol kaydedildi|Check recorded/),
    ).toBeVisible();
    expect(inputs).toEqual([{ token }, { token, revision: 5 }]);
});

test("the installer sees only the refused step and can retry an empty list", async ({
    page,
}) => {
    const token = "e".repeat(64);
    const inputs: object[] = [];
    await page.route("**/api/installer/", async (route) => {
        inputs.push(route.request().postDataJSON());
        if (inputs.length === 3)
            return route.fulfill({ status: 404, json: { code: "not_found" } });
        await route.fulfill({
            json: {
                firm: "Test",
                expires: "2027-01-16T12:00:00Z",
                revision: inputs.length,
                phase: "repair",
                ...(inputs.length === 1
                    ? { failure: "no_plants" }
                    : { failure: "owner_disabled", site: "NE=2" }),
            },
        });
    });
    await page.goto("/installer/#token=" + token);
    await expect(
        page.getByText(/santralleri seçip kaydedin|Select the plants in/),
    ).toBeVisible();
    const retry = page.getByRole("button", { name: /Tekrar dene|Try again/ });
    await retry.click();
    await expect(page.getByRole("heading", { name: "NE=2" })).toBeVisible();
    await expect(page.locator(".link-copy")).toHaveCount(0);
    await retry.click();
    await expect(
        page.getByText(/Bu bağlantı geçerli değil|This link is unavailable/),
    ).toBeVisible();
    expect(inputs).toEqual([
        { token },
        { token, revision: 1 },
        { token, revision: 2 },
    ]);
});
